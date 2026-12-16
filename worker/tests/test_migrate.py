"""Migrations against a real, disposable Postgres taken from TEST_DATABASE_URL.

Each test that needs a server creates a database of its own on it and drops it
afterwards, so the user in the URL must be allowed to create databases.
"""

import os
import subprocess
import sys
import threading
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

import migrate
from conftest import add_job, pending, wait_for_log, wait_for_process, wait_until_ready
from test_processes import WORKER, log_lines, spawn  # noqa: F401  (fixture)

# Not a real password: the tests that use it point at a closed port.
UNUSED_PASSWORD = "unused-db-password-123"


@pytest.fixture
def database():
    """Connection string of a new, empty database."""
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        if os.environ.get("CI"):
            pytest.fail("TEST_DATABASE_URL must be set in CI")
        pytest.skip("TEST_DATABASE_URL is not set: these tests need a disposable Postgres")
    name = f"reviewloop_test_{uuid.uuid4().hex}"
    with psycopg.connect(url, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {name}")
    try:
        yield make_conninfo(url, dbname=name)
    finally:
        with psycopg.connect(url, autocommit=True) as admin:
            admin.execute(f"DROP DATABASE {name} WITH (FORCE)")


def apply(database, directory=migrate.MIGRATIONS):
    with psycopg.connect(database, autocommit=True) as conn:
        return migrate.apply(conn, directory)


def query(database, sql, params=None):
    with psycopg.connect(database, autocommit=True) as conn:
        return conn.execute(sql, params).fetchall()


def columns(database, table):
    return {name for name, in query(
        database, "SELECT column_name FROM information_schema.columns"
                  " WHERE table_schema = 'public' AND table_name = %s", [table])}


def test_creates_the_tables_with_the_planned_fields(database):
    applied = apply(database)

    assert applied == sorted(path.name for path in migrate.MIGRATIONS.glob("*.sql"))
    assert columns(database, "jobs") >= {
        "delivery_id", "repo", "pr_number", "head_sha", "action", "status", "attempts",
        "enqueued_at", "started_at", "finished_at", "duration_ms", "error"}
    assert columns(database, "reviews") >= {
        "job_id", "reviewer", "model", "summary", "failed_files", "dropped_files",
        "posted", "created_at"}
    assert columns(database, "findings") >= {
        "review_id", "position", "file", "line", "severity", "comment"}


def test_a_job_with_its_review_and_findings_can_be_stored(database):
    apply(database)
    with psycopg.connect(database) as conn:
        [job] = conn.execute(
            "INSERT INTO jobs (delivery_id, status, attempts) VALUES ('d-1', 'completed', 1)"
            " RETURNING id").fetchone()
        [review] = conn.execute(
            "INSERT INTO reviews (job_id, reviewer, summary, posted)"
            " VALUES (%s, 'stub', 'ok', false) RETURNING id", [job]).fetchone()
        conn.execute(
            "INSERT INTO findings (review_id, position, file, line, severity, comment)"
            " VALUES (%s, 0, 'a.py', 1, 'info', 'c')", [review])
    with pytest.raises(psycopg.errors.CheckViolation):
        query(database, "UPDATE jobs SET status = 'nonsense' RETURNING id")


def test_applying_again_does_nothing(database):
    apply(database)
    before = query(database, "SELECT version, applied_at FROM schema_migrations")
    assert apply(database) == []
    assert query(database, "SELECT version, applied_at FROM schema_migrations") == before


def test_applies_in_order_and_only_what_is_new(database, tmp_path):
    (tmp_path / "002_second.sql").write_text("INSERT INTO seen (name) VALUES ('second');")
    (tmp_path / "001_first.sql").write_text(
        "CREATE TABLE seen (n serial, name text); INSERT INTO seen (name) VALUES ('first');")
    assert apply(database, tmp_path) == ["001_first.sql", "002_second.sql"]

    (tmp_path / "003_third.sql").write_text("INSERT INTO seen (name) VALUES ('third');")
    assert apply(database, tmp_path) == ["003_third.sql"]

    assert query(database, "SELECT name FROM seen ORDER BY n") == [
        ("first",), ("second",), ("third",)]


def test_a_failing_migration_leaves_nothing_behind(database, tmp_path):
    (tmp_path / "001_good.sql").write_text("CREATE TABLE good (n int);")
    bad = tmp_path / "002_bad.sql"
    bad.write_text("CREATE TABLE half (n int); SELECT * FROM no_such_table;")
    with pytest.raises(psycopg.errors.UndefinedTable):
        apply(database, tmp_path)
    assert query(database, "SELECT to_regclass('half')") == [(None,)]
    assert query(database, "SELECT version FROM schema_migrations") == [("001_good.sql",)]

    bad.write_text("CREATE TABLE half (n int);")
    assert apply(database, tmp_path) == ["002_bad.sql"]


def test_two_processes_at_once_apply_each_migration_once(database, tmp_path):
    (tmp_path / "001_table.sql").write_text(
        "CREATE TABLE seen (n int); SELECT pg_sleep(1); INSERT INTO seen VALUES (1);")
    code = ("import sys, psycopg, migrate\n"
            "conn = psycopg.connect(sys.argv[1], autocommit=True)\n"
            "print('ready', flush=True)\n"
            "sys.stdin.readline()\n"
            "print(len(migrate.apply(conn, sys.argv[2])))\n")
    processes = [subprocess.Popen(
        [sys.executable, "-c", code, database, str(tmp_path)], cwd=WORKER, text=True,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        for _ in range(2)]
    try:
        for process in processes:
            assert process.stdout.readline().strip() == "ready"
        # Both are connected: let them go together.
        for process in processes:
            process.stdin.write("go\n")
            process.stdin.flush()
        results = [process.communicate(timeout=60) for process in processes]
    finally:
        for process in processes:
            process.kill()

    assert [process.returncode for process in processes] == [0, 0], results
    assert sorted(out.strip() for out, _ in results) == ["0", "1"]
    assert query(database, "SELECT n FROM seen") == [(1,)]


def test_settings_have_compose_defaults():
    assert migrate.settings({"POSTGRES_PASSWORD": "pw", "POSTGRES_HOST": ""}) == {
        "host": "postgres", "port": "5432", "user": "reviewloop", "dbname": "reviewloop",
        "password": "pw"}
    assert migrate.settings({
        "POSTGRES_PASSWORD": "p w'", "POSTGRES_HOST": "h", "POSTGRES_PORT": "6000",
        "POSTGRES_USER": "u", "POSTGRES_DB": "d"}) == {
        "host": "h", "port": "6000", "user": "u", "dbname": "d", "password": "p w'"}


@pytest.mark.parametrize("env", [{}, {"POSTGRES_PASSWORD": ""}])
def test_without_a_password_nothing_is_started(env):
    assert migrate.start_in_background(env) is None


def test_retries_until_the_database_answers(monkeypatch):
    calls = []

    def flaky(params, directory=None):
        calls.append(params)
        if len(calls) < 3:
            raise psycopg.OperationalError("connection refused")
        return []

    monkeypatch.setattr(migrate, "migrate_once", flaky)
    monkeypatch.setattr(migrate, "FIRST_RETRY_SECONDS", 0.01)
    thread = migrate.start_in_background({"POSTGRES_PASSWORD": "pw"})
    thread.join(timeout=10)

    assert not thread.is_alive()
    assert len(calls) == 3
    assert thread.daemon


def test_a_stuck_database_does_not_block_the_caller(monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(migrate, "migrate_once", lambda params: release.wait(30) and [])
    thread = migrate.start_in_background({"POSTGRES_PASSWORD": "pw"})
    assert thread.is_alive()
    release.set()
    thread.join(timeout=10)


def test_the_worker_processes_jobs_while_the_database_is_down(client, spawn):  # noqa: F811
    _, job = add_job(client)
    process = spawn([WORKER / "main.py"], env={
        "REDIS_URL": os.environ.get("TEST_REDIS_URL") or _url_of(client),
        "POSTGRES_PASSWORD": UNUSED_PASSWORD,
        "POSTGRES_HOST": "127.0.0.1", "POSTGRES_PORT": "1"})

    wait_until_ready(process)
    wait_for_log(process, "job completed", "the job", timeout=60)
    wait_for_log(process, "database not ready", "the warning", timeout=60)
    wait_for_process(process, lambda: not pending(client), "ack")

    assert UNUSED_PASSWORD not in process.log.read_text("utf-8")
    [warning, *_] = [line for line in log_lines(process) if line["msg"].startswith("database not")]
    assert warning["level"] == "WARNING"


def test_the_worker_applies_the_migrations_at_startup(client, database, spawn):  # noqa: F811
    parts = conninfo_to_dict(database)
    process = spawn([WORKER / "main.py"], env={
        "REDIS_URL": _url_of(client),
        "POSTGRES_PASSWORD": parts.get("password", ""),
        "POSTGRES_HOST": parts["host"], "POSTGRES_PORT": str(parts.get("port", 5432)),
        "POSTGRES_USER": parts["user"], "POSTGRES_DB": parts["dbname"]})

    wait_until_ready(process)
    wait_for_log(process, "database migrations applied", "the migrations", timeout=60)

    assert columns(database, "jobs")


def _url_of(client):
    kwargs = client.connection_pool.connection_kwargs
    return f"redis://{kwargs['host']}:{kwargs['port']}/{kwargs.get('db', 0)}"


def test_the_migrations_are_in_the_worker_image():
    assert "COPY migrations ./migrations" in (Path(WORKER) / "Dockerfile").read_text("utf-8")
