"""M4-04: tracing (in-memory exporter; no collector, no network except a closed local port)."""

import json
import logging
import time

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

import metrics
import tracing
from conftest import job_payload, make_consumer, pending
from consumer import JOB_STREAM, Stop

TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
GATEWAY_SPAN = "00f067aa0ba902b7"
# Built in pieces so that the repository's secret scan does not take it for a token.
FAKE_TOKEN = "gh" + "p_" + "A1b2C3d4" * 5
TRACEPARENT = f"00-{TRACE_ID}-{GATEWAY_SPAN}-01"


@pytest.fixture
def exporter():
    memory = InMemorySpanExporter()
    assert tracing.setup(environ={}, exporter=memory)
    yield memory
    tracing.shutdown()
    metrics.install(None)


@pytest.fixture(autouse=True)
def off_afterwards():
    yield
    tracing.shutdown()


def add(client, traceparent=None, **overrides):
    fields = {"payload": json.dumps(job_payload(**overrides))}
    if traceparent is not None:
        fields["traceparent"] = traceparent
    return client.xadd(JOB_STREAM, fields)


def run_one(client, handler):
    consumer = make_consumer(client, handler)
    consumer.ensure_group()
    consumer.run_once(Stop())


def test_it_is_off_without_an_endpoint():
    assert tracing.setup(environ={}) is False
    assert not tracing.enabled()
    with tracing.job_span(TRACEPARENT.encode()) as trace_id:
        assert trace_id == ""
    with tracing.external_span("github"):
        pass


def test_a_blank_endpoint_is_off():
    assert tracing.setup(environ={"OTEL_EXPORTER_OTLP_ENDPOINT": "  "}) is False


def test_the_job_span_continues_the_gateways_trace(client, exporter):
    add(client, TRACEPARENT.encode())
    run_one(client, lambda job: None)
    (span,) = exporter.get_finished_spans()
    assert span.name == "worker.job"
    assert format(span.context.trace_id, "032x") == TRACE_ID
    assert format(span.parent.span_id, "016x") == GATEWAY_SPAN


def test_log_lines_of_the_job_carry_the_trace_id(client, exporter, caplog):
    add(client, TRACEPARENT)
    with caplog.at_level(logging.INFO):
        run_one(client, lambda job: logging.getLogger("worker.handler").info("working"))
    lines = [r for r in caplog.records if r.name in ("worker.consumer", "worker.handler", "worker")]
    started = [r for r in caplog.records if r.getMessage() == "job started"]
    assert started and all(getattr(r, "trace_id", None) == TRACE_ID for r in started)
    assert any(getattr(r, "trace_id", None) == TRACE_ID for r in lines)


def test_an_entry_without_a_traceparent_still_works(client, exporter):
    add(client)
    done = []
    run_one(client, lambda job: done.append(job))
    assert len(done) == 1
    (span,) = exporter.get_finished_spans()
    assert span.parent is None  # a new trace
    assert pending(client) == []


@pytest.mark.parametrize("bad", ["", "garbage", "00-zz-yy-01", "00-" + "0" * 32 + "-" + "0" * 16 + "-01", "x" * 5000])
def test_a_broken_traceparent_does_not_fail_the_job(client, exporter, bad):
    add(client, bad)
    done = []
    run_one(client, lambda job: done.append(job))
    assert len(done) == 1


def test_off_means_no_trace_id_in_logs(client, caplog):
    add(client, TRACEPARENT)
    with caplog.at_level(logging.INFO):
        run_one(client, lambda job: None)
    assert not any(hasattr(r, "trace_id") for r in caplog.records)


def test_nothing_identifying_is_in_a_span(client, exporter):
    repo, delivery = "acme-secret-repo", "d-very-unique-delivery-777"
    add(client, TRACEPARENT, delivery_id=delivery, repo=repo + "/widgets")

    @metrics.external("github")
    def call():
        return "diff --git a/secret.py b/secret.py"

    def handler(job):
        call()
        raise RuntimeError(f"token {FAKE_TOKEN} for {repo} {delivery}")

    run_one(client, handler)
    spans = exporter.get_finished_spans()
    assert {s.name for s in spans} == {"worker.job", "worker.external_call"}
    for span in spans:
        blob = json.dumps({"name": span.name, "attrs": dict(span.attributes or {}),
                           "status": [str(span.status.status_code), span.status.description],
                           "events": [e.name for e in span.events], "res": dict(span.resource.attributes)})
        for forbidden in (repo, delivery, "gh" + "p_", FAKE_TOKEN, "diff --git", "secret.py", "RuntimeError", "token"):
            assert forbidden not in blob, (span.name, forbidden)
    external = next(s for s in spans if s.name == "worker.external_call")
    assert dict(external.attributes) == {"peer.service": "github"}
    assert external.parent is not None  # a child of the job span


def test_an_error_in_an_external_call_marks_the_span_without_a_message(exporter):
    @metrics.external("gemini")
    def boom():
        raise ValueError("secret text")

    with pytest.raises(ValueError):
        boom()
    (span,) = exporter.get_finished_spans()
    assert span.status.status_code.name == "ERROR" and not span.status.description


def test_an_unreachable_collector_neither_fails_nor_delays_a_job(client):
    # Port 9 on loopback: discard, nothing listens. Spans are queued and dropped.
    assert tracing.setup(environ={"OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:9"})
    add(client, TRACEPARENT)
    done = []
    started = time.monotonic()
    run_one(client, lambda job: done.append(job))
    assert len(done) == 1
    assert time.monotonic() - started < 1.0
    started = time.monotonic()
    tracing.shutdown()
    assert time.monotonic() - started < 15


def test_the_queue_is_bounded():
    assert 0 < tracing.MAX_QUEUE <= 2048
    assert tracing.EXPORT_TIMEOUT_MS <= 5000
