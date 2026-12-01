"""The job handler: where the diff comes from, the review, the comment, and
failures reaching the queue."""

import json
import logging
from functools import partial
from types import SimpleNamespace

import pytest
import requests

import comment_poster
import handler
from conftest import (Running, add_job, dead_entries, job_payload, make_consumer, pending,
                      wait_until)
from diff_fetcher import DiffFetchError
from fake_claude import FakeClaude, message, review_json
from jobs import Job
from mock_github import Reply
from reviewer import ClaudeReviewer, StubReviewer
from sample_diff import SAMPLE_DIFF

DIFF = b"diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -0,0 +1 @@\n+private_source\n"
STUBBED = partial(handler.handle_job, reviewer=StubReviewer())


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


# Only "false" leaves dry run, so a typo is a dry run too.
@pytest.mark.parametrize("dry_run", [None, "", "true", "TRUE", " true ", "0", "no", "ture"])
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
    (" False ", ""),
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
        STUBBED(Job(**job_payload()), base_url=github.url)


def test_logs_the_size_of_the_diff_but_not_its_content(monkeypatch, github, caplog):
    caplog.set_level(logging.DEBUG)
    set_environment(monkeypatch, "true", "a-test-token")
    github.reply = Reply(body=DIFF)

    STUBBED(Job(**job_payload()), base_url=github.url)

    [ready] = [r for r in caplog.records if r.getMessage().startswith("diff ready")]
    assert (ready.diff_bytes, ready.files, ready.omitted_files) == (len(DIFF), 1, 0)
    assert (ready.truncated, ready.sample) == (False, False)
    assert all("private_source" not in str(vars(r)) for r in caplog.records)


def test_a_queued_job_completes_with_the_sample_diff(client, caplog, no_network):
    caplog.set_level(logging.INFO)
    _, job = add_job(client)

    with Running(make_consumer(client, STUBBED)):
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

    run = partial(STUBBED, base_url=github.url)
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
            STUBBED(job, base_url=github.url)
        finally:
            github.reply = Reply(body=DIFF)

    with Running(make_consumer(client, run)):
        wait_until(lambda: "job completed" in caplog.messages, message="completion")

    assert len(github.requests) == 2
    assert dead_entries(client) == []


class Recording(StubReviewer):
    def __init__(self):
        self.calls = []

    def review(self, diff_text, metadata):
        self.calls.append((diff_text, metadata))
        return super().review(diff_text, metadata)


def test_the_reviewer_gets_the_diff_the_job_and_the_deadline(monkeypatch, github, caplog):
    caplog.set_level(logging.INFO)
    set_environment(monkeypatch, "true", "a-test-token")
    # The second file does not fit the cap, so the fetcher flags truncation.
    github.reply = Reply(body=DIFF + b"diff --git a/big b/big\n+" + b"x" * 210_000 + b"\n")
    monkeypatch.setattr(handler, "time", SimpleNamespace(monotonic=lambda: 500.0))
    recording = Recording()
    job = Job(**job_payload())

    handler.handle_job(job, reviewer=recording, base_url=github.url)

    [(text, metadata)] = recording.calls
    assert text == DIFF.decode()
    assert (metadata.repo, metadata.pr_number, metadata.head_sha) == (
        job.repo, job.pr_number, job.head_sha)
    assert (metadata.truncated, metadata.sample) == (True, False)
    assert metadata.deadline == 500.0 + handler.JOB_DEADLINE
    [ready] = [r for r in caplog.records if r.getMessage() == "review ready"]
    assert (ready.reviewer, ready.findings, ready.truncated, ready.sample) == (
        "stub", 0, True, False)


def test_a_sample_review_stays_marked_as_a_sample(no_network, caplog):
    caplog.set_level(logging.INFO)

    STUBBED(Job(**job_payload()))

    [ready] = [r for r in caplog.records if r.getMessage() == "review ready"]
    assert ready.sample is True


def test_an_invalid_claude_reply_is_retried_by_the_queue_then_dead_lettered(client, no_network):
    fake = FakeClaude(*[message("private_reply, not JSON") for _ in range(6)])
    run = partial(handler.handle_job, reviewer=ClaudeReviewer("sk-ant-test", client=fake))
    add_job(client)

    with Running(make_consumer(client, run)):
        [dead] = wait_until(lambda: dead_entries(client), message="dead letter")

    assert b"invalid review twice" in dead[b"error"]
    assert b"private_reply" not in dead[b"error"]
    assert len(fake.calls) == 6  # one repair in each of the three attempts
    assert not pending(client)


