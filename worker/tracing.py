"""Tracing with OpenTelemetry (ticket M4-04). Off unless OTEL_EXPORTER_OTLP_ENDPOINT is set.

What is recorded is fixed: the name of a span and, for a call to GitHub or
Gemini, which of the two it was. Never a repository, pull request, delivery id,
token or diff, in a span or in an error status. The trace id is added to the job's
log lines instead, so a log line leads to its trace and the other way round.

Tracing never fails or delays a job. Spans are queued in memory (bounded) and
exported by a background thread with a short timeout; if the collector is down
they are dropped. Every call here catches its own errors.
"""

import contextlib
import logging
import os

log = logging.getLogger("worker.tracing")

ENDPOINT_VARIABLE = "OTEL_EXPORTER_OTLP_ENDPOINT"
HEADER = b"traceparent"
SERVICE_NAME = "reviewloop-worker"

# Bounds: how many finished spans wait for export, how often they are sent, and
# how long one export may take. A job never waits for any of them.
MAX_QUEUE = 512
EXPORT_INTERVAL_MS = 2000
EXPORT_TIMEOUT_MS = 2000

_tracer = None
_provider = None


def enabled():
    return _tracer is not None


def endpoint(environ=os.environ):
    return environ.get(ENDPOINT_VARIABLE, "").strip()


def setup(environ=os.environ, exporter=None):
    """Turn tracing on if an endpoint is configured (or an exporter is given, in
    tests). Returns whether it is on. Never raises."""
    global _tracer, _provider
    try:
        if exporter is None and not endpoint(environ):
            return False
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor

        provider = TracerProvider(resource=Resource.create({"service.name": SERVICE_NAME}))
        if exporter is None:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            # The endpoint is read from the standard variable; short timeout, no retry storm.
            exporter = OTLPSpanExporter(timeout=EXPORT_TIMEOUT_MS / 1000)
            provider.add_span_processor(BatchSpanProcessor(
                exporter, max_queue_size=MAX_QUEUE, schedule_delay_millis=EXPORT_INTERVAL_MS,
                export_timeout_millis=EXPORT_TIMEOUT_MS, max_export_batch_size=128))
        else:
            provider.add_span_processor(SimpleSpanProcessor(exporter))
        _provider = provider
        _tracer = provider.get_tracer("reviewloop.worker")
        # The exporter's own warnings can name the collector address: keep them quiet.
        logging.getLogger("opentelemetry").setLevel(logging.CRITICAL)
        return True
    except Exception:
        log.warning("tracing could not be set up, so there are no traces")
        _tracer = _provider = None
        return False


def shutdown():
    """Send what is queued, within a bound, and stop."""
    global _tracer, _provider
    provider, _tracer, _provider = _provider, None, None
    if provider is not None:
        try:
            provider.shutdown()
        except Exception:
            pass


def trace_id_of(span):
    try:
        return format(span.get_span_context().trace_id, "032x")
    except Exception:
        return ""


@contextlib.contextmanager
def job_span(traceparent=None):
    """The span of one job attempt, a child of the gateway's span if the entry carried
    a traceparent. Yields the trace id ("" when tracing is off). The body's errors
    pass through untouched; the span only notes that there was one."""
    if _tracer is None:
        yield ""
        return
    try:
        from opentelemetry import context, trace
        from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
        carrier = {}
        if traceparent:
            value = traceparent.decode("ascii", "replace") if isinstance(traceparent, bytes) else str(traceparent)
            carrier["traceparent"] = value[:128]
        parent = TraceContextTextMapPropagator().extract(carrier)
        span = _tracer.start_span("worker.job", context=parent)
        token = context.attach(trace.set_span_in_context(span))
    except Exception:
        yield ""
        return
    try:
        yield trace_id_of(span)
    except BaseException:
        try:
            from opentelemetry.trace import Status, StatusCode
            span.set_status(Status(StatusCode.ERROR))  # no description: it could hold data
        except Exception:
            pass
        raise
    finally:
        try:
            context.detach(token)
            span.end()
        except Exception:
            pass


@contextlib.contextmanager
def external_span(service):
    """A child span for one call to GitHub or Gemini. service is "github" or "gemini"."""
    if _tracer is None:
        yield
        return
    try:
        span = _tracer.start_span("worker.external_call", attributes={"peer.service": service})
        from opentelemetry import context, trace
        token = context.attach(trace.set_span_in_context(span))
    except Exception:
        yield
        return
    try:
        yield
    except BaseException:
        try:
            from opentelemetry.trace import Status, StatusCode
            span.set_status(Status(StatusCode.ERROR))
        except Exception:
            pass
        raise
    finally:
        try:
            context.detach(token)
            span.end()
        except Exception:
            pass
