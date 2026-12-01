"""The consumer and the real worker process against a password-protected Redis."""

import shutil
import uuid
from urllib.parse import quote

import pytest
import redis

from conftest import (_docker, add_job, pending, wait_for_exit, wait_for_log,
                      wait_for_process, wait_until, wait_until_ready)
from consumer import connect
from logs import error_text, redact
from test_processes import WORKER, log_lines, spawn  # noqa: F401  (fixture)

# Every kind of character that would need escaping inside a URL, a shell or a
# Redis configuration file.
PASSWORD = """p@ss word:/?#[]%$'"\\ end"""
WRONG = "wrong-redis-password"


@pytest.fixture(scope="module")
def protected_url():
    """The URL, without a password, of a Redis that requires PASSWORD.

    Always its own container: TEST_REDIS_URL points at a Redis without one.
    """
    if not shutil.which("docker"):
        pytest.skip("needs the docker CLI")
    name = f"reviewloop-test-redis-auth-{uuid.uuid4().hex[:8]}"
    _docker("run", "-d", "--rm", "--name", name, "-p", "127.0.0.1::6379",
            "redis:7-alpine", "redis-server", "--requirepass", PASSWORD)
    try:
        port = _docker("port", name, "6379/tcp").splitlines()[0].rsplit(":", 1)[1]
        url = f"redis://127.0.0.1:{port}/0"
        probe = redis.Redis.from_url(url, password=PASSWORD)

        def ready():
            try:
                return probe.ping()
            except redis.RedisError:
                return False

        wait_until(ready, timeout=30, interval=0.1, message="protected test Redis")
        probe.close()
        yield url
    finally:
        _docker("rm", "-f", name)


@pytest.mark.parametrize("url, password, expected", [
    ("redis://redis:6379/0", "", None),
    ("redis://redis:6379/0", PASSWORD, PASSWORD),
    ("redis://:pa%40ss@redis:6379/0", "", "pa@ss"),
    ("redis://:from-url@redis:6379/0", "from-variable", "from-url"),
    ("redis://:@redis:6379/0", "from-variable", "from-variable"),
    ("redis://redis:6379/0?password=from-query", "from-variable", "from-query"),
])
def test_password_precedence(url, password, expected):
    client = connect(url, password)
    assert client.connection_pool.connection_kwargs.get("password") == expected


def test_user_from_the_url_with_password_from_the_variable():
    client = connect("redis://reviewer@redis:6379/0", PASSWORD)
    kwargs = client.connection_pool.connection_kwargs
    assert (kwargs["username"], kwargs["password"]) == ("reviewer", PASSWORD)


@pytest.mark.parametrize("in_url", [False, True])
def test_connects_with_the_right_password(protected_url, in_url):
    if in_url:
        url = protected_url.replace("redis://", f"redis://:{quote(PASSWORD, safe='')}@")
        client = connect(url, WRONG)
    else:
        client = connect(protected_url, PASSWORD)
    assert client.ping()
    client.close()


@pytest.mark.parametrize("password", ["", WRONG])
def test_refused_without_the_right_password_and_the_error_hides_it(
        protected_url, monkeypatch, password):
    monkeypatch.setenv("REDIS_PASSWORD", password)
    client = connect(protected_url, password)
    with pytest.raises(redis.AuthenticationError) as raised:
        client.ping()
    assert WRONG not in error_text(raised.value)
    client.close()


def test_redacts_the_configured_redis_password(monkeypatch):
    monkeypatch.setenv("REDIS_PASSWORD", PASSWORD)
    assert redact(f"AUTH {PASSWORD} rejected") == "AUTH [REDACTED] rejected"


def test_main_processes_a_job_with_redis_password(protected_url, spawn):  # noqa: F811
    admin = redis.Redis.from_url(protected_url, password=PASSWORD)
    admin.flushdb()
    _, job = add_job(admin)
    process = spawn([WORKER / "main.py"],
                    env={"REDIS_URL": protected_url, "REDIS_PASSWORD": PASSWORD})

    wait_until_ready(process)
    wait_for_log(process, "job completed", "the job")
    wait_for_process(process, lambda: not pending(admin), "ack")

    assert "p@ss word" not in process.log.read_text("utf-8")
    completed = [line for line in log_lines(process) if line["msg"] == "job completed"]
    assert completed[0]["delivery_id"] == job["delivery_id"]
    admin.close()


def test_main_with_a_wrong_password_does_not_echo_it(protected_url, spawn):  # noqa: F811
    process = spawn([WORKER / "main.py"],
                    env={"REDIS_URL": protected_url, "REDIS_PASSWORD": WRONG})

    wait_until_ready(process)
    wait_for_log(process, '"redis error"', "the authentication error")
    process.kill()
    process.wait(timeout=10)

    output = process.log.read_text("utf-8")
    assert "AuthenticationError" in output
    assert WRONG not in output
