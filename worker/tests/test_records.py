"""M2-02: job and review records.

The tests that need a server use the disposable Postgres in TEST_DATABASE_URL
(see test_migrate.py). The unreachable and slow databases are local fakes.
"""

import json
import logging
import socket
import threading
import time
from functools import partial

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict

import handler
import records
from conftest import (Running, add_job, dead_entries, job_payload, make_consumer, pending,
                      wait_for_log, wait_until, wait_until_ready)
from consumer import Stop
from jobs import Job
from logs import JsonFormatter
from mock_github import Reply
from records import JobRecord, Recorder, Result, scrub
from reviewer import Finding, Review, ReviewError, StubReviewer
from test_migrate import apply, database, query  # noqa: F401  (fixture)
from test_processes import WORKER, spawn  # noqa: F401  (fixture)

UNUSED_PASSWORD = "unused-db-password-123"


def review(**overrides):
    values = {"summary": "a summary", "truncated": False,
              "findings": (Finding("a.py", 3, "error", "first"),
                           Finding("b.py", 1, "info", "second")),
              "reviewer": "gemini", "sample": False, "model": "gemini-x"}
    values.update(overrides)
    return Review(**values)


def record(status="completed", delivery_id="d-1", attempts=1, **overrides):
    return JobRecord(delivery_id=delivery_id, status=status, attempts=attempts, **overrides)


def formatted(caplog):
    """The log lines as the worker would write them, with their extra fields."""
    return "\n".join(JsonFormatter().format(item) for item in caplog.records)


# Redaction

# Built from pieces so that no scanner takes them for real.
SECRETS = [
    "gh" + "p_" + "A1b2C3d4E5f6G7h8I9j0",
    "github" + "_pat_" + "A1b2C3d4E5f6G7h8I9j0K1l2",
    "AI" + "za" + "SyA1b2C3d4E5f6G7h8I9j0K1l2",
    "sk-" + "ant-api03-" + "A1b2C3d4E5f6",
]


@pytest.mark.parametrize("secret", SECRETS)
def test_tokens_are_redacted(secret):
    assert secret not in scrub(f"the key is {secret}, remove it")


@pytest.mark.parametrize("text", [
    "Authorization: Bearer abc.def-123456",
    "sends bearer abc.def-123456 along",
    "password=hunter2secret",
    "DB_PASSWORD = 'hunter2secret'",
    'password: "hunter2secret"',
    '{"password": "hunter2secret"}',
    'if password == "hunter2secret":',
    "?user=a&passwd=hunter2secret&x=1",
    "client_secret=hunter2secret",
    "API_KEY=hunter2secret",
])
def test_assignments_and_bearer_tokens_are_redacted(text):
    scrubbed = scrub(text)
    assert "hunter2secret" not in scrubbed and "abc.def-123456" not in scrubbed
    assert records.REDACTED in scrubbed


def test_private_key_blocks_are_redacted_even_when_cut_off():
    begin = "-----BEGIN RSA " + "PRIVATE KEY-----"
    end = "-----END RSA " + "PRIVATE KEY-----"
    assert scrub(f"before {begin}\nMIIEkeybody\n{end} after") == f"before {records.REDACTED} after"
    assert "MIIEkeybody" not in scrub(f"before {begin}\nMIIEkeybody")


def test_ordinary_text_is_kept():
    text = "The password check is inverted: compare the hashes, not `token == None`."
    assert scrub(text) == text


def test_characters_postgres_rejects_are_removed():
    assert scrub("a\x00b\ud800c") == "abc"
    # A NUL cannot hide a token from the patterns.
    assert SECRETS[0] not in scrub(SECRETS[0][:6] + "\x00" + SECRETS[0][6:])


def test_configured_secrets_are_redacted(monkeypatch):
    monkeypatch.setenv("POSTGRES_PASSWORD", "a-configured-value")
    assert "a-configured-value" not in scrub("it was a-configured-value")


# The database


@pytest.fixture
def db(database):  # noqa: F811
    apply(database)
    return database


def write(db, item):
    records.write_record(conninfo_to_dict(db), item)


def jobs(db):
    return query(db, "SELECT delivery_id, status, attempts, error FROM jobs ORDER BY id")


def reviews(db):
    return query(db, "SELECT reviewer, model, summary, failed_files, dropped_files, posted"
                     " FROM reviews ORDER BY id")


def findings(db):
    return query(db, "SELECT position, file, line, severity, comment FROM findings"
                     " ORDER BY review_id, position")


