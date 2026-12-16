"""Stores what happened to each job, and its review, in Postgres.

The consumer hands over a record once the job's outcome is decided (after the
acknowledgement or the dead-letter, or after a failed attempt). A thread of its
own writes it, so a database that is down or hangs never fails, repeats or delays
a job. The price: a record can be lost (a crash, a long outage).

The diff is never stored, and text from outside is scrubbed of anything that
looks like a secret first: a safeguard, not a guarantee.
"""

import json
import logging
import queue
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone

import psycopg

import migrate
from jobs import delivery_id_of, is_valid_repo, is_valid_sha
from logs import REDACTED, error_text, redact

CONNECT_TIMEOUT_SECONDS = 3
STATEMENT_TIMEOUT_MS = 3000
# For one write as a whole. The server enforces the timeouts above, but a network
# that goes silent gets no answer at all: such a write is abandoned.
WRITE_TIMEOUT_SECONDS = 10.0
MAX_ABANDONED = 3
QUEUE_SIZE = 100
CLOSE_TIMEOUT_SECONDS = 5.0

MAX_TEXT = 2000
MAX_FINDINGS = 1000
_MAX_INT = 2**31 - 1

# NUL, which Postgres rejects, and lone surrogates, which cannot be encoded.
_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")
_KEY_NAME = r"(?:password|passwd|pwd|secret|token|api[_-]?key)"
_SECRET_PATTERNS = [
    # To the end of the text if the closing line has been cut off.
    (re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----.*?"
                r"(?:-----END [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----|\Z)", re.DOTALL),
     REDACTED),
    # A quoted value after =, ==, :, := or =>.
    (re.compile(rf"""({_KEY_NAME}['"]?\]?\s{{0,8}}(?:=>|:=|[!=]=+|=|:)\s{{0,8}})"""
                r"""(["'])[^\n]*?\2""", re.IGNORECASE), r"\1" + REDACTED),
    # An unquoted value after a single =.
    (re.compile(rf"""({_KEY_NAME}\s{{0,8}}=(?![=>])\s{{0,8}})[^\s"',;&)]+""", re.IGNORECASE),
     r"\1" + REDACTED),
]

log = logging.getLogger("worker")


def scrub(text):
    """text without characters Postgres rejects and without token-like strings."""
    text = redact(_UNSTORABLE.sub("", text))
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


@dataclass(frozen=True)
class Result:
    """What the handler did with a job that succeeded."""

    review: object = None  # a reviewer.Review
    posted: bool = False  # False in dry run
    skipped: bool = False  # the comment for this head commit already existed


@dataclass(frozen=True)
class JobRecord:
    """One attempt's outcome. The texts are raw: write_record scrubs them."""

    delivery_id: str
    status: str  # "retrying", "completed", "skipped" or "dead"
    attempts: int
    repo: str = None
    pr_number: int = None
    head_sha: str = None
    action: str = None
    enqueued_at: datetime = None
    started_at: datetime = None
    finished_at: datetime = None
    duration_ms: int = None
    error: str = None
    review: object = None
    posted: bool = False


def now():
    return datetime.now(timezone.utc)