def test_a_job_succeeds_on_a_later_attempt_when_claude_recovers(client, no_network, caplog):
    caplog.set_level(logging.INFO)
    fake = FakeClaude(message("no"), message("no"), message(review_json()))
    run = partial(handler.handle_job, reviewer=ClaudeReviewer("sk-ant-test", client=fake))
    add_job(client)

    with Running(make_consumer(client, run)):
        wait_until(lambda: "job completed" in caplog.messages, message="completion")

    assert len(fake.calls) == 3
    assert not pending(client) and dead_entries(client) == []


def comments(caplog):
    return [r for r in caplog.records if r.getMessage() == comment_poster.DRY_RUN_MESSAGE]


@pytest.mark.parametrize("dry_run", [None, "true", "no"])
def test_a_dry_run_job_logs_the_comment_and_posts_nothing(
        client, monkeypatch, github, caplog, dry_run):
    caplog.set_level(logging.INFO)
    set_environment(monkeypatch, dry_run, "a-test-token")
    github.reply = Reply(body=DIFF)
    _, job = add_job(client)

    with Running(make_consumer(client, partial(STUBBED, base_url=github.url))):
        wait_until(lambda: "job completed" in caplog.messages, message="completion")

    assert github.posts == []
    [line] = comments(caplog)
    assert "Stub review" in line.body
    assert line.delivery_id == job["delivery_id"]
    # Logged before the job is acknowledged.
    messages = caplog.messages
    assert messages.index(comment_poster.DRY_RUN_MESSAGE) < messages.index("job completed")
    assert not pending(client)


def test_the_default_setup_logs_a_marked_sample_comment(client, caplog, no_network):
    caplog.set_level(logging.INFO)
    add_job(client)

    with Running(make_consumer(client, STUBBED)):
        wait_until(lambda: "job completed" in caplog.messages, message="completion")

    [line] = comments(caplog)
    assert line.sample is True
    assert "built-in sample diff" in line.body


def test_a_live_job_posts_one_comment_then_acknowledges(client, monkeypatch, github, caplog):
    caplog.set_level(logging.INFO)
    set_environment(monkeypatch, "false", "a-test-token")
    github.reply = Reply(body=DIFF)
    add_job(client)
    pending_after_post = []
    original = comment_poster.post_comment

    def observed(*args, **kwargs):
        original(*args, **kwargs)
        pending_after_post.append(len(pending(client)))

    monkeypatch.setattr(comment_poster, "post_comment", observed)

    with Running(make_consumer(client, partial(STUBBED, base_url=github.url))):
        wait_until(lambda: "job completed" in caplog.messages, message="completion")

    [(path, _, body)] = github.posts
    assert path == "/repos/octo-org/example/issues/42/comments"
    assert "Stub review" in json.loads(body)["body"]
    assert pending_after_post == [1]  # not yet acknowledged
    assert not pending(client) and dead_entries(client) == []
    assert comments(caplog) == []


def test_a_failing_post_is_retried_then_dead_lettered(client, monkeypatch, github, caplog):
    caplog.set_level(logging.INFO)
    set_environment(monkeypatch, "false", "a-test-token")
    github.reply = Reply(body=DIFF)
    github.post_reply = Reply(status=502)
    add_job(client)

    with Running(make_consumer(client, partial(STUBBED, base_url=github.url))):
        [dead] = wait_until(lambda: dead_entries(client), message="dead letter")

    assert b"502" in dead[b"error"]
    assert b"a-test-token" not in dead[b"error"]
    assert len(github.posts) == 3
    assert not pending(client)
    assert "job completed" not in caplog.messages


def test_a_job_posts_once_github_recovers(client, monkeypatch, github, caplog):
    caplog.set_level(logging.INFO)
    set_environment(monkeypatch, "false", "a-test-token")
    github.reply = Reply(body=DIFF)
    github.post_reply = Reply(status=503)
    add_job(client)

    def run(job):
        try:
            STUBBED(job, base_url=github.url)
        finally:
            github.post_reply = Reply(status=201)

    with Running(make_consumer(client, run)):
        wait_until(lambda: "job completed" in caplog.messages, message="completion")

    assert len(github.posts) == 2  # the refused one and the accepted one
    assert not pending(client) and dead_entries(client) == []
