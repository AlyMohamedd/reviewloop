"""The read-only HTTP API over the records (docs/06-plan-m2.md, "API").

GET only. Everything under /api needs "Authorization: Bearer <DASHBOARD_TOKEN>";
without a usable token configured it is all refused. No CORS headers are sent.
The JSON shapes are documented in worker/README.md.
"""

import hashlib
import hmac
import json
import logging
import os
import re
import signal
import socket
import sys
import threading
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl

import psycopg
from psycopg.rows import dict_row

import migrate
from logs import error_text, setup_logging

HOST = "0.0.0.0"  # inside the container: Compose publishes it on 127.0.0.1 only
PORT = 8081
DEFAULT_LIMIT = 20
MAX_LIMIT = 100
CONNECT_TIMEOUT_SECONDS = 3
STATEMENT_TIMEOUT_MS = 3000
# For one connection as a whole, so that a client that trickles bytes, or reads
# its answer slowly, cannot hold a thread.
REQUEST_SECONDS = 15.0
MAX_CONNECTIONS = 16
_MAX_ID = 2**63 - 1
# The public value of .env.example starts with this.
_PLACEHOLDER = "change-me"

_NUMBER = re.compile(r"[0-9]{1,19}")
_REVIEW_PATH = re.compile(r"/api/reviews/([0-9]{1,19})")
_METHODS = frozenset(("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE",
                      "CONNECT"))
_SEVERITIES = ("info", "warning", "error")
_STATUSES = ("retrying", "completed", "skipped", "dead")

log = logging.getLogger("worker")


class BadRequest(Exception):
    pass


class NotFound(Exception):
    pass


class NoDatabase(Exception):
    pass


def usable_token(value):
    """The token to require, or "" (refuse everything) for none or the public
    placeholder."""
    value = value.strip()
    return "" if value.startswith(_PLACEHOLDER) else value


def authorized(header, token):
    scheme, _, presented = (header or "").partition(" ")
    if not token or scheme.lower() != "bearer":
        return False
    try:
        presented = presented.strip().encode("latin-1")  # the bytes as sent
    except UnicodeEncodeError:
        return False
    # Digests, so that not even the token's length shows in the time taken.
    return hmac.compare_digest(hashlib.sha256(presented).digest(),
                               hashlib.sha256(token.encode("utf-8", "surrogateescape")).digest())


# Queries. Every value from a request is passed as a parameter.

_SELECT = """
SELECT j.id, j.delivery_id, j.repo, j.pr_number, j.head_sha, j.action, j.status, j.attempts,
       j.enqueued_at, j.started_at, j.finished_at, j.duration_ms, j.error,
       r.id AS review_id, r.reviewer, r.model, r.posted, r.sample, r.truncated, r.created_at,
       r.summary, r.failed_files, r.dropped_files, r.more_dropped,
       coalesce(r.dropped_count, cardinality(r.dropped_files)) AS dropped_count,
       f.total, f.info, f.warning, f.error AS errors
FROM jobs j
LEFT JOIN reviews r ON r.job_id = j.id
LEFT JOIN LATERAL (
    SELECT count(*) AS total,
           count(*) FILTER (WHERE severity = 'info') AS info,
           count(*) FILTER (WHERE severity = 'warning') AS warning,
           count(*) FILTER (WHERE severity = 'error') AS error
    FROM findings WHERE review_id = r.id
) f ON true
"""
_LIST = _SELECT + "WHERE j.id < %s ORDER BY j.id DESC LIMIT %s"
_ONE = _SELECT + "WHERE j.id = %s"
_FINDINGS = ("SELECT file, line, severity, comment FROM findings"
             " WHERE review_id = %s ORDER BY position")
_STATS = """
SELECT
    (SELECT json_object_agg(status, n)
       FROM (SELECT status, count(*) AS n FROM jobs GROUP BY status) s) AS statuses,
    (SELECT json_object_agg(severity, n)
       FROM (SELECT severity, count(*) AS n FROM findings GROUP BY severity) s) AS severities,
    (SELECT avg(duration_ms) FROM jobs WHERE status = 'completed') AS average,
    count(*) AS total,
    count(*) FILTER (WHERE posted) AS posted,
    count(*) FILTER (WHERE sample) AS sample,
    count(*) FILTER (WHERE truncated) AS truncated
FROM reviews
"""


