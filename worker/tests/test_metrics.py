"""M4-03: Prometheus metrics of the worker and the queue (real Redis, fake clock)."""

import json

import pytest
import redis
from prometheus_client import CollectorRegistry, generate_latest

import metrics
from conftest import add_job, job_payload, make_consumer
from consumer import DEAD_STREAM, GROUP, JOB_STREAM, Stop


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


def text(m):
    return generate_latest(m.registry).decode()


def value(m, name, **labels):
    found = m.registry.get_sample_value(name, labels)
    return found


@pytest.fixture
def worker_metrics(client):
    clock = Clock()
    m = metrics.WorkerMetrics(client=client, clock=clock, cache_seconds=5)
    m.test_clock = clock
    yield m
    metrics.install(None)


def run_one(client, handler, m, **kwargs):
    consumer = make_consumer(client, handler, metrics=m, **kwargs)
    consumer.ensure_group()
    consumer.run_once(Stop())
    return consumer


def test_every_result_has_a_series_from_the_start(worker_metrics):
    for result in metrics.RESULTS:
        assert value(worker_metrics, "reviewloop_worker_jobs_total", result=result) == 0
    for service in metrics.SERVICES:
        for outcome in ("ok", "error"):
            assert value(worker_metrics, "reviewloop_worker_external_calls_total",
                         service=service, outcome=outcome) == 0


def test_a_completed_job_is_counted_with_its_duration(client, worker_metrics):
    add_job(client)
    run_one(client, lambda job: None, worker_metrics)
    assert value(worker_metrics, "reviewloop_worker_jobs_total", result="done") == 1
    assert value(worker_metrics, "reviewloop_worker_job_duration_seconds_count") == 1


def test_a_failed_attempt_is_retried_and_the_last_one_dead_lettered(client, worker_metrics):
    add_job(client)

    def boom(job):
        raise RuntimeError("boom")

    consumer = make_consumer(client, boom, metrics=worker_metrics, claim_idle_ms=1, max_attempts=2)
    consumer.ensure_group()
    consumer.run_once(Stop())
    assert value(worker_metrics, "reviewloop_worker_jobs_total", result="retried") == 1
    for _ in range(40):
        if value(worker_metrics, "reviewloop_worker_jobs_total", result="dead_lettered"):
            break
        consumer.run_once(Stop())
    assert value(worker_metrics, "reviewloop_worker_jobs_total", result="dead_lettered") == 1
    assert value(worker_metrics, "reviewloop_worker_reclaims_total") >= 1


def test_a_skipped_job_is_counted_as_skipped(client, worker_metrics):
    from records import Result
    add_job(client)
    run_one(client, lambda job: Result(skipped=True), worker_metrics)
    assert value(worker_metrics, "reviewloop_worker_jobs_total", result="skipped") == 1


def test_queue_depth_is_read_from_redis(client, worker_metrics):
    for _ in range(3):
        add_job(client)
    m = worker_metrics
    # Before the group exists: three entries in the stream, nothing pending.
    out = text(m)
    assert "reviewloop_queue_stream_length 3.0" in out
    assert "reviewloop_queue_scrape_up 1.0" in out
    # One delivered and left pending, two unread.
    client.xgroup_create(JOB_STREAM, GROUP, id="0", mkstream=True)
    client.xreadgroup(GROUP, "crashed", {JOB_STREAM: ">"}, count=1)
    m.test_clock.now += 10  # past the cache
    out = text(m)
    assert "reviewloop_queue_pending_entries 1.0" in out
    assert "reviewloop_queue_unread_entries 2.0" in out
    assert "reviewloop_queue_backlog_entries 3.0" in out
    assert "reviewloop_dead_stream_length 0.0" in out


def test_oldest_pending_age_uses_the_entry_id_and_the_clock(client, worker_metrics):
    m = worker_metrics
    m.test_clock.now = 1_800_000_000.0
    client.xgroup_create(JOB_STREAM, GROUP, id="0", mkstream=True)
    client.xadd(JOB_STREAM, {"payload": json.dumps(job_payload())}, id="1799999900000-0")
    client.xreadgroup(GROUP, "crashed", {JOB_STREAM: ">"}, count=1)
    assert value(m, "reviewloop_queue_oldest_pending_age_seconds") == pytest.approx(100.0)
    # Nothing pending: zero.
    entries = client.xpending_range(JOB_STREAM, GROUP, min="-", max="+", count=10)
    client.xack(JOB_STREAM, GROUP, entries[0]["message_id"])
    m.test_clock.now += 10
    assert value(m, "reviewloop_queue_oldest_pending_age_seconds") == 0