def job_record(payload, entry_id, status, attempts, *, started=None, duration_ms=None,
               error=None, review=None, posted=False):
    """A JobRecord from the raw payload, keeping only the values that are usable."""
    try:
        data = json.loads(payload)
    except (TypeError, ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        data = {}

    def text(name, valid=lambda value: True):
        value = data.get(name)
        return value if isinstance(value, str) and value and valid(value) else None

    number = data.get("pr_number")
    enqueued = None
    try:
        enqueued = datetime.fromisoformat(text("enqueued_at") or "")
    except ValueError:
        pass
    delivery_id = delivery_id_of(payload)
    if delivery_id == "unknown":
        delivery_id = f"unknown:{entry_id}"  # one row per entry, not one for all
    return JobRecord(
        delivery_id=delivery_id, status=status, attempts=attempts,
        repo=text("repo", is_valid_repo),
        pr_number=number if type(number) is int and 0 < number <= _MAX_INT else None,
        head_sha=text("head_sha", is_valid_sha), action=text("action"),
        enqueued_at=enqueued, started_at=started, finished_at=now(),
        duration_ms=duration_ms, error=error, review=review, posted=posted)


def _clean(value, limit=MAX_TEXT):
    # Scrubbed before it is cut, so that no secret is cut into an unknown shape.
    return None if value is None else scrub(value)[:limit]


# A job that succeeded stays as it was, unless it succeeds again: then the stored
# review of a redelivered job is never lost to a later failure or skip.
_UPSERT_JOB = """
INSERT INTO jobs (delivery_id, repo, pr_number, head_sha, action, status, attempts,
                  enqueued_at, started_at, finished_at, duration_ms, error)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (delivery_id) DO UPDATE SET
    repo = EXCLUDED.repo, pr_number = EXCLUDED.pr_number, head_sha = EXCLUDED.head_sha,
    action = EXCLUDED.action, status = EXCLUDED.status, attempts = EXCLUDED.attempts,
    enqueued_at = EXCLUDED.enqueued_at, started_at = EXCLUDED.started_at,
    finished_at = EXCLUDED.finished_at, duration_ms = EXCLUDED.duration_ms,
    error = EXCLUDED.error
WHERE jobs.status NOT IN ('completed', 'skipped') OR EXCLUDED.status = 'completed'
RETURNING id
"""

# A posted review is what is on GitHub: only another posted one replaces it.
_UPSERT_REVIEW = """
INSERT INTO reviews (job_id, reviewer, model, summary, failed_files, dropped_files, posted,
                     sample, truncated, dropped_count, more_dropped)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (job_id) DO UPDATE SET
    reviewer = EXCLUDED.reviewer, model = EXCLUDED.model, summary = EXCLUDED.summary,
    failed_files = EXCLUDED.failed_files, dropped_files = EXCLUDED.dropped_files,
    posted = EXCLUDED.posted, sample = EXCLUDED.sample, truncated = EXCLUDED.truncated,
    dropped_count = EXCLUDED.dropped_count, more_dropped = EXCLUDED.more_dropped,
    created_at = now()
WHERE NOT reviews.posted OR EXCLUDED.posted
RETURNING id
"""


def write_record(params, record):
    """Write one record in one transaction."""
    try:
        _write(params, record)
    except (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn):
        # A job that finished before the startup thread had migrated.
        migrate.migrate_once(params)
        _write(params, record)


def _write(params, record):
    options = (f"-c statement_timeout={STATEMENT_TIMEOUT_MS}"
               f" -c lock_timeout={STATEMENT_TIMEOUT_MS}")
    settings = {"options": options, "connect_timeout": CONNECT_TIMEOUT_SECONDS,
                # Where the system supports it, a dead connection is noticed.
                "tcp_user_timeout": int(WRITE_TIMEOUT_SECONDS * 1000), **params}
    with psycopg.connect(**settings, autocommit=True) as conn, conn.transaction():
        row = conn.execute(_UPSERT_JOB, [
            _clean(record.delivery_id, 200), _clean(record.repo), record.pr_number,
            record.head_sha, _clean(record.action, 100), record.status, record.attempts,
            record.enqueued_at, record.started_at, record.finished_at, record.duration_ms,
            _clean(record.error)]).fetchone()
        if row is not None and record.review is not None:
            _write_review(conn, row[0], record.review, record.posted)


def _write_review(conn, job_id, review, posted):
    row = conn.execute(_UPSERT_REVIEW, [
        job_id, _clean(review.reviewer), _clean(review.model or None), _clean(review.summary),
        [_clean(f"{name} ({why})") for name, why in review.failed],
        [_clean(name) for name in review.omitted], posted, review.sample, review.truncated,
        min(max(review.omitted_files, len(review.omitted)), _MAX_INT), review.unread]).fetchone()
    if row is None:
        return
    conn.execute("DELETE FROM findings WHERE review_id = %s", [row[0]])
    with conn.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO findings (review_id, position, file, line, severity, comment)"
            " VALUES (%s, %s, %s, %s, %s, %s)",
            [(row[0], position, _clean(finding.file), min(finding.line, _MAX_INT),
              finding.severity, _clean(finding.comment))
             for position, finding in enumerate(review.findings[:MAX_FINDINGS])])


class Recorder:
    """Writes records on a thread of its own. record() never blocks or raises for
    a database problem."""

    def __init__(self, params, *, write=write_record, write_timeout=WRITE_TIMEOUT_SECONDS,
                 queue_size=QUEUE_SIZE):
        self._params = params
        self._write = write
        self._write_timeout = write_timeout
        self._queue = queue.Queue(queue_size)
        # One per write that has not returned, including abandoned ones.
        self._slots = threading.BoundedSemaphore(MAX_ABANDONED)
        threading.Thread(target=self._run, name="records", daemon=True).start()

    def record(self, record):
        try:
            self._queue.put_nowait(record)
        except queue.Full:
            _warn("record dropped: too many are waiting for the database", record)

    def close(self, timeout=CLOSE_TIMEOUT_SECONDS):
        """Wait for the waiting records to be written. False if time ran out."""
        deadline = time.monotonic() + timeout
        while self._queue.unfinished_tasks:
            if time.monotonic() > deadline:
                log.warning("stopping with records not written")
                return False
            time.sleep(0.02)
        return True

    def _run(self):
        while True:
            record = self._queue.get()
            try:
                self._write_bounded(record)
            except Exception as exc:
                _warn("record not written", record, error=type(exc).__name__)
            finally:
                self._queue.task_done()

    def _write_bounded(self, record):
        if not self._slots.acquire(blocking=False):
            _warn("record not written: earlier writes are still waiting for the database",
                  record)
            return

        def attempt():
            try:
                self._write(self._params, record)
            except psycopg.OperationalError as exc:
                # A connection or timeout error, which quotes no stored text.
                _warn("record not written", record, error=error_text(exc))
            except Exception as exc:
                # Other messages may quote the row, so only the type is logged.
                _warn("record not written", record, error=type(exc).__name__)
            finally:
                self._slots.release()

        thread = threading.Thread(target=attempt, name="record-write", daemon=True)
        thread.start()
        thread.join(self._write_timeout)
        if thread.is_alive():
            _warn("database write is taking too long, not waiting for it", record)


def _warn(message, record, **extra):
    log.warning(message, extra={"delivery_id": scrub(record.delivery_id),
                                "status": record.status, **extra})
