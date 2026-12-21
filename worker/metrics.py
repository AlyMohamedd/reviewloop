"""Prometheus metrics of the worker and the queue (ticket M4-03).

Served on a port of their own (METRICS_ADDR, default :9101, "off" turns them
off), never on a port that takes requests from outside.

Labels come from the fixed sets below and from nothing else: no repository,
pull request, delivery id, user, token, error text or diff ever becomes a label
value or a metric name. Every update is guarded, so a bug in this file or an
unreachable Redis can never fail or delay a job.
"""

import functools
import logging
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import redis
from prometheus_client import CollectorRegistry, Counter, Histogram
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily
from prometheus_client.exposition import CONTENT_TYPE_LATEST, generate_latest

import tracing

log = logging.getLogger("worker")

DEFAULT_PORT = 9101
# The complete sets of label values.
RESULTS = ("done", "skipped", "retried", "dead_lettered")
SERVICES = ("github", "gemini")
_STATUS_TO_RESULT = {"completed": "done", "skipped": "skipped", "retrying": "retried",
                     "dead": "dead_lettered"}

JOB_STREAM = "reviews:jobs"
DEAD_STREAM = "reviews:dead"
GROUP = "reviewers"


class _QueueCollector:
    """Queue depth, read from Redis when scraped and cached for a few seconds."""

    def __init__(self, client, clock, cache_seconds):
        self.client, self.clock, self.cache_seconds = client, clock, cache_seconds
        self._lock = threading.Lock()
        self._at = None
        self._values = {}
        self._up = 0
        self._errors = 0

    def _read(self):
        stream_length = self.client.xlen(JOB_STREAM)
        dead_length = self.client.xlen(DEAD_STREAM)
        pending = unread = 0
        oldest_age = 0.0
        for group in self.client.xinfo_groups(JOB_STREAM) if stream_length else []:
            if _text(group.get("name")) != GROUP:
                continue
            pending = int(group.get("pending") or 0)
            lag = group.get("lag")
            # None: Redis cannot tell (entries were deleted); count what it can.
            unread = int(lag) if lag is not None else 0
            if pending:
                first = self.client.xpending(JOB_STREAM, GROUP).get("min")
                if first:
                    ms = int(_text(first).split("-")[0])
                    oldest_age = max(0.0, self.clock() - ms / 1000)
        return {"stream_length": stream_length, "dead_length": dead_length,
                "pending": pending, "unread": unread, "oldest_age": oldest_age}

    def _refresh(self):
        now = self.clock()
        if self._at is not None and 0 <= now - self._at < self.cache_seconds:
            return
        self._at = now
        try:
            self._values = self._read()
            self._up = 1
        except Exception:
            # A Redis error is a number here, never an exception in a scrape.
            self._values = {}
            self._up = 0
            self._errors += 1

    def collect(self):
        try:
            with self._lock:
                self._refresh()
                values, up, errors = dict(self._values), self._up, self._errors
        except Exception:
            return
        def gauge(name, doc, key):
            if key in values:
                family = GaugeMetricFamily(name, doc)
                family.add_metric([], values[key])
                yield family
        yield from gauge("reviewloop_queue_stream_length", "Entries in the job stream.", "stream_length")
        yield from gauge("reviewloop_queue_pending_entries",
                         "Entries delivered to a worker and not yet acknowledged.", "pending")
        yield from gauge("reviewloop_queue_unread_entries",
                         "Entries no worker has read yet.", "unread")
        if "pending" in values:
            family = GaugeMetricFamily("reviewloop_queue_backlog_entries",
                                       "Pending plus unread entries: the work still to do.")
            family.add_metric([], values["pending"] + values["unread"])
            yield family
        yield from gauge("reviewloop_queue_oldest_pending_age_seconds",
                         "Age of the oldest pending entry, from its stream ID; 0 if none.", "oldest_age")
        yield from gauge("reviewloop_dead_stream_length", "Entries in the dead-letter stream.", "dead_length")
        up_family = GaugeMetricFamily("reviewloop_queue_scrape_up",
                                      "1 if the last read of the queue from Redis worked.")
        up_family.add_metric([], up)
        yield up_family
        errors_family = CounterMetricFamily("reviewloop_queue_scrape_errors",
                                            "Reads of the queue from Redis that failed.")
        errors_family.add_metric([], errors)
        yield errors_family