def test_the_dead_stream_length_is_reported(client, worker_metrics):
    client.xadd(DEAD_STREAM, {"payload": "x", "error": "y"})
    assert "reviewloop_dead_stream_length 1.0" in text(worker_metrics)


def test_queue_numbers_are_cached_between_scrapes(client, worker_metrics):
    add_job(client)
    assert "reviewloop_queue_stream_length 1.0" in text(worker_metrics)
    add_job(client)
    assert "reviewloop_queue_stream_length 1.0" in text(worker_metrics)  # cached
    worker_metrics.test_clock.now += 6
    assert "reviewloop_queue_stream_length 2.0" in text(worker_metrics)


def test_a_redis_error_is_a_scrape_metric_not_an_exception(client):
    class Broken:
        def xlen(self, *_):
            raise redis.ConnectionError("down")

        def __getattr__(self, name):
            raise redis.ConnectionError("down")

    m = metrics.WorkerMetrics(client=Broken(), clock=Clock())
    out = text(m)  # does not raise
    assert "reviewloop_queue_scrape_up 0.0" in out
    assert "reviewloop_queue_scrape_errors_total 1.0" in out
    # And the next scrape works again when Redis is back.
    m2 = metrics.WorkerMetrics(client=client, clock=Clock())
    assert "reviewloop_queue_scrape_up 1.0" in text(m2)


def test_external_calls_are_timed_and_errors_counted(worker_metrics):
    metrics.install(worker_metrics)

    @metrics.external("github")
    def fine():
        return 7

    @metrics.external("gemini")
    def broken():
        raise ValueError("secret-token-123")

    assert fine() == 7
    with pytest.raises(ValueError):
        broken()
    assert value(worker_metrics, "reviewloop_worker_external_calls_total",
                 service="github", outcome="ok") == 1
    assert value(worker_metrics, "reviewloop_worker_external_calls_total",
                 service="gemini", outcome="error") == 1
    assert value(worker_metrics, "reviewloop_worker_external_call_duration_seconds_count",
                 service="github") == 1
    assert "secret-token-123" not in text(worker_metrics)


def test_the_decorator_is_a_no_op_without_metrics():
    metrics.install(None)

    @metrics.external("github")
    def fine():
        return 1

    assert fine() == 1


def test_a_broken_metrics_object_never_breaks_a_job(client, worker_metrics):
    worker_metrics.jobs = None  # using it raises
    worker_metrics.job_duration = None
    add_job(client)
    seen = []
    run_one(client, lambda job: seen.append(job), worker_metrics)
    assert len(seen) == 1
    assert not client.xpending_range(JOB_STREAM, GROUP, min="-", max="+", count=10)


def test_no_job_data_in_the_output(client, worker_metrics):
    secret = "ghp_" + "a" * 36
    add_job(client, delivery_id="delivery-xyz-999", repo="octo-org/private-repo", head_sha="b" * 40)
    metrics.install(worker_metrics)

    def handler(job):
        @metrics.external("github")
        def call():
            raise RuntimeError(f"token {secret} for {job.repo}")
        call()

    run_one(client, handler, worker_metrics)
    out = text(worker_metrics)
    for bad in ("delivery-xyz-999", "octo-org", "private-repo", "b" * 40, secret, "token "):
        assert bad not in out


def test_the_worker_metrics_address_rules(monkeypatch):
    monkeypatch.delenv("METRICS_ADDR", raising=False)
    assert metrics.listen_address() == ("", 9101)
    monkeypatch.setenv("METRICS_ADDR", "127.0.0.1:9999")
    assert metrics.listen_address() == ("127.0.0.1", 9999)
    monkeypatch.setenv("METRICS_ADDR", ":9200")
    assert metrics.listen_address() == ("", 9200)
    monkeypatch.setenv("METRICS_ADDR", "off")
    assert metrics.listen_address() is None
    monkeypatch.setenv("METRICS_ADDR", "garbage")
    assert metrics.listen_address() is None


def test_the_server_serves_metrics_and_only_metrics(client, worker_metrics):
    import urllib.error
    import urllib.request

    server = metrics.start_server(worker_metrics, ("127.0.0.1", 0))
    try:
        port = server.server_address[1]
        body = urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5).read().decode()
        assert "reviewloop_worker_jobs_total" in body
        assert "reviewloop_queue_scrape_up" in body
    finally:
        server.shutdown()
        server.server_close()
    # A taken port is an error value, not a crash.
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen()
    try:
        assert metrics.start_server(worker_metrics, ("127.0.0.1", s.getsockname()[1])) is None
    finally:
        s.close()
