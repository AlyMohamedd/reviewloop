"""M2-03: the read-only API, through real HTTP requests.

The tests that need data use the disposable Postgres in TEST_DATABASE_URL (see
test_migrate.py), filled by the worker's own write_record.
"""

import http.client
import json
import logging
import socket
import threading
import time

import pytest
from psycopg.conninfo import conninfo_to_dict

import api
import records
from conftest import wait_until
from reviewer import Finding
from test_migrate import apply, database, query  # noqa: F401  (fixture)
from test_records import SECRETS, record, review, write

TOKEN = "a-test-dashboard-token-0123"
UNUSED_PASSWORD = "unused-db-password-123"
# Nothing listens on port 1.
NO_DATABASE = {"host": "127.0.0.1", "port": "1", "user": "u", "dbname": "d",
               "password": UNUSED_PASSWORD}


class Served:
    """A server on a free loopback port."""

    def __init__(self, params, token=TOKEN, **kwargs):
        self.server = api.make_server(params, token, host="127.0.0.1", port=0, **kwargs)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": 0.02}, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=10)

    def request(self, path, method="GET", token=TOKEN, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        sent = dict(headers or {})
        if token is not None:
            sent["Authorization"] = f"Bearer {token}"
        try:
            conn.request(method, path, headers=sent)
            response = conn.getresponse()
            body = response.read()
            return response.status, dict(response.getheaders()), body
        finally:
            conn.close()

    def get(self, path, **kwargs):
        status, _, body = self.request(path, **kwargs)
        return status, json.loads(body)


@pytest.fixture
def db(database):  # noqa: F811
    apply(database)
    return database


@pytest.fixture
def served(db):
    with Served(conninfo_to_dict(db)) as server:
        yield server


def ids(body):
    return [item["delivery_id"] for item in body["items"]]


def three_jobs(db):
    at = records.now()
    write(db, record("completed", "d-1", repo="octo-org/example", pr_number=42,
                     head_sha="a" * 40, action="opened", enqueued_at=at, started_at=at,
                     finished_at=at, duration_ms=100, posted=True,
                     review=review(sample=True, truncated=True, omitted=("big.bin",),
                                   omitted_files=3, unread=True,
                                   failed=(("c.py", "HTTP 503"),))))
    write(db, record("retrying", "d-2", attempts=2, error="boom"))
    write(db, record("dead", "d-3", attempts=3, error="gave up"))


# The list, one review and the stats


def test_the_list_is_newest_first_and_shows_jobs_without_a_review(served, db):
    three_jobs(db)

    status, body = served.get("/api/reviews")

    assert status == 200 and body["next_before"] is None
    assert ids(body) == ["d-3", "d-2", "d-1"]
    dead, retrying, done = body["items"]
    assert (dead["status"], dead["attempts"], dead["error"], dead["review"]) == (
        "dead", 3, "gave up", None)
    assert (retrying["status"], retrying["review"]) == ("retrying", None)
    assert (done["repo"], done["pr_number"], done["head_sha"], done["action"],
            done["duration_ms"]) == ("octo-org/example", 42, "a" * 40, "opened", 100)
    assert done["finished_at"].endswith("Z") and done["enqueued_at"].endswith("Z")
    summary = done["review"]
    assert summary.pop("created_at").endswith("Z")
    assert summary == {
        "reviewer": "gemini", "model": "gemini-x", "posted": True, "sample": True,
        "truncated": True, "findings": {"total": 2, "info": 1, "warning": 0, "error": 1},
        "failed_files_count": 1, "dropped_files_count": 3}


def test_pages_follow_next_before(served, db):
    for number in range(5):
        write(db, record(delivery_id=f"d-{number}"))

    pages, before = [], ""
    while True:
        status, body = served.get(f"/api/reviews?limit=2{before}")
        assert status == 200
        pages.append(ids(body))
        if body["next_before"] is None:
            break
        before = f"&before={body['next_before']}"

    assert pages == [["d-4", "d-3"], ["d-2", "d-1"], ["d-0"]]


def test_the_limit_has_a_default_and_a_cap(served, db):
    for number in range(api.MAX_LIMIT + 1):
        write(db, record(delivery_id=f"d-{number}"))

    assert len(served.get("/api/reviews")[1]["items"]) == api.DEFAULT_LIMIT
    status, body = served.get("/api/reviews?limit=100000")
    assert status == 200 and len(body["items"]) == api.MAX_LIMIT
    assert body["next_before"] == body["items"][-1]["id"]


@pytest.mark.parametrize("query_string", [
    "limit=0", "limit=-1", "limit=abc", "limit=", "limit=1.5", "limit=1&limit=2",
    "before=0", "before=x", "before=99999999999999999999", "limit=%D9%A1", "other=1",
    "limit=1;drop%20table%20jobs", "before=1%20or%201=1",
])
def test_bad_parameters_are_rejected(served, query_string):
    assert served.get(f"/api/reviews?{query_string}") == (400, {"error": "bad request"})


def test_one_review_with_its_findings(served, db):
    three_jobs(db)
    [*_, done] = served.get("/api/reviews")[1]["items"]

    status, body = served.get(f"/api/reviews/{done['id']}")

    assert status == 200
    assert {key: body[key] for key in done if key != "review"} == {
        key: value for key, value in done.items() if key != "review"}
    detail = body["review"]
    assert detail["summary"] == "a summary"
    assert detail["failed_files"] == ["c.py (HTTP 503)"]
    assert detail["dropped_files"] == ["big.bin"]
    assert (detail["dropped_files_count"], detail["more_dropped_files"]) == (3, True)
    assert detail["findings"] == [
        {"file": "a.py", "line": 3, "severity": "error", "comment": "first"},
        {"file": "b.py", "line": 1, "severity": "info", "comment": "second"}]
    assert detail["finding_counts"] == done["review"]["findings"]


def test_one_job_without_a_review(served, db):
    three_jobs(db)
    dead = served.get("/api/reviews")[1]["items"][0]
    assert served.get(f"/api/reviews/{dead['id']}") == (200, dead)


@pytest.mark.parametrize("path", [
    "/api/reviews/999999", "/api/reviews/0", "/api/reviews/abc", "/api/reviews/-1",
    "/api/reviews/99999999999999999999", "/api/reviews/", "/api/reviews/1/x", "/api",
    "/api/other", "/", "/reviews",
])
def test_unknown_paths_and_ids_are_not_found(served, path):
    assert served.get(path) == (404, {"error": "not found"})


def test_a_review_from_before_the_new_columns_says_unknown(served, db):
    write(db, record(review=review(omitted=("x",))))
    query(db, "UPDATE reviews SET sample = NULL, truncated = NULL, dropped_count = NULL,"
              " more_dropped = NULL RETURNING id")

    [item] = served.get("/api/reviews")[1]["items"]
    found = served.get(f"/api/reviews/{item['id']}")[1]["review"]

    assert (found["sample"], found["truncated"], found["more_dropped_files"]) == (None, None, None)
    assert found["dropped_files_count"] == 1


def test_stats(served, db):
    three_jobs(db)
    write(db, record("completed", "d-4", duration_ms=201,
                     review=review(findings=(Finding("a", 1, "warning", "w"),))))
    write(db, record("skipped", "d-5", duration_ms=7))

    assert served.get("/api/stats") == (200, {
        "jobs": {"total": 5, "by_status": {
            "retrying": 1, "completed": 2, "skipped": 1, "dead": 1}},
        "reviews": {"total": 2, "posted": 1, "sample": 1, "truncated": 1},
        "findings": {"total": 3, "info": 1, "warning": 1, "error": 1},
        "average_duration_ms": 150,
    })


def test_stats_of_an_empty_database(served):
    status, body = served.get("/api/stats")
    assert status == 200 and body["average_duration_ms"] is None
    assert body["jobs"]["total"] == 0 and body["findings"]["total"] == 0


def test_stored_secrets_stay_redacted(served, db):
    write(db, record("dead", error=f"key {SECRETS[0]}"))
    _, _, body = served.request("/api/reviews")
    assert SECRETS[0].encode() not in body and records.REDACTED.encode() in body


# The token

API_PATHS = ["/api/reviews", "/api/reviews/1", "/api/stats", "/api/nothing", "/api",
             "/api/reviews?limit=abc", "//api/reviews",
             f"/api/reviews?token={TOKEN}"]


@pytest.mark.parametrize("path", API_PATHS)
@pytest.mark.parametrize("headers", [
    {}, {"Authorization": "Bearer wrong"}, {"Authorization": "Bearer"},
    {"Authorization": "Bearer "}, {"Authorization": TOKEN},
    {"Authorization": f"Basic {TOKEN}"}, {"Authorization": f"Bearer {TOKEN}x"},
    {"Authorization": f"Bearer {TOKEN[:-1]}"}, {"Authorization": "Bearer \xe9"},
])
def test_without_the_token_nothing_under_api_is_answered(served, path, headers):
    status, reply, body = served.request(path, token=None, headers=headers)
    assert (status, json.loads(body)) == (401, {"error": "unauthorized"})
    assert reply["WWW-Authenticate"] == "Bearer"


def test_the_scheme_is_not_case_sensitive(served):
    status, _, _ = served.request("/api/stats", token=None,
                                  headers={"Authorization": f"bearer {TOKEN}"})
    assert status == 200


@pytest.mark.parametrize("configured", ["", "   ", "change-me-dashboard", "change-me"])
def test_no_token_or_the_placeholder_refuses_everything(db, configured):
    with Served(conninfo_to_dict(db), token=api.usable_token(configured)) as server:
        for sent in (None, "", configured.strip(), "change-me-dashboard"):
            assert server.request("/api/stats", token=sent)[0] == 401
        assert server.request("/healthz", token=None)[0] == 200


def test_the_placeholder_in_env_example_is_not_usable():
    example = (api.Path(api.__file__).parent.parent / ".env.example").read_text("utf-8")
    [value] = [line.partition("=")[2] for line in example.splitlines()
               if line.startswith("DASHBOARD_TOKEN=")]
    assert value and api.usable_token(value) == ""


def test_a_real_token_is_usable():
    assert api.usable_token(TOKEN) == TOKEN


# Methods, headers and errors


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS",
                                    "TRACE", "BREW"])
