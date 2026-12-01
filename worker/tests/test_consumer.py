"""The consumer loop against a real Redis."""

import json
import logging
import time
from urllib.parse import urlsplit

import pytest
import redis

from conftest import (
    CLAIM_IDLE_MS,
    Running,
    add_job,
    dead_entries,
    job_payload,
    make_consumer,
    pending,
    wait_until,
)
from consumer import DEAD_STREAM, GROUP, JOB_STREAM, Consumer, Stop, connect
from proxy import Proxy


class Recorder:
    """A job handler that records its calls and fails the first `failures`."""

    def __init__(self, failures=0, error="boom"):
        self.jobs = []
        self.failures = failures
        self.error = error

    def __call__(self, job):
        self.jobs.append(job)
        if len(self.jobs) <= self.failures:
            raise RuntimeError(self.error)

    @property
    def ids(self):
        return [job.delivery_id for job in self.jobs]


def deliver_without_ack(client, consumer_name="crashed-worker"):
    """What a worker that dies mid-job leaves behind."""
    return client.xreadgroup(GROUP, consumer_name, {JOB_STREAM: ">"}, count=1)


def drained(client):
    return not pending(client)


def test_default_reclaim_idle_time_is_60_seconds(client):
    consumer = Consumer(client, Recorder(), "w")
    assert consumer.claim_idle_ms == 60_000
    assert consumer.max_attempts == 3


def test_creates_missing_stream_and_group_from_id_zero(client):
    consumer = make_consumer(client, Recorder())
    consumer.ensure_group()

    groups = client.xinfo_groups(JOB_STREAM)
    assert [g["name"] for g in groups] == [GROUP.encode()]
    assert groups[0]["last-delivered-id"] == b"0-0"


def test_existing_group_is_kept(client):
    consumer = make_consumer(client, Recorder())
    consumer.ensure_group()
    add_job(client)
    deliver_without_ack(client)

    consumer.ensure_group()  # BUSYGROUP is ignored

    assert len(pending(client)) == 1


def test_other_group_creation_errors_are_raised(client):
    client.set(JOB_STREAM, "not a stream")
    with pytest.raises(redis.ResponseError, match="WRONGTYPE"):
        make_consumer(client, Recorder()).ensure_group()


def test_processes_and_acks_jobs_queued_before_startup(client):
    _, first = add_job(client, pr_number=1)
    _, second = add_job(client, pr_number=2)
    handler = Recorder()

    with Running(make_consumer(client, handler)):
        wait_until(lambda: len(handler.jobs) == 2 and drained(client), message="both jobs")

    assert handler.ids == [first["delivery_id"], second["delivery_id"]]
    job = handler.jobs[0]
    assert (job.repo, job.pr_number, job.head_sha, job.action, job.enqueued_at) == (
        first["repo"], 1, first["head_sha"], "opened", first["enqueued_at"])
    assert dead_entries(client) == []


def test_takes_one_message_at_a_time(client):
    for _ in range(3):
        add_job(client)
    seen = []

    consumer = make_consumer(client, lambda job: seen.append(len(pending(client))))
    consumer.ensure_group()
    for _ in range(3):
        consumer.run_once(Stop())

    assert seen == [1, 1, 1]


def test_acks_only_after_the_handler_returns(client):
    add_job(client)
    during = []
    consumer = make_consumer(client, lambda job: during.append(len(pending(client))))
    consumer.ensure_group()

    consumer.run_once(Stop())

    assert during == [1]
    assert drained(client)


def test_failed_job_stays_pending_until_idle_then_is_redelivered(client):
    add_job(client)
    handler = Recorder(failures=1)
    consumer = make_consumer(client, handler, claim_idle_ms=1000)
    consumer.ensure_group()

    consumer.run_once(Stop())
    consumer.run_once(Stop())  # not idle long enough yet

    assert len(handler.jobs) == 1
    assert [p["times_delivered"] for p in pending(client)] == [1]
    assert dead_entries(client) == []

    time.sleep(1.1)
    consumer.run_once(Stop())

    assert len(handler.jobs) == 2
    assert drained(client)
    assert dead_entries(client) == []


