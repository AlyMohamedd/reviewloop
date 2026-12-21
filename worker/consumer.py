"""Redis Streams consumer: read, process, acknowledge, reclaim and dead-letter.

An attempt is one delivery of a stream entry, as counted by Redis. A job is
acknowledged only after its handler returns. A failed or abandoned job stays
pending until it has been idle long enough to be claimed again, and moves to the
dead stream instead of getting more than MAX_ATTEMPTS attempts.

The outcome of each attempt is handed to the recorder only once it is decided:
after the XACK, after the dead-letter, or after the failure (see records.py).
"""

import logging
import time
from dataclasses import replace

import redis
from redis.backoff import NoBackoff
from redis.retry import Retry

import tracing
from jobs import delivery_id_of, parse_job
from logs import error_text, job_context
from records import Result, job_record, now

JOB_STREAM = "reviews:jobs"
DEAD_STREAM = "reviews:dead"
GROUP = "reviewers"

MAX_ATTEMPTS = 3
CLAIM_IDLE_MS = 60_000
BLOCK_MS = 1000  # also how long a stop request can wait for an idle worker
MIN_BACKOFF = 0.5
MAX_BACKOFF = 5.0

# Copy to the dead stream and acknowledge as one step. A script stops at the
# first failing command, so a failed XADD leaves the entry pending (MULTI would
# run the XACK anyway). The XPENDING check avoids a second dead entry when
# another worker has already finished this one.
#
# KEYS: job stream, dead stream. ARGV: group, entry ID, payload, error.
_DEAD_LETTER = """
if #redis.call('XPENDING', KEYS[1], ARGV[1], ARGV[2], ARGV[2], 1) == 0 then
  return 0
end
redis.call('XADD', KEYS[2], '*', 'payload', ARGV[3], 'error', ARGV[4])
redis.call('XACK', KEYS[1], ARGV[1], ARGV[2])
return 1
"""

log = logging.getLogger("worker")


def connect(url, password=""):
    """A Redis client for the consumer. Raises ValueError for a bad URL.

    password is used as it is, without any URL decoding, and only if the URL
    holds none.
    """
    client = redis.Redis.from_url(url)
    if password and not client.connection_pool.connection_kwargs.get("password"):
        client.connection_pool.connection_kwargs["password"] = password
    # Applied after parsing so that URL parameters cannot override them. The
    # socket timeout must exceed BLOCK_MS. Command retries are off: repeating a
    # lost XAUTOCLAIM or XREADGROUP could use up attempts; the loop retries.
    client.connection_pool.connection_kwargs.update(
        decode_responses=False,
        socket_timeout=5,
        socket_connect_timeout=2,
        retry=Retry(NoBackoff(), 0),
    )
    return client


class Stop:
    """A stop request. A plain flag, so it is safe to set from a signal handler."""

    requested = False

    def request(self):
        self.requested = True

    def wait(self, seconds):
        deadline = time.monotonic() + seconds
        while not self.requested and time.monotonic() < deadline:
            time.sleep(0.1)