def test_only_get_is_allowed(served, method):
    for path, token in (("/api/reviews", TOKEN), ("/healthz", None)):
        status, reply, _ = served.request(path, method=method, token=token)
        assert status == 405 and reply["Allow"] == "GET"
    assert served.request("/api/reviews", method=method, token=None)[0] == 401


def test_healthz_needs_no_token_and_no_database():
    with Served(NO_DATABASE) as server:
        assert server.get("/healthz", token=None) == (200, {"status": "ok"})


def test_headers(served):
    _, reply, _ = served.request("/api/stats", headers={"Origin": "http://evil.example"})
    assert reply["Content-Type"] == "application/json"
    assert reply["Cache-Control"] == "no-store"
    assert reply["X-Content-Type-Options"] == "nosniff"
    assert reply["Server"] == "reviewloop"
    assert not [name for name in reply if name.lower().startswith("access-control")]


@pytest.mark.parametrize("params", [NO_DATABASE, None])
def test_a_database_problem_reveals_nothing(params, caplog):
    with Served(params) as server:
        assert server.get("/api/stats") == (503, {"error": "database unavailable"})
    assert UNUSED_PASSWORD not in caplog.text and TOKEN not in caplog.text


def test_missing_tables_are_a_database_problem(database):  # noqa: F811
    with Served(conninfo_to_dict(database)) as server:
        assert server.get("/api/stats") == (503, {"error": "database unavailable"})