def _connect(params):
    """A read-only connection that sees one snapshot of the database."""
    if params is None:
        raise NoDatabase
    options = (f"-c statement_timeout={STATEMENT_TIMEOUT_MS}"
               f" -c lock_timeout={STATEMENT_TIMEOUT_MS}")
    conn = psycopg.connect(
        **{"options": options, "connect_timeout": CONNECT_TIMEOUT_SECONDS,
           "tcp_user_timeout": STATEMENT_TIMEOUT_MS * 3, **params},
        row_factory=dict_row)
    conn.read_only = True
    conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
    return conn


def _time(value):
    if not isinstance(value, datetime):
        return None
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _job(row):
    """One job, with the short form of its review."""
    job = {name: row[name] for name in (
        "id", "delivery_id", "repo", "pr_number", "head_sha", "action", "status", "attempts")}
    job.update({name: _time(row[name]) for name in ("enqueued_at", "started_at", "finished_at")})
    job.update(duration_ms=row["duration_ms"], error=row["error"], review=None)
    if row["review_id"] is not None:
        job["review"] = {
            "reviewer": row["reviewer"], "model": row["model"], "posted": row["posted"],
            "sample": row["sample"], "truncated": row["truncated"],
            "created_at": _time(row["created_at"]),
            "findings": {"total": row["total"], "info": row["info"],
                         "warning": row["warning"], "error": row["errors"]},
            "failed_files_count": len(row["failed_files"]),
            "dropped_files_count": row["dropped_count"]}
    return job


def list_reviews(params, query):
    values = _parameters(query, ("limit", "before"))
    limit = min(values.get("limit", DEFAULT_LIMIT), MAX_LIMIT)
    with _connect(params) as conn:
        rows = conn.execute(_LIST, [values.get("before", _MAX_ID), limit + 1]).fetchall()
    items = [_job(row) for row in rows[:limit]]
    return {"items": items, "next_before": items[-1]["id"] if len(rows) > limit else None}


def one_review(params, query, job_id):
    _parameters(query, ())
    if not 0 < job_id <= _MAX_ID:
        raise NotFound
    with _connect(params) as conn:
        row = conn.execute(_ONE, [job_id]).fetchone()
        if row is None:
            raise NotFound
        job = _job(row)
        if job["review"] is not None:
            review = job["review"]
            review["finding_counts"] = review.pop("findings")
            review.update(
                summary=row["summary"], failed_files=row["failed_files"],
                dropped_files=row["dropped_files"], more_dropped_files=row["more_dropped"],
                findings=conn.execute(_FINDINGS, [row["review_id"]]).fetchall())
    return job


def stats(params, query):
    _parameters(query, ())
    with _connect(params) as conn:
        row = conn.execute(_STATS).fetchone()
    statuses = {name: (row["statuses"] or {}).get(name, 0) for name in _STATUSES}
    severities = {name: (row["severities"] or {}).get(name, 0) for name in _SEVERITIES}
    return {
        "jobs": {"total": sum(statuses.values()), "by_status": statuses},
        "reviews": {name: row[name] for name in ("total", "posted", "sample", "truncated")},
        "findings": {"total": sum(severities.values()), **severities},
        "average_duration_ms": None if row["average"] is None else int(row["average"]),
    }


def _parameters(query, allowed):
    """The query string as whole numbers from 1, each allowed name at most once."""
    values = {}
    for name, value in parse_qsl(query, keep_blank_values=True):
        if name not in allowed or name in values or not _NUMBER.fullmatch(value):
            raise BadRequest
        values[name] = int(value)
        if not 0 < values[name] <= _MAX_ID:
            raise BadRequest
    return values


# HTTP


