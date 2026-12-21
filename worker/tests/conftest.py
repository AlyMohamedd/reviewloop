"""Shared fixtures: a real Redis, taken from TEST_REDIS_URL or started with docker.

TEST_REDIS_URL must point at a disposable Redis: the tests delete the
reviews:jobs and reviews:dead keys.
"""

import json
import os
import subprocess
import threading
import time
import uuid

import pytest
import redis

import github_auth
from consumer import DEAD_STREAM, GROUP, JOB_STREAM, Consumer, Stop, connect
from mock_github import MockGitHub

# Short enough to keep tests quick, long enough that a running attempt is not
# mistaken for a stale one by the test that runs it.
CLAIM_IDLE_MS = 200


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    """Keep the developer's credentials and settings out of the tests and the
    processes they start, so that no test can reach a real API with them."""
    for name in ("GITHUB_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
                 "ANTHROPIC_BASE_URL", "ANTHROPIC_LOG", "ANTHROPIC_CUSTOM_HEADERS",
                 "REVIEW_DRY_RUN", "REVIEW_PROVIDER", "GEMINI_API_KEY", "GEMINI_MODEL",
                 "NETRC",
                 "REDIS_URL", "REDIS_PASSWORD",
                 "POSTGRES_PASSWORD", "POSTGRES_HOST", "POSTGRES_PORT", "POSTGRES_USER",
                 "POSTGRES_DB", "DASHBOARD_TOKEN", "GITHUB_APP_ID", "GITHUB_APP_CLIENT_ID",
                 "GITHUB_APP_CLIENT_SECRET", "GITHUB_APP_PRIVATE_KEY_PATH",
                 "DASHBOARD_ALLOWED_LOGINS", "SESSION_SECRET"):
        monkeypatch.delenv(name, raising=False)
    # No app unless a test sets one up.
    github_auth.set_app(None)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    # Worker processes started by tests take a free loopback port for /metrics,
    # so two of them never fight over the default one.
    monkeypatch.setenv("METRICS_ADDR", "127.0.0.1:0")


@pytest.fixture
def github():
    with MockGitHub() as server:
        yield server


def wait_until(condition, timeout=15.0, interval=0.02, message="condition"):
    deadline = time.monotonic() + timeout
    while True:
        result = condition()
        if result:
            return result
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {message}")
        time.sleep(interval)


# Starting a real worker process imports the Anthropic SDK, which took 12 to
# 13 seconds on a slow Windows machine (see docs/PROGRESS.md, H-03). A started
# process is therefore waited for up to this long. Only a process that never
# becomes ready costs the full time: the wait ends as soon as it is ready, and
# at once if the process exits.
STARTUP_TIMEOUT = 120.0


def process_output(process):
    return process.log.read_text("utf-8", errors="replace")


def _fail(process, message):
    state = "still running" if process.poll() is None else f"exited with {process.returncode}"
    raise AssertionError(
        f"{message} ({state}); its output:\n{process_output(process) or '(none)'}")


def wait_for_process(process, condition, message, timeout=15.0, interval=0.02):
    """Wait until condition() is true. Fail at once, showing the process's
    output, if the process exits first (a process that was supposed to exit is
    awaited with wait_for_exit); fail the same way on timeout."""
    deadline = time.monotonic() + timeout
    while True:
        result = condition()
        if result:
            return result
        if process.poll() is not None:
            # It may have written the awaited thing just before exiting.
            result = condition()
            if result:
                return result
            _fail(process, f"process exited while waiting for {message}")
        if time.monotonic() > deadline:
            _fail(process, f"timed out after {timeout:g}s waiting for {message}")
        time.sleep(interval)


def wait_for_log(process, text, message=None, timeout=15.0):
    return wait_for_process(process, lambda: text in process_output(process),
                            message or f"{text!r} in the log", timeout)


def wait_until_ready(process):
    """Wait until the worker has finished starting, that is, has logged
    "worker started" (after its imports and its Redis connection check)."""
    return wait_for_log(process, "worker started", "the worker to start",
                        timeout=STARTUP_TIMEOUT)


def wait_for_exit(process, timeout=STARTUP_TIMEOUT):
    try:
        return process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        _fail(process, f"process did not exit within {timeout:g}s")


def _docker(*args):
    done = subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=180, check=False
    )
    if done.returncode != 0:
        raise RuntimeError(f"docker {args[0]} failed: {done.stderr.strip()}")
    return done.stdout.strip()


@pytest.fixture(scope="session")
def redis_url():
    url = os.environ.get("TEST_REDIS_URL")
    if url:
        yield url
        return

    name = f"reviewloop-test-redis-{uuid.uuid4().hex[:8]}"
    _docker("run", "-d", "--rm", "--name", name, "-p", "127.0.0.1::6379", "redis:8-alpine")
    try:
        port = _docker("port", name, "6379/tcp").splitlines()[0].rsplit(":", 1)[1]
        url = f"redis://127.0.0.1:{port}/0"
        client = redis.Redis.from_url(url)

        def ready():
            try:
                return client.ping()
            except redis.RedisError:
                return False

        wait_until(ready, timeout=30, interval=0.1, message="test Redis")
        client.close()
        yield url
    finally:
        _docker("rm", "-f", name)


@pytest.fixture
def client(redis_url):
    conn = connect(redis_url)
    conn.delete(JOB_STREAM, DEAD_STREAM)
    yield conn
    conn.delete(JOB_STREAM, DEAD_STREAM)
    conn.close()


def job_payload(**overrides):
    job = {
        "delivery_id": str(uuid.uuid4()),
        "repo": "octo-org/example",
        "pr_number": 42,
        "head_sha": "a" * 40,
        "action": "opened",
        "enqueued_at": "2026-12-01T15:04:05Z",
    }
    job.update(overrides)
    return job


def add_job(client, **overrides):
    job = job_payload(**overrides)
    entry_id = client.xadd(JOB_STREAM, {"payload": json.dumps(job)})
    return entry_id, job


def pending(client):
    """Pending entries of the group, as redis-py returns them."""
    return client.xpending_range(JOB_STREAM, GROUP, min="-", max="+", count=100)


def dead_entries(client):
    return [fields for _, fields in client.xrange(DEAD_STREAM)]


def make_consumer(client, handler, name="test-worker", **kwargs):
    kwargs.setdefault("claim_idle_ms", CLAIM_IDLE_MS)
    kwargs.setdefault("block_ms", 50)
    return Consumer(client, handler, name, **kwargs)


class Running:
    """A consumer loop on a background thread."""

    def __init__(self, consumer):
        self.stop = Stop()
        self.thread = threading.Thread(target=consumer.run, args=(self.stop,), daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.stop.request()
        self.thread.join(timeout=15)
        assert not self.thread.is_alive(), "consumer did not stop"