class Consumer:
    """Processes one job at a time with handler(job); raising means failure.
    The job says which attempt this is and whether it is the last. A handler may
    return a records.Result. recorder, if given, gets a records.JobRecord."""

    def __init__(self, client, handler, name, *, claim_idle_ms=CLAIM_IDLE_MS,
                 block_ms=BLOCK_MS, max_attempts=MAX_ATTEMPTS, recorder=None, metrics=None):
        self.client = client
        self.handler = handler
        self.name = name
        self.recorder = recorder
        self.metrics = metrics
        self.claim_idle_ms = claim_idle_ms
        self.block_ms = block_ms
        self.max_attempts = max_attempts
        self._cursor = "0-0"
        # Failures seen by this process, in case the dead-letter has to wait.
        self._errors = {}
        self._dead_letter_script = client.register_script(_DEAD_LETTER)

    def run(self, stop):
        """Consume until a stop is requested, riding out Redis failures."""
        group_ready = False
        backoff = MIN_BACKOFF
        while not stop.requested:
            try:
                if not group_ready:
                    self.ensure_group()
                    group_ready = True
                self.run_once(stop)
                backoff = MIN_BACKOFF
            except Exception as exc:
                # Redis may have restarted and lost the group (NOGROUP).
                group_ready = False
                kind = "redis error" if isinstance(exc, redis.RedisError) else "consumer error"
                log.error(kind, extra={"error": error_text(exc), "retry_in": backoff},
                          exc_info=not isinstance(exc, redis.RedisError))
                stop.wait(backoff)
                backoff = min(backoff * 2, MAX_BACKOFF)

    def ensure_group(self):
        """Create the stream and group if missing, starting at the first entry."""
        try:
            self.client.xgroup_create(JOB_STREAM, GROUP, id="0", mkstream=True)
        except redis.ResponseError as exc:
            if not str(exc).startswith("BUSYGROUP"):
                raise
            return
        log.info("consumer group created", extra={"stream": JOB_STREAM, "group": GROUP})

    def run_once(self, stop):
        """Handle at most one stale and one new job. Reports whether any ran."""
        reclaimed = self._reclaim_one()
        if stop.requested:
            return reclaimed
        # Do not wait for new work while there may be more stale entries.
        new = self._read_new(None if reclaimed else self.block_ms)
        return reclaimed or new

    def _read_new(self, block_ms):
        reply = self.client.xreadgroup(
            GROUP, self.name, {JOB_STREAM: ">"}, count=1, block=block_ms)
        if not reply:
            return False
        [(_, [(entry_id, fields)])] = reply
        self._process(entry_id, fields, deliveries=1)
        return True

    def _reclaim_one(self):
        # One entry only: claiming counts as a delivery, so never claim a job
        # that is not about to be processed.
        reply = self.client.xautoclaim(
            JOB_STREAM, GROUP, self.name, min_idle_time=self.claim_idle_ms,
            start_id=self._cursor, count=1)
        # XAUTOCLAIM scans a limited batch per call; carry on from where it ended.
        self._cursor, messages = reply[0], reply[1]
        for entry_id in reply[2] if len(reply) > 2 else []:
            log.warning("pending entry no longer in the stream",
                        extra={"entry_id": entry_id.decode(), "delivery_id": "unknown"})
        if not messages or messages[0][1] is None:
            return False
        entry_id, fields = messages[0]
        pending = self.client.xpending_range(
            JOB_STREAM, GROUP, min=entry_id, max=entry_id, count=1)
        if not pending:
            return False
        if self.metrics:
            self.metrics.reclaimed()
        self._process(entry_id, fields, deliveries=pending[0]["times_delivered"])
        return True

    def _process(self, entry_id, fields, deliveries):
        """Make one attempt at an entry that was just delivered to this worker."""
        payload = fields.get(b"payload")
        # An entry without a traceparent (older gateway, tracing off) is a job like any other.
        with tracing.job_span(fields.get(tracing.HEADER)) as trace_id:
            context = {"trace_id": trace_id} if trace_id else {}
            with job_context(delivery_id=delivery_id_of(payload), entry_id=entry_id.decode(),
                             attempt=deliveries, **context):
                try:
                    self._attempt(entry_id, payload, deliveries)
                except redis.RedisError as exc:
                    # Logged here as well, so that the line names the job.
                    log.error("redis error during job", extra={"error": error_text(exc)})
                    raise

    def _attempt(self, entry_id, payload, deliveries):
        if deliveries > self.max_attempts:
            # Earlier attempts crashed or hung, or their dead-letter failed.
            error = (f"attempt limit reached: delivered {deliveries} times, "
                     f"limit {self.max_attempts}")
            last = self._errors.get(entry_id, "none recorded by this worker")
            error = f"{error}; last error: {last}"
            if self._dead_letter(entry_id, payload, error):
                self._record(entry_id, payload, "dead", self.max_attempts, error=error)
            return

        log.info("job started")
        started, clock = now(), time.monotonic()

        def record(status, **outcome):
            self._record(entry_id, payload, status, deliveries, started=started,
                         duration_ms=duration_ms, **outcome)

        try:
            result = self.handler(replace(parse_job(payload), attempt=deliveries,
                                          last_attempt=deliveries >= self.max_attempts))
        except Exception as exc:
            duration_ms = int((time.monotonic() - clock) * 1000)
            error = error_text(exc)
            self._errors[entry_id] = error
            log.warning("job failed", extra={"error": error})
            review = getattr(exc, "review", None)
            status = "retrying"
            try:
                if deliveries >= self.max_attempts:
                    status = "dead" if self._dead_letter(entry_id, payload, error) else None
            finally:
                # None: another worker has finished the job and records it.
                if status:
                    record(status, error=error, review=review)
            return

        duration_ms = int((time.monotonic() - clock) * 1000)
        if not isinstance(result, Result):
            result = Result()
        try:
            acked = self.client.xack(JOB_STREAM, GROUP, entry_id)
        finally:
            # The work is done even if Redis could not be told.
            record("skipped" if result.skipped else "completed",
                   review=result.review, posted=result.posted)
        self._errors.pop(entry_id, None)
        if acked:
            log.info("job completed")
        else:
            log.warning("job completed but was no longer pending")

    def _record(self, entry_id, payload, status, attempts, **outcome):
        if self.metrics:
            self.metrics.job_attempt(status, outcome.get("duration_ms"))
        if self.recorder is None:
            return
        try:
            self.recorder.record(
                job_record(payload, entry_id.decode(), status, attempts, **outcome))
        except Exception as exc:
            # A record is never worth a job.
            log.warning("job not recorded", extra={"error": type(exc).__name__})

    def _dead_letter(self, entry_id, payload, error):
        """Move the entry to the dead stream. False if it was no longer pending."""
        moved = self._dead_letter_script(
            keys=[JOB_STREAM, DEAD_STREAM],
            args=[GROUP, entry_id, payload or b"", error])
        self._errors.pop(entry_id, None)
        if moved:
            log.error("job dead-lettered", extra={"error": error, "stream": DEAD_STREAM})
        else:
            log.warning("job not dead-lettered: no longer pending")
        return bool(moved)
