"""Payload parsing, log formatting, redaction and signals. No Redis needed."""

import json
import logging
import signal

import pytest

from conftest import job_payload
from consumer import Stop
from jobs import InvalidPayload, delivery_id_of, parse_job
from logs import JsonFormatter, error_text, redact
from main import install_signal_handlers


def encode(job):
    return json.dumps(job).encode()


def test_parses_the_job_contract():
    payload = job_payload(extra="ignored")
    job = parse_job(encode(payload))
    assert job.delivery_id == payload["delivery_id"]
    assert (job.repo, job.pr_number) == ("octo-org/example", 42)


@pytest.mark.parametrize("field", [
    "delivery_id", "repo", "pr_number", "head_sha", "action", "enqueued_at"])
def test_every_contract_field_is_required(field):
    payload = job_payload()
    del payload[field]
    with pytest.raises(InvalidPayload, match=field):
        parse_job(encode(payload))


@pytest.mark.parametrize("field, value", [
    ("delivery_id", ""),
    ("delivery_id", 7),
    ("repo", "no-slash"),
    ("repo", "a/b/c"),
    ("repo", "../etc"),
    ("repo", "owner/.."),
    ("repo", "owner/name?x=1"),
    ("repo", "owner/name\n"),
    ("pr_number", 0),
    ("pr_number", True),
    ("pr_number", 1.5),
    ("head_sha", "a" * 39),
    ("head_sha", "g" * 40),
    ("action", None),
    ("enqueued_at", ""),
])
def test_rejects_invalid_values(field, value):
    with pytest.raises(InvalidPayload, match=field):
        parse_job(encode(job_payload(**{field: value})))


@pytest.mark.parametrize("raw", [None, b"", b"nope", b"\xff", b"null", b'"text"', b"[" * 100_000])
def test_rejects_non_objects(raw):
    with pytest.raises(InvalidPayload):
        parse_job(raw)


@pytest.mark.parametrize("raw, expected", [
    (b'{"delivery_id": "abc"}', "abc"),
    (b'{"delivery_id": 5}', "unknown"),
    (b"not json", "unknown"),
    (None, "unknown"),
    (json.dumps({"delivery_id": "x" * 500}).encode(), "x" * 200),
])
def test_delivery_id_is_recovered_for_logging(raw, expected):
    assert delivery_id_of(raw) == expected


@pytest.mark.parametrize("text, secret", [
    ("token ghp_" + "a1" * 18, "a1a1"),
    ("github_pat_" + "B2" * 20, "B2B2"),
    ("key sk-ant-api03-abcDEF_123-xyz", "abcDEF"),
    ("Authorization: Bearer abc.def.ghi", "abc.def"),
    ("'Authorization': 'token abcdef123456'", "abcdef123456"),
    ("x-api-key: abcdef123456", "abcdef123456"),
    ("connect redis://user:s3cretpw@host:6379/0 failed", "s3cretpw"),
    ("connect redis://:p@ss@host:6379 failed", "p@ss"),
])
def test_redacts_secret_shapes(text, secret):
    assert secret not in redact(text)


@pytest.mark.parametrize("name", ["GITHUB_TOKEN", "ANTHROPIC_API_KEY", "WEBHOOK_SECRET",
                                  "REDIS_PASSWORD"])
def test_redacts_configured_secrets(monkeypatch, name):
    monkeypatch.setenv(name, "an-unusual-value")
    assert redact("got an-unusual-value back") == "got [REDACTED] back"


def test_redacts_the_redis_password_alone(monkeypatch):
    monkeypatch.setenv("REDIS_URL", "redis://:pa%40ssw0rd@redis:6379/0")
    assert "pa@ssw0rd" not in redact("AUTH pa@ssw0rd rejected")
    assert "pa%40ssw0rd" not in redact("AUTH pa%40ssw0rd rejected")


def test_ordinary_text_is_unchanged(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "")
    text = "404 for https://api.github.com/repos/o/n/pulls/1 (sha " + "a" * 40 + ")"
    assert redact(text) == text


def test_error_text_names_the_type_and_is_bounded():
    assert error_text(ValueError("bad")) == "ValueError: bad"
    assert error_text(TimeoutError()) == "TimeoutError"
    assert len(error_text(RuntimeError("x" * 10_000))) <= 1000


def test_error_text_redacts_before_truncating():
    secret = "ghp_" + "z" * 36
    assert "zzz" not in error_text(RuntimeError("x" * 975 + secret))


def test_error_text_survives_an_unprintable_exception():
    class Broken(Exception):
        def __str__(self):
            raise ValueError("no")

    assert error_text(Broken()) == "Broken"


def test_log_lines_are_single_line_redacted_json():
    try:
        raise RuntimeError("Bearer abc123secret")
    except RuntimeError:
        import sys

        record = logging.LogRecord(
            "x", logging.ERROR, __file__, 1, "failed:\n%s", ("sk-ant-zzzz1111",), sys.exc_info())
    record.delivery_id = "d-1"
    record.error = "token ghp_" + "q" * 36

    line = JsonFormatter().format(record)

    assert "\n" not in line
    for secret in ("abc123secret", "zzzz1111", "qqqq"):
        assert secret not in line
    parsed = json.loads(line)
    assert parsed["level"] == "ERROR"
    assert parsed["delivery_id"] == "d-1"
    assert parsed["msg"].startswith("failed:")
    assert parsed["time"].endswith("Z")


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_signals_request_a_stop(signum):
    previous = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    stop = Stop()
    try:
        install_signal_handlers(stop)
        assert not stop.requested
        signal.raise_signal(signum)
        assert stop.requested
    finally:
        for s, handler in previous.items():
            signal.signal(s, handler)