def test_always_failing_job_is_dead_lettered_after_3_attempts(client):
    entry_id, job = add_job(client)
    original = client.xrange(JOB_STREAM)[0][1][b"payload"]
    handler = Recorder(failures=99, error="diff fetch exploded")

    with Running(make_consumer(client, handler)):
        wait_until(lambda: dead_entries(client), message="dead letter")
        time.sleep(CLAIM_IDLE_MS * 3 / 1000)  # no further redelivery

    assert len(handler.jobs) == 3
    assert drained(client)
    [dead] = dead_entries(client)
    assert dead[b"payload"] == original
    assert dead[b"error"] == b"RuntimeError: diff fetch exploded"


def test_job_that_succeeds_on_the_third_attempt_is_not_dead_lettered(client):
    add_job(client)
    handler = Recorder(failures=2)

    with Running(make_consumer(client, handler)):
        wait_until(lambda: len(handler.jobs) == 3 and drained(client), message="success")

    assert dead_entries(client) == []


def test_attempts_are_counted_by_redis_across_workers(client):
    add_job(client)
    handlers = [Recorder(failures=9, error=f"failure {n}") for n in range(3)]

    for number, handler in enumerate(handlers):
        consumer = make_consumer(client, handler, name=f"worker-{number}")
        consumer.ensure_group()
        wait_until(lambda: consumer.run_once(Stop()), message="delivery")

    assert [len(h.jobs) for h in handlers] == [1, 1, 1]
    [dead] = dead_entries(client)
    assert dead[b"error"] == b"RuntimeError: failure 2"
    assert drained(client)


def test_job_delivered_3_times_without_finishing_is_not_run_again(client):
    _, job = add_job(client)
    make_consumer(client, Recorder()).ensure_group()
    [(_, [(entry_id, _)])] = deliver_without_ack(client)
    for _ in range(2):
        client.xclaim(JOB_STREAM, GROUP, "crashed-worker", 0, [entry_id])
    assert pending(client)[0]["times_delivered"] == 3
    handler = Recorder()

    with Running(make_consumer(client, handler)):
        wait_until(lambda: dead_entries(client), message="dead letter")

    assert handler.jobs == []
    assert drained(client)
    [dead] = dead_entries(client)
    assert json.loads(dead[b"payload"]) == job
    assert b"attempt limit" in dead[b"error"]


def test_last_error_is_kept_when_the_dead_letter_write_fails(client):
    add_job(client)
    client.set(DEAD_STREAM, "wrong type")  # XADD to the dead stream fails
    handler = Recorder(failures=99, error="the real cause")
    consumer = make_consumer(client, handler)
    consumer.ensure_group()

    for _ in range(2):
        wait_until(lambda: consumer.run_once(Stop()), message="delivery")
    with pytest.raises(redis.ResponseError):
        wait_until(lambda: consumer.run_once(Stop()), message="third delivery")

    # Neither half of the dead-letter happened.
    assert len(pending(client)) == 1

    client.delete(DEAD_STREAM)
    wait_until(lambda: consumer.run_once(Stop()), message="fourth delivery")

    assert len(handler.jobs) == 3
    assert drained(client)
    [dead] = dead_entries(client)
    assert b"the real cause" in dead[b"error"]


def test_dead_letter_skips_a_job_that_is_no_longer_pending(client):
    add_job(client)

    def handler(job):
        # Another worker finishes the entry while this attempt is running.
        client.xack(JOB_STREAM, GROUP, pending(client)[0]["message_id"])
        raise RuntimeError("late failure")

    consumer = make_consumer(client, handler, max_attempts=1)
    consumer.ensure_group()
    consumer.run_once(Stop())

    assert dead_entries(client) == []
    assert drained(client)


