"""Creates and updates the database tables from migrations/*.sql.

Each file is applied once, in the order of the file names, in a transaction of
its own, and recorded in schema_migrations. An advisory lock makes processes
that start together take turns. A file that has been applied must never be
edited: add a new one.
"""

import logging
import os
import threading
import time
from pathlib import Path

import psycopg

from logs import error_text

MIGRATIONS = Path(__file__).resolve().parent / "migrations"
# Any fixed number: it only has to be the same in every process.
LOCK_KEY = 7_316_001
CONNECT_TIMEOUT_SECONDS = 3
# Waiting for the lock or for one statement. Past this the attempt fails.
STATEMENT_TIMEOUT_MS = 30_000
FIRST_RETRY_SECONDS = 1.0
MAX_RETRY_SECONDS = 30.0

log = logging.getLogger("worker")


def settings(env=os.environ):
    """Connection parameters from the environment, or None without a password."""
    password = env.get("POSTGRES_PASSWORD", "")
    if not password:
        return None
    return {
        "host": env.get("POSTGRES_HOST") or "postgres",
        "port": env.get("POSTGRES_PORT") or "5432",
        "user": env.get("POSTGRES_USER") or "reviewloop",
        "dbname": env.get("POSTGRES_DB") or "reviewloop",
        "password": password,
    }


def apply(conn, directory=MIGRATIONS):
    """Apply what is missing on an autocommit connection. Returns the new names."""
    applied = []
    conn.execute("SELECT pg_advisory_lock(%s)", [LOCK_KEY])
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations ("
                     " version text PRIMARY KEY,"
                     " applied_at timestamptz NOT NULL DEFAULT now())")
        done = {name for name, in conn.execute("SELECT version FROM schema_migrations")}
        for path in sorted(Path(directory).glob("*.sql")):
            if path.name in done:
                continue
            with conn.transaction():
                conn.execute(path.read_text("utf-8"))
                conn.execute("INSERT INTO schema_migrations (version) VALUES (%s)",
                             [path.name])
            applied.append(path.name)
    finally:
        # A broken connection has already given up the lock.
        if not conn.broken:
            conn.execute("SELECT pg_advisory_unlock(%s)", [LOCK_KEY])
    return applied


def migrate_once(params):
    options = (f"-c lock_timeout={STATEMENT_TIMEOUT_MS}"
               f" -c statement_timeout={STATEMENT_TIMEOUT_MS}")
    with psycopg.connect(**params, autocommit=True, options=options,
                         connect_timeout=CONNECT_TIMEOUT_SECONDS) as conn:
        return apply(conn)


def _migrate_until_done(params):
    delay = FIRST_RETRY_SECONDS
    while True:
        try:
            applied = migrate_once(params)
        except Exception as exc:
            log.warning("database not ready, migrations not applied",
                        extra={"error": error_text(exc), "retry_in": delay})
            time.sleep(delay)
            delay = min(delay * 2, MAX_RETRY_SECONDS)
            continue
        log.info("database migrations applied", extra={"applied": ", ".join(applied) or "none"})
        return


def start_in_background(env=os.environ):
    """Apply the migrations without holding up the caller, retrying until it
    works. Returns the thread, or None if no database is configured."""
    params = settings(env)
    if params is None:
        log.warning("POSTGRES_PASSWORD is empty: no database is used")
        return None
    thread = threading.Thread(target=_migrate_until_done, args=(params,),
                              name="migrate", daemon=True)
    thread.start()
    return thread