def test_a_completed_job_is_stored_with_its_review(db):
    payload = json.dumps(job_payload(delivery_id="d-1"))
    item = records.job_record(
        payload, "1-0", "completed", 2, started=records.now(), duration_ms=12,
        review=review(omitted=("big.bin",), failed=(("c.py", "HTTP 503"),)), posted=True)

    write(db, item)

    [row] = query(db, "SELECT delivery_id, repo, pr_number, head_sha, action, status, attempts,"
                      " enqueued_at IS NOT NULL, started_at IS NOT NULL,"
                      " finished_at IS NOT NULL, duration_ms, error FROM jobs")
    assert row == ("d-1", "octo-org/example", 42, "a" * 40, "opened", "completed", 2,
                   True, True, True, 12, None)
    assert reviews(db) == [
        ("gemini", "gemini-x", "a summary", ["c.py (HTTP 503)"], ["big.bin"], True)]
    assert findings(db) == [(0, "a.py", 3, "error", "first"), (1, "b.py", 1, "info", "second")]


def test_every_stored_text_is_scrubbed(db):
    token = SECRETS[0]
    dirty = f"x\x00 {token}"
    payload = json.dumps(job_payload(delivery_id="d-1", action=dirty))
    write(db, records.job_record(
        payload, "1-0", "dead", 3, error=dirty, review=review(
            summary=dirty, findings=(Finding(dirty, 10**12, "info", dirty),),
            omitted=(dirty,), failed=((dirty, "HTTP 500"),), model="")))

    stored = repr([query(db, f"SELECT * FROM {table}") for table in ("jobs", "reviews",
                                                                     "findings")])
    assert token not in stored and records.REDACTED in stored
    [(line,)] = query(db, "SELECT line FROM findings")
    assert line == 2**31 - 1
    assert query(db, "SELECT model FROM reviews") == [(None,)]


@pytest.mark.parametrize("payload", [
    None, b"not json", b"[1]", json.dumps({"delivery_id": "d-9", "pr_number": 10**12,
                                           "repo": "../x", "head_sha": "zz",
                                           "enqueued_at": "yesterday", "action": 7}).encode()])
def test_an_unusable_payload_is_still_recorded(db, payload):
    write(db, records.job_record(payload, "5-0", "dead", 3, error="bad"))

    [row] = query(db, "SELECT delivery_id, repo, pr_number, head_sha, action, enqueued_at"
                      " FROM jobs")
    assert row[0] in ("d-9", "unknown:5-0")
    assert row[1:] == (None, None, None, None, None)


def test_a_record_that_arrives_before_the_migrations_applies_them(database):  # noqa: F811
    write(database, record())
    assert jobs(database) == [("d-1", "completed", 1, None)]


def test_what_was_not_reviewed_is_marked(db):
    flags = "SELECT sample, truncated, dropped_count, more_dropped FROM reviews"
    write(db, record("retrying", review=review(
        sample=True, truncated=True, omitted=("a",), omitted_files=4, unread=True)))
    assert query(db, flags) == [(True, True, 4, True)]

    write(db, record(attempts=2, review=review(omitted=("a", "b"))))
    assert query(db, flags) == [(False, False, 2, False)]


def test_a_missing_column_is_migrated_and_the_write_repeated(database):  # noqa: F811
    old = database
    with psycopg.connect(old, autocommit=True) as conn:
        first = (records.migrate.MIGRATIONS / "001_records.sql").read_text("utf-8")
        conn.execute("CREATE TABLE schema_migrations (version text PRIMARY KEY,"
                     " applied_at timestamptz NOT NULL DEFAULT now())")
        conn.execute(first)
        conn.execute("INSERT INTO schema_migrations (version) VALUES ('001_records.sql')")

    write(old, record(review=review(sample=True)))

    assert query(old, "SELECT sample FROM reviews") == [(True,)]


def test_retries_update_one_row(db):
    write(db, record("retrying", attempts=1, error="boom", review=review(summary="partial")))
    write(db, record("retrying", attempts=2, error="boom again"))
    assert jobs(db) == [("d-1", "retrying", 2, "boom again")]
    # An attempt without a review keeps the earlier one.
    assert [row[2] for row in reviews(db)] == ["partial"]

    write(db, record("completed", attempts=3, review=review(
        summary="whole", findings=(Finding("z.py", 9, "info", "only"),))))
    assert jobs(db) == [("d-1", "completed", 3, None)]
    assert [row[2] for row in reviews(db)] == ["whole"]
    assert findings(db) == [(0, "z.py", 9, "info", "only")]