def test_reclaim_reaches_a_stale_entry_behind_many_fresh_ones(client):
    ids = [add_job(client)[0] for _ in range(35)]
    make_consumer(client, Recorder()).ensure_group()
    for _ in ids:
        deliver_without_ack(client)
    client.xclaim(JOB_STREAM, GROUP, "crashed-worker", 0, [ids[-1]], idle=120_000)
    handler = Recorder()
    consumer = make_consumer(client, handler, claim_idle_ms=60_000, block_ms=10)

    for _ in range(10):
        consumer.run_once(Stop())

    assert len(handler.jobs) == 1
    assert len(pending(client)) == 34


def test_new_jobs_are_not_starved_by_stale_ones(client):
    stale = [add_job(client)[1]["delivery_id"] for _ in range(3)]
    make_consumer(client, Recorder()).ensure_group()
    for _ in stale:
        deliver_without_ack(client)
    _, fresh = add_job(client)
    time.sleep(CLAIM_IDLE_MS / 1000 + 0.05)
    handler = Recorder()
    consumer = make_consumer(client, handler)

    consumer.run_once(Stop())

    assert handler.ids == [stale[0], fresh["delivery_id"]]


def test_entry_deleted_from_the_stream_while_pending_is_dropped(client):
    entry_id, _ = add_job(client)
    make_consumer(client, Recorder()).ensure_group()
    deliver_without_ack(client)
    client.xdel(JOB_STREAM, entry_id)
    _, later = add_job(client)
    handler = Recorder()

    with Running(make_consumer(client, handler)):
        wait_until(lambda: handler.jobs and drained(client), message="later job")

    assert handler.ids == [later["delivery_id"]]


MALFORMED = {
    "not json": {"payload": "{not json"},
    "empty": {"payload": ""},
    "not utf-8": {"payload": b"\xff\xfe\x00"},
    "array": {"payload": "[1, 2]"},
    "deeply nested": {"payload": "[" * 100_000},
    "missing fields": {"payload": '{"delivery_id": "d-1"}'},
    "wrong type": {"payload": json.dumps(job_payload(pr_number="42"))},
    "no payload field": {"other": "value"},
}


@pytest.mark.parametrize("fields", MALFORMED.values(), ids=MALFORMED.keys())
def test_malformed_payload_is_dead_lettered_and_does_not_stop_the_loop(client, fields):
    client.xadd(JOB_STREAM, fields)
    _, good = add_job(client)
    handler = Recorder()

    with Running(make_consumer(client, handler)):
        wait_until(
            lambda: dead_entries(client) and handler.jobs and drained(client),
            message="dead letter and good job")

    assert handler.ids == [good["delivery_id"]]
    [dead] = dead_entries(client)
    expected = fields.get("payload", b"")
    assert dead[b"payload"] == (expected.encode() if isinstance(expected, str) else expected)
    assert dead[b"error"].startswith(b"InvalidPayload: ")


def test_recreates_a_lost_group(client, caplog):
    handler = Recorder()
    with Running(make_consumer(client, handler)):
        add_job(client)
        wait_until(lambda: len(handler.jobs) == 1 and drained(client), message="first job")

        client.delete(JOB_STREAM)  # as after a restart without persistence
        _, after = add_job(client)
        wait_until(lambda: after["delivery_id"] in handler.ids, message="job after loss")

        client.xgroup_destroy(JOB_STREAM, GROUP)
        _, last = add_job(client)
        wait_until(lambda: last["delivery_id"] in handler.ids, message="job after destroy")


def proxied(redis_url):
    parts = urlsplit(redis_url)
    proxy = Proxy(parts.hostname, parts.port or 6379)
    netloc = f"127.0.0.1:{proxy.port}"
    if parts.password is not None:
        netloc = f"{parts.username or ''}:{parts.password}@{netloc}"
    return proxy, parts._replace(netloc=netloc).geturl()