def _text(value):
    return value.decode() if isinstance(value, bytes) else str(value)


class WorkerMetrics:
    def __init__(self, client=None, clock=time.time, cache_seconds=5, registry=None):
        self.registry = registry or CollectorRegistry()
        self.jobs = Counter("reviewloop_worker_jobs_total", "Job attempts by result.",
                            ["result"], registry=self.registry)
        self.job_duration = Histogram(
            "reviewloop_worker_job_duration_seconds", "Time the handler took per attempt.",
            buckets=(.1, .5, 1, 2.5, 5, 10, 20, 30, 45, 60), registry=self.registry)
        self.reclaims = Counter("reviewloop_worker_reclaims", "Stale entries taken over from another worker.",
                                registry=self.registry)
        self.external_calls = Counter("reviewloop_worker_external_calls_total",
                                      "Calls to GitHub and Gemini by outcome.",
                                      ["service", "outcome"], registry=self.registry)
        self.external_duration = Histogram(
            "reviewloop_worker_external_call_duration_seconds", "Time per call, by service.",
            ["service"], buckets=(.05, .1, .25, .5, 1, 2.5, 5, 10, 20, 40), registry=self.registry)
        for result in RESULTS:
            self.jobs.labels(result)
        for service in SERVICES:
            self.external_duration.labels(service)
            for outcome in ("ok", "error"):
                self.external_calls.labels(service, outcome)
        if client is not None:
            self.registry.register(_QueueCollector(client, clock, cache_seconds))

    def _safe(self, update):
        try:
            update()
        except Exception:
            pass

    def job_attempt(self, status, duration_ms=None):
        result = _STATUS_TO_RESULT.get(status)
        if result is None:
            return
        self._safe(lambda: self.jobs.labels(result).inc())
        if duration_ms is not None:
            self._safe(lambda: self.job_duration.observe(duration_ms / 1000))

    def reclaimed(self):
        self._safe(lambda: self.reclaims.inc())

    def external_call(self, service, outcome, seconds):
        def update():
            self.external_calls.labels(service, outcome).inc()
            self.external_duration.labels(service).observe(seconds)
        self._safe(update)


_active = None


def install(worker_metrics):
    """The metrics that external() reports to; None turns it off."""
    global _active
    _active = worker_metrics


def external(service):
    """Decorator: time a call to GitHub or Gemini and count it ok or error. The
    error itself is not looked at, kept or re-raised differently."""
    def wrap(function):
        @functools.wraps(function)
        def timed(*args, **kwargs):
            target, start = _active, time.monotonic()
            try:
                with tracing.external_span(service):
                    result = function(*args, **kwargs)
            except BaseException:
                if target:
                    target.external_call(service, "error", time.monotonic() - start)
                raise
            if target:
                target.external_call(service, "ok", time.monotonic() - start)
            return result
        return timed
    return wrap


def listen_address(environ=os.environ):
    """(host, port) from METRICS_ADDR, or None for off or an unusable value."""
    value = environ.get("METRICS_ADDR", "").strip()
    if value == "":
        return ("", DEFAULT_PORT)
    if value == "off":
        return None
    host, _, port = value.rpartition(":")
    try:
        number = int(port)
    except ValueError:
        log.warning("METRICS_ADDR is not host:port or off, so there are no metrics")
        return None
    if not 0 <= number <= 65535:
        log.warning("METRICS_ADDR has a port out of range, so there are no metrics")
        return None
    return (host, number)


def start_server(worker_metrics, address):
    """Serve /metrics and nothing else on a thread. None if the port cannot be opened."""
    registry = worker_metrics.registry

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.split("?")[0] != "/metrics":
                self.send_error(404)
                return
            try:
                body = generate_latest(registry)
            except Exception:
                self.send_error(500)
                return
            self.send_response(200)
            self.send_header("Content-Type", CONTENT_TYPE_LATEST)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass  # no request line in any log

    try:
        server = ThreadingHTTPServer(address, Handler)
    except OSError as exc:
        log.warning("metrics server not started", extra={"error": type(exc).__name__})
        return None
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="metrics", daemon=True).start()
    return server
