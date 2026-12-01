"""The job handler: where the diff comes from, and failures reaching the queue."""

import logging
from functools import partial

import pytest
import requests

import handler
from conftest import (Running, add_job, dead_entries, job_payload, make_consumer, pending,
                      wait_until)
from diff_fetcher import DiffFetchError
from jobs import Job
from mock_github import Reply
from sample_diff import SAMPLE_DIFF

DIFF = b"diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -0,0 +1 @@\n+private_source\n"


@pytest.fixture
def no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("GitHub must not be called")

    monkeypatch.setattr(requests, "get", refuse)
    monkeypatch.setattr(requests.Session, "send", refuse)


def set_environment(monkeypatch, dry_run, token):
    for name, value in (("REVIEW_DRY_RUN", dry_run), ("GITHUB_TOKEN", token)):
        if value is not None:
            monkeypatch.setenv(name, value)


@pytest.mark.parametrize("dry_run", [None, "", "true", "TRUE", " true "])
@pytest.mark.parametrize("token", [None, "", "  "])
def test_dry_run_without_a_token_uses_the_sample_diff(
        monkeypatch, caplog, no_network, dry_run, token):
    caplog.set_level(logging.INFO)
    set_environment(monkeypatch, dry_run, token)

    diff = handler.get_diff(Job(**job_payload()))

    assert diff.sample
    assert diff.text == SAMPLE_DIFF
    assert (diff.truncated, diff.files, diff.omitted_files) == (False, 1, 0)
    [warning] = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert "sample diff" in warning.getMessage()
    assert "GitHub was not called" in warning.getMessage()


def test_the_sample_diff_is_an_obvious_sample():
    assert SAMPLE_DIFF.startswith("diff --git a/reviewloop_sample/")
    assert len(SAMPLE_DIFF.encode()) < 2000


@pytest.mark.parametrize("dry_run, token", [
    (None, "a-test-token"),
    ("true", "a-test-token"),
    ("false", "a-test-token"),
    ("false", None),
    ("False", ""),
    # Anything that is not clearly dry run counts as live here.
    ("0", None),
    ("no", None),
    ("ture", None),
])
def test_a_token_or_live_mode_fetches_from_github(monkeypatch, github, dry_run, token):
    set_environment(monkeypatch, dry_run, token)
    github.reply = Reply(body=DIFF)

    diff = handler.get_diff(Job(**job_payload()), base_url=github.url)

    assert not diff.sample
    assert diff.text == DIFF.decode()
    [(_, headers)] = github.requests
    assert headers.get("authorization") == (f"Bearer {token}" if token else None)


@pytest.mark.parametrize("dry_run, token", [("true", "a-test-token"), ("false", None)])
def test_a_fetch_failure_never_falls_back_to_the_sample(monkeypatch, github, dry_run, token):
    set_environment(monkeypatch, dry_run, token)
    github.reply = Reply(status=404)

    with pytest.raises(DiffFetchError, match="404"):
        handler.handle_job(Job(**job_payload()), base_url=github.url)


def test_logs_the_size_of_the_diff_but_not_its_content(monkeypatch, github, caplog):
    caplog.set_level(logging.DEBUG)
    set_environment(monkeypatch, "true", "a-test-token")
    github.reply = Reply(body=DIFF)

    handler.handle_job(Job(**job_payload()), base_url=github.url)

    [ready] = [r for r in caplog.records if r.getMessage().startswith("diff ready")]
    assert (ready.diff_bytes, ready.files, ready.omitted_files) == (len(DIFF), 1, 0)
    assert (ready.truncated, ready.sample) == (False, False)
    assert all("private_source" not in str(vars(r)) for r in caplog.records)


def test_a_queued_job_completes_with_the_sample_diff(client, caplog, no_network):
    caplog.set_level(logging.INFO)
    _, job = add_job(client)

    with Running(make_consumer(client, handler.handle_job)):
        wait_until(lambda: "job completed" in caplog.messages, message="completion")

    assert not pending(client) and dead_entries(client) == []
    job_lines = [r for r in caplog.records if hasattr(r, "entry_id")]
    assert any("sample diff" in r.getMessage() for r in job_lines)
    assert all(r.delivery_id == job["delivery_id"] for r in job_lines)


@pytest.mark.parametrize("reply, expected", [
    (Reply(status=404), b"404"),
    (Reply(status=429, headers={"Retry-After": "60"}), b"retry_after=60"),
])
def test_a_failing_fetch_is_retried_then_dead_lettered(
        client, monkeypatch, github, reply, expected):
    set_environment(monkeypatch, "true", "a-test-token")
    github.reply = reply
    add_job(client)

    run = partial(handler.handle_job, base_url=github.url)
    with Running(make_consumer(client, run)):
        [dead] = wait_until(lambda: dead_entries(client), message="dead letter")

    assert expected in dead[b"error"]
    assert b"a-test-token" not in dead[b"error"]
    assert len(github.requests) == 3
    assert not pending(client)


def test_a_job_succeeds_once_github_recovers(client, monkeypatch, github, caplog):
    caplog.set_level(logging.INFO)
    set_environment(monkeypatch, "true", "a-test-token")
    github.reply = Reply(status=503)
    add_job(client)

    def run(job):
        try:
            handler.handle_job(job, base_url=github.url)
        finally:
            github.reply = Reply(body=DIFF)

    with Running(make_consumer(client, run)):
        wait_until(lambda: "job completed" in caplog.messages, message="completion")

    assert len(github.requests) == 2
    assert dead_entries(client) == []