@pytest.mark.parametrize("down_at_startup", [True, False], ids=["at startup", "while running"])
def test_survives_a_redis_outage(client, redis_url, caplog, down_at_startup):
    caplog.set_level(logging.INFO)
    proxy, url = proxied(redis_url)
    worker_client = connect(url)
    handler = Recorder()
    if down_at_startup:
        proxy.down()
    try:
        with Running(make_consumer(worker_client, handler)) as running:
            if not down_at_startup:
                add_job(client)
                wait_until(lambda: handler.jobs and drained(client), message="first job")
                proxy.down()
            wait_until(lambda: proxy.refused >= 2, message="reconnect attempts")
            assert running.thread.is_alive()

            _, job = add_job(client)
            proxy.up()
            wait_until(
                lambda: job["delivery_id"] in handler.ids and drained(client),
                message="job after outage")
    finally:
        worker_client.close()
        proxy.close()

    assert any("redis error" in r.getMessage() for r in caplog.records)


def test_job_whose_ack_is_lost_to_an_outage_is_redelivered(client, redis_url, caplog):
    proxy, url = proxied(redis_url)
    worker_client = connect(url)
    calls = []

    def handler(job):
        calls.append(job)
        if len(calls) == 1:
            proxy.down()

    try:
        add_job(client)
        with Running(make_consumer(worker_client, handler)):
            wait_until(lambda: proxy.refused >= 1, message="outage")
            proxy.up()
            wait_until(lambda: len(calls) == 2 and drained(client), message="redelivery")
    finally:
        worker_client.close()
        proxy.close()

    [failure] = [r for r in caplog.records if r.getMessage() == "redis error during job"]
    assert failure.delivery_id == calls[0].delivery_id


def test_stop_finishes_the_current_job_and_takes_no_more(client):
    add_job(client)
    add_job(client)
    stop = Stop()
    calls = []

    def handler(job):
        calls.append(job)
        stop.request()

    make_consumer(client, handler).run(stop)

    assert len(calls) == 1
    assert drained(client)
    assert client.xinfo_groups(JOB_STREAM)[0]["entries-read"] == 1


def test_stop_interrupts_the_wait_during_an_outage():
    unreachable = connect("redis://127.0.0.1:1/0")
    consumer = make_consumer(unreachable, Recorder())
    with Running(consumer):
        time.sleep(1.5)
        started = time.monotonic()
    assert time.monotonic() - started < 4
    unreachable.close()


def test_every_job_log_line_carries_delivery_id(client, caplog):
    caplog.set_level(logging.DEBUG)
    _, job = add_job(client)

    def handler(job):
        logging.getLogger("some.library").info("working")
        raise RuntimeError("boom")

    with Running(make_consumer(client, handler)):
        wait_until(lambda: dead_entries(client), message="dead letter")

    from logs import JsonFormatter

    lines = [json.loads(JsonFormatter().format(r)) for r in caplog.records]
    job_lines = [r for r in caplog.records if getattr(r, "entry_id", None)]
    assert job_lines
    assert all(r.delivery_id == job["delivery_id"] for r in job_lines)
    library = [r for r in caplog.records if r.name == "some.library"]
    assert [r.delivery_id for r in library] == [job["delivery_id"]] * 3
    assert {line["msg"] for line in lines} >= {"job started", "job failed", "job dead-lettered"}


def test_secrets_stay_out_of_dead_entries_and_logs(client, monkeypatch, caplog):
    secret = "plain-looking-secret-value"
    monkeypatch.setenv("GITHUB_TOKEN", secret)
    add_job(client)

    def handler(job):
        raise RuntimeError(f"401 for token {secret} and ghp_{'x' * 36}")

    with Running(make_consumer(client, handler)):
        wait_until(lambda: dead_entries(client), message="dead letter")

    from logs import JsonFormatter

    output = "\n".join(JsonFormatter().format(r) for r in caplog.records)
    [dead] = dead_entries(client)
    for text in (output, dead[b"error"].decode()):
        assert secret not in text
        assert "ghp_" not in text
    assert "[REDACTED]" in dead[b"error"].decode()