def test_an_unexpected_error_reveals_nothing(monkeypatch, caplog):
    def broken(params, query):
        raise ValueError("internal detail")

    monkeypatch.setattr(api, "stats", broken)
    with Served(NO_DATABASE) as server:
        assert server.get("/api/stats") == (500, {"error": "internal error"})
    assert "internal detail" not in caplog.text and "ValueError" in str(
        [getattr(item, "error", "") for item in caplog.records])


def test_a_locked_table_times_out(served, db, monkeypatch):
    monkeypatch.setattr(api, "STATEMENT_TIMEOUT_MS", 300)
    with api.psycopg.connect(db) as blocker:
        blocker.execute("LOCK TABLE jobs IN ACCESS EXCLUSIVE MODE")
        started = time.monotonic()
        assert served.get("/api/reviews")[0] == 503
        assert time.monotonic() - started < 5


def test_requests_are_logged_without_the_token_or_the_query(served, caplog):
    caplog.set_level(logging.INFO)
    served.request(f"/api/stats?token={TOKEN}")
    served.request(f"/{TOKEN}", method="BREW")
    served.request("/api/stats")

    wait_until(lambda: len([r for r in caplog.records if r.getMessage() == "request"]) == 3,
               message="the log lines")
    lines = [vars(r) for r in caplog.records if r.getMessage() == "request"]
    assert TOKEN not in str(lines)
    assert [(line["path"], line["status"]) for line in lines] == [
        ("/api/stats", 400), ("other", 405), ("/api/stats", 200)]


def test_a_broken_request_gets_json_without_an_echo(served):
    with socket.create_connection(("127.0.0.1", served.port), timeout=10) as conn:
        conn.sendall(b"GET /a b c secret-thing HTTP/1.1\r\n\r\n")
        reply = b""
        while chunk := conn.recv(4096):
            reply += chunk
    assert b"bad request" in reply and b"secret-thing" not in reply


# Bounded request handling


def closed_within(conn, seconds):
    conn.settimeout(seconds)
    try:
        return conn.recv(4096) == b""
    except ConnectionError:
        return True
    except TimeoutError:
        return False


def test_a_slow_request_is_cut_off(db):
    with Served(conninfo_to_dict(db), request_seconds=0.5) as server:
        with socket.create_connection(("127.0.0.1", server.port)) as conn:
            conn.sendall(b"GET /api/stats HTTP/1.1\r\n")
            started = time.monotonic()
            # One header at a time, each well within a per-read timeout.
            try:
                for number in range(50):
                    conn.sendall(f"X-{number}: 1\r\n".encode())
                    time.sleep(0.1)
                    if time.monotonic() - started > 1.5:
                        break
            except ConnectionError:
                pass
            assert closed_within(conn, 2)


def test_connections_beyond_the_limit_are_closed(db):
    with Served(conninfo_to_dict(db), max_connections=2) as server:
        idle = [socket.create_connection(("127.0.0.1", server.port)) for _ in range(2)]
        try:
            with socket.create_connection(("127.0.0.1", server.port)) as extra:
                assert closed_within(extra, 5)
        finally:
            for conn in idle:
                conn.close()

        def answered():
            try:
                return server.request("/healthz", token=None)[0] == 200
            except (ConnectionError, http.client.HTTPException):
                return False

        wait_until(answered, message="a free slot")