class Handler(BaseHTTPRequestHandler):
    # HTTP/1.0: one request per connection, which REQUEST_SECONDS relies on.
    default_request_version = "HTTP/1.0"

    def do_GET(self):
        self._handle()

    def __getattr__(self, name):
        # Every other method, known or not, goes the same way.
        if name.startswith("do_"):
            return self._handle
        raise AttributeError(name)

    def _handle(self):
        path, _, query = self.path.partition("?")
        try:
            status, body, headers = self._answer(path, query)
        except BadRequest:
            status, body, headers = 400, {"error": "bad request"}, {}
        except NotFound:
            status, body, headers = 404, {"error": "not found"}, {}
        except (psycopg.Error, NoDatabase) as exc:
            # A connection problem quotes no stored text; other messages may.
            detail = (error_text(exc) if isinstance(exc, psycopg.OperationalError)
                      else type(exc).__name__)
            log.warning("database unavailable", extra={"error": detail})
            status, body, headers = 503, {"error": "database unavailable"}, {}
        except Exception as exc:
            log.error("request failed", extra={"error": type(exc).__name__})
            status, body, headers = 500, {"error": "internal error"}, {}
        self._reply(status, body, headers)
        self._log(path, status)

    def _answer(self, path, query):
        protected = path == "/api" or path.startswith("/api/")
        if protected and not authorized(self.headers.get("Authorization"), self.server.token):
            return 401, {"error": "unauthorized"}, {"WWW-Authenticate": "Bearer"}
        if self.command != "GET":
            return 405, {"error": "method not allowed"}, {"Allow": "GET"}
        if path == "/healthz":
            return 200, {"status": "ok"}, {}
        if path == "/api/reviews":
            return 200, list_reviews(self.server.params, query), {}
        if path == "/api/stats":
            return 200, stats(self.server.params, query), {}
        match = _REVIEW_PATH.fullmatch(path)
        if match:
            return 200, one_review(self.server.params, query, int(match[1])), {}
        raise NotFound

    def _reply(self, status, body, headers):
        data = json.dumps(body).encode()
        self.send_response(status)
        for name, value in {"Content-Type": "application/json", "Content-Length": len(data),
                            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                            "Connection": "close", **headers}.items():
            self.send_header(name, str(value))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _log(self, path, status):
        # Only paths of the API and known methods: anything else is the client's
        # own text, which could hold the token. The query is never logged.
        known = path in ("/healthz", "/api/reviews", "/api/stats") or _REVIEW_PATH.fullmatch(path)
        if path == "/healthz" and status == 200:
            return  # the health check, every few seconds
        log.info("request", extra={
            "method": self.command if self.command in _METHODS else "other",
            "path": path if known else "other", "status": status})

    def send_error(self, code, message=None, explain=None):
        """For requests the base class refuses: its page would echo them."""
        self.close_connection = True
        self._reply(code, {"error": HTTPStatus(code).phrase.lower()}, {})

    def version_string(self):
        return "reviewloop"

    def log_message(self, format, *args):
        pass  # the base class logs the request line, query and all


class Server(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False

    def __init__(self, address, params, token, *, request_seconds, max_connections):
        self.params, self.token = params, token
        self.request_seconds = request_seconds
        self._slots = threading.BoundedSemaphore(max_connections)
        super().__init__(address, Handler)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        def cut_off():
            try:
                request.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass  # already closed

        timer = threading.Timer(self.request_seconds, cut_off)
        timer.daemon = True
        try:
            request.settimeout(self.request_seconds)
            timer.start()
            super().process_request_thread(request, client_address)
        finally:
            timer.cancel()
            self._slots.release()

    def handle_error(self, request, client_address):
        log.warning("connection failed", extra={"error": type(sys.exc_info()[1]).__name__})


def make_server(params, token, *, host=HOST, port=PORT, request_seconds=REQUEST_SECONDS,
                max_connections=MAX_CONNECTIONS):
    """A server, not yet serving. params: migrate.settings(); token: usable_token()."""
    return Server((host, port), params, token, request_seconds=request_seconds,
                  max_connections=max_connections)


def main():
    setup_logging()
    token = usable_token(os.environ.get("DASHBOARD_TOKEN", ""))
    if not token:
        log.warning("DASHBOARD_TOKEN is empty or still the placeholder of .env.example: "
                    "every /api request is refused")
    server = make_server(migrate.settings(), token)
    # From another thread: shutdown() waits for serve_forever() to return.
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: threading.Thread(target=server.shutdown).start())
    migrate.start_in_background()
    log.info("api started", extra={"port": PORT})
    server.serve_forever()
    server.server_close()
    log.info("api stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