@pytest.mark.parametrize("later", [
    record("skipped", attempts=2),
    record("retrying", attempts=2, error="x", review=review(summary="worse", findings=())),
    record("dead", attempts=3, error="x"),
])
def test_a_redelivery_after_success_does_not_erase_the_review(db, later):
    write(db, record("completed", review=review(), posted=True))
    before = [query(db, "SELECT * FROM jobs"), reviews(db), findings(db)]

    write(db, later)

    assert [query(db, "SELECT * FROM jobs"), reviews(db), findings(db)] == before


def test_a_dry_run_never_replaces_a_posted_review(db):
    write(db, record("completed", review=review(), posted=True))
    write(db, record("completed", attempts=2, review=review(summary="dry", findings=())))

    assert [(row[2], row[5]) for row in reviews(db)] == [("a summary", True)]
    assert len(findings(db)) == 2


# Never in the way of a job


def silent_server():
    """Accepts connections and never says anything."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(20)
    return server


def params_for(port):
    return {"host": "127.0.0.1", "port": str(port), "user": "u", "dbname": "d",
            "password": UNUSED_PASSWORD}


@pytest.mark.parametrize("kind", ["unreachable", "silent"])
def test_jobs_are_acknowledged_without_waiting_for_a_bad_database(client, caplog, kind):
    server = silent_server()
    port = server.getsockname()[1] if kind == "silent" else 1
    recorder = Recorder(params_for(port))
    handled = []
    for _ in range(3):
        add_job(client)
    consumer = make_consumer(client, lambda job: handled.append(job), recorder=recorder)

    started = time.monotonic()
    with Running(consumer):
        wait_until(lambda: len(handled) == 3 and not pending(client), message="three jobs")
    taken = time.monotonic() - started

    assert taken < records.CONNECT_TIMEOUT_SECONDS
    assert len(handled) == 3 and dead_entries(client) == []
    wait_until(lambda: any("record" in r.getMessage() for r in caplog.records),
               message="the warning", timeout=30)
    recorder.close(timeout=20)
    server.close()
    assert UNUSED_PASSWORD not in formatted(caplog)


def test_a_write_that_hangs_is_abandoned_and_the_number_of_them_is_bounded(caplog):
    release, started = threading.Event(), []

    def hang(params, item):
        started.append(item.delivery_id)
        release.wait(30)

    recorder = Recorder({}, write=hang, write_timeout=0.05)
    for number in range(10):
        recorder.record(record(delivery_id=f"d-{number}"))
    assert recorder.close(timeout=10)

    assert started == ["d-0", "d-1", "d-2"]
    assert "not written" in caplog.text
    release.set()


def test_a_full_queue_drops_the_record_without_blocking(caplog):
    release = threading.Event()
    recorder = Recorder({}, write=lambda *_: release.wait(30), queue_size=1)
    begun = time.monotonic()
    for number in range(5):
        recorder.record(record(delivery_id=f"d-{number}"))

    assert time.monotonic() - begun < 1
    assert "dropped" in caplog.text
    release.set()
    recorder.close(timeout=10)


def test_a_failing_write_is_logged_and_the_next_one_still_happens(caplog):
    done = []

    def flaky(params, item):
        if not done:
            done.append("failed")
            raise psycopg.errors.CheckViolation("Failing row contains (review text)")
        done.append(item.delivery_id)

    recorder = Recorder({}, write=flaky)
    recorder.record(record(delivery_id="d-1"))
    recorder.record(record(delivery_id="d-2"))
    assert recorder.close(timeout=10)

    assert done == ["failed", "d-2"]
    assert "CheckViolation" in formatted(caplog) and "review text" not in formatted(caplog)


def test_a_locked_table_times_out(db, monkeypatch):
    monkeypatch.setattr(records, "STATEMENT_TIMEOUT_MS", 300)
    with psycopg.connect(db) as blocker:
        blocker.execute("LOCK TABLE jobs IN ACCESS EXCLUSIVE MODE")
        started = time.monotonic()
        with pytest.raises(psycopg.errors.OperationalError):
            write(db, record())
        assert time.monotonic() - started < 5
    assert jobs(db) == []


def test_a_recorder_that_raises_does_not_disturb_the_job(client):
    class Broken:
        def record(self, item):
            raise RuntimeError("broken")

    handled = []
    add_job(client)
    consumer = make_consumer(client, lambda job: handled.append(job), recorder=Broken())
    consumer.ensure_group()
    consumer.run_once(Stop())

    assert len(handled) == 1 and not pending(client) and dead_entries(client) == []


# What the consumer records


class Kept:
    def __init__(self, client):
        self.client, self.items, self.pending_at_record = client, [], []

    def record(self, item):
        self.items.append(item)
        self.pending_at_record.append(len(pending(self.client)))


def run(client, handle, times=1, **kwargs):
    kept = Kept(client)
    consumer = make_consumer(client, handle, recorder=kept, **kwargs)
    consumer.ensure_group()
    for _ in range(times):
        consumer.run_once(Stop())
        time.sleep(consumer.claim_idle_ms / 1000 + 0.05)
    return kept


def test_a_completed_job_is_recorded_after_the_acknowledgement(client):
    _, job = add_job(client)
    kept = run(client, lambda job: Result(review=review(), posted=True))

    [item] = kept.items
    assert (item.delivery_id, item.status, item.attempts, item.posted, item.error) == (
        job["delivery_id"], "completed", 1, True, None)
    assert item.review == review() and item.duration_ms >= 0
    assert kept.pending_at_record == [0]


def test_a_skipped_job_is_recorded(client):
    add_job(client)
    kept = run(client, lambda job: Result(skipped=True))
    assert [(item.status, item.review) for item in kept.items] == [("skipped", None)]
    assert kept.pending_at_record == [0]


def test_failed_attempts_are_recorded_as_retrying_and_then_dead(client):
    add_job(client)

    def fail(job):
        error = ReviewError("no")
        error.review = review()
        raise error

    kept = run(client, fail, times=3)

    assert [(item.status, item.attempts) for item in kept.items] == [
        ("retrying", 1), ("retrying", 2), ("dead", 3)]
    assert all("no" in item.error and item.review == review() and not item.posted
               for item in kept.items)
    # The last one is written after the entry has left the pending list.
    assert kept.pending_at_record == [1, 1, 0]
    assert len(dead_entries(client)) == 1


def test_a_job_over_the_attempt_limit_is_recorded_as_dead(client):
    add_job(client)
    consumer = make_consumer(client, lambda job: None, recorder=Kept(client), max_attempts=1)
    consumer.ensure_group()
    client.xreadgroup("reviewers", "gone", {"reviews:jobs": ">"}, count=1)
    time.sleep(consumer.claim_idle_ms / 1000 + 0.05)
    consumer.run_once(Stop())

    [item] = consumer.recorder.items
    assert (item.status, item.attempts) == ("dead", 1)
    assert "attempt limit" in item.error


# The handler


def a_job():
    return Job(**job_payload())


def test_the_handler_reports_a_dry_run_review():
    result = handler.handle_job(a_job(), reviewer=StubReviewer())
    assert (result.skipped, result.posted, result.review.reviewer) == (False, False, "stub")


@pytest.fixture
def live(monkeypatch, github):
    monkeypatch.setenv("REVIEW_DRY_RUN", "false")
    monkeypatch.setenv("GITHUB_TOKEN", "a-test-token")
    github.reply = Reply(body=b"diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n"
                              b"@@ -0,0 +1 @@\n+x\n")
    return github


def test_the_handler_reports_a_posted_and_then_a_skipped_job(live):
    handle = partial(handler.handle_job, reviewer=StubReviewer(), base_url=live.url)
    job = a_job()

    first, second = handle(job), handle(job)

    assert (first.posted, first.skipped) == (True, False)
    assert (second.posted, second.skipped, second.review) == (False, True, None)
    assert len(live.posts) == 1


def test_a_failed_post_still_carries_the_review(live, monkeypatch):
    def refuse(*args, **kwargs):
        raise RuntimeError("no post")

    monkeypatch.setattr(handler, "publish_review", refuse)
    with pytest.raises(RuntimeError) as raised:
        handler.handle_job(a_job(), reviewer=StubReviewer(), base_url=live.url)
    assert raised.value.review.reviewer == "stub"


# The real worker


def test_the_worker_records_a_stub_job(client, db, spawn):  # noqa: F811
    parts = conninfo_to_dict(db)
    kwargs = client.connection_pool.connection_kwargs
    process = spawn([WORKER / "main.py"], env={
        "REDIS_URL": f"redis://{kwargs['host']}:{kwargs['port']}/{kwargs.get('db', 0)}",
        "POSTGRES_PASSWORD": parts.get("password", ""),
        "POSTGRES_HOST": parts["host"], "POSTGRES_PORT": str(parts.get("port", 5432)),
        "POSTGRES_USER": parts["user"], "POSTGRES_DB": parts["dbname"]})
    wait_until_ready(process)
    wait_for_log(process, "database migrations applied", timeout=60)
    _, job = add_job(client)

    wait_until(lambda: jobs(db), message="the record", timeout=30)

    assert jobs(db) == [(job["delivery_id"], "completed", 1, None)]
    assert [(row[0], row[5]) for row in reviews(db)] == [("stub", False)]
