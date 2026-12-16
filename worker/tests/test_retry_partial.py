"""G-03: a partial review is retried while attempts remain and posted only on the
last one. Gemini and GitHub are local fakes."""

import json
import logging
import time
from functools import partial

import pytest

import comment_poster
import gemini_reviewer
import handler
from conftest import (Running, add_job, dead_entries, job_payload, make_consumer, pending,
                      wait_until)
from consumer import CLAIM_IDLE_MS, MAX_ATTEMPTS, Stop, connect
from fake_claude import review_json
from fake_gemini import MockGemini, Reply, candidate_reply, error_body
from gemini_reviewer import GeminiReviewer
from jobs import Job, parse_job
from mock_github import Reply as GitHubReply
from reviewer import ReviewError
from test_review_quality import KEY, diff_of, file_diff, files_in, reply_for

TOKEN = "a-test-token"


@pytest.fixture
def live(monkeypatch, github):
    monkeypatch.setenv("REVIEW_DRY_RUN", "false")
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    github.reply = GitHubReply(body=diff_of(3).encode())
    return github


def flaky(failures, name="f1.py", reply=None):
    """A route that fails the call for `name` the first `failures` times."""
    seen = []
    bad = reply or Reply(status=503, body=error_body("UNAVAILABLE", 503))

    def route(body):
        if name in files_in(body):
            seen.append(1)
            if len(seen) <= failures:
                return bad
        return reply_for(body)

    return route


def run_with(server, github):
    subject = GeminiReviewer(KEY, base_url=server.url)
    return partial(handler.handle_job, reviewer=subject, base_url=github.url)


def attempt(number):
    return Job(**job_payload(), attempt=number, last_attempt=number >= MAX_ATTEMPTS)


def posted(github):
    return [json.loads(body)["body"] for _, _, body in github.posts]


# The handler


@pytest.mark.parametrize("number", [1, 2])
def test_a_partial_review_with_attempts_left_raises_and_posts_nothing(live, number):
    with MockGemini(route=flaky(99)) as server:
        with pytest.raises(ReviewError, match="partial review") as raised:
            run_with(server, live)(attempt(number))

    assert posted(live) == []
    assert "1 file " in str(raised.value) and "HTTP 503" in str(raised.value)


def test_a_partial_review_on_the_last_attempt_is_posted(live):
    with MockGemini(route=flaky(99)) as server:
        run_with(server, live)(attempt(MAX_ATTEMPTS))

    [body] = posted(live)
    assert "**Incomplete:**" in body and "`f1.py` (Gemini returned HTTP 503)" in body


def test_a_partial_review_is_not_logged_in_dry_run_while_attempts_remain(
        monkeypatch, github, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    github.reply = GitHubReply(body=diff_of(3).encode())

    with MockGemini(route=flaky(99)) as server:
        with pytest.raises(ReviewError):
            run_with(server, github)(attempt(1))

    assert comment_poster.DRY_RUN_MESSAGE not in caplog.messages


def test_an_invalid_reply_for_one_call_counts_as_a_failed_call(live):
    bad = Reply(body=candidate_reply("not a review"))
    with MockGemini(route=flaky(99, reply=bad)) as server:
        with pytest.raises(ReviewError, match="invalid reply"):
            run_with(server, live)(attempt(1))

    assert posted(live) == []


def test_files_left_out_by_the_size_cap_do_not_cause_a_retry(live):
    huge = file_diff("big.lock", 400_000)
    live.reply = GitHubReply(body=(file_diff("a.py") + huge).encode())

    with MockGemini(route=reply_for) as server:
        run_with(server, live)(attempt(1))

    [body] = posted(live)
    assert "`big.lock`" in body


def test_the_payload_cannot_set_the_attempt():
    job = parse_job(json.dumps(job_payload(attempt=99, last_attempt=False)))

    assert (job.attempt, job.last_attempt) == (1, True)


# Through the consumer and Redis


def test_the_attempt_number_reaches_the_handler(client):
    seen = []

    def failing(job):
        seen.append((job.attempt, job.last_attempt))
        raise RuntimeError("boom")

    add_job(client)
    with Running(make_consumer(client, failing)):
        wait_until(lambda: dead_entries(client), message="dead letter")

    assert seen == [(1, False), (2, False), (3, True)]


def test_the_last_attempt_follows_the_consumers_limit(client):
    seen = []
    add_job(client)
    consumer = make_consumer(client, lambda job: seen.append(job.last_attempt), max_attempts=1)
    consumer.ensure_group()

    consumer.run_once(Stop())

    assert seen == [True]


def consume(client, server, github, done):
    add_job(client)
    with Running(make_consumer(client, run_with(server, github))):
        wait_until(done, message="the job to finish")
        time.sleep(0.6)  # no further redelivery


def f1_calls(server):
    return sum("f1.py" in files_in(body) for _, _, body in server.requests)


def test_a_job_that_stays_partial_is_posted_once_on_the_third_attempt(client, live, caplog):
    caplog.set_level(logging.INFO)
    with MockGemini(route=flaky(99)) as server:
        consume(client, server, live, lambda: "job completed" in caplog.messages)

    assert f1_calls(server) == 3
    [body] = posted(live)
    assert "`f1.py`" in body and "**Incomplete:**" in body
    assert not pending(client) and dead_entries(client) == []


def test_a_job_that_recovers_on_the_second_attempt_posts_the_full_review(client, live, caplog):
    caplog.set_level(logging.INFO)
    with MockGemini(route=flaky(1)) as server:
        consume(client, server, live, lambda: "job completed" in caplog.messages)

    assert f1_calls(server) == 2
    [body] = posted(live)
    assert "**Incomplete:**" not in body and "bug in f1.py" in body
    assert not pending(client) and dead_entries(client) == []


def test_a_job_where_every_call_fails_is_still_dead_lettered(client, live):
    with MockGemini() as server:
        server.default = Reply(status=500, body=error_body("INTERNAL", 500))
        consume(client, server, live, lambda: dead_entries(client))

    [dead] = dead_entries(client)
    assert b"all 3 calls failed" in dead[b"error"]
    assert len(server.requests) == 9 and posted(live) == []
    assert not pending(client)


def test_partial_attempts_then_a_total_failure_post_nothing(client, live):
    """What is lost: the earlier partial reviews are not kept."""
    calls = []

    def route(body):
        calls.append(1)
        down = len(calls) > 6 or "f1.py" in files_in(body)
        return Reply(status=503, body=error_body("UNAVAILABLE", 503)) if down \
            else reply_for(body)

    with MockGemini(route=route) as server:
        consume(client, server, live, lambda: dead_entries(client))

    [dead] = dead_entries(client)
    assert b"all 3 calls failed" in dead[b"error"]
    assert len(calls) == 9 and posted(live) == []


# Timing


def test_a_job_that_is_retried_still_ends_before_it_can_be_reclaimed():
    # A partial attempt ends by raising: it does not wait for the next one. So the
    # longest attempt is the one that posts, on the last delivery.
    redis = connect("redis://localhost:6379/0").connection_pool.connection_kwargs
    worst = (handler.JOB_DEADLINE + gemini_reviewer._COLLECT_GRACE
             + comment_poster.CONNECT_TIMEOUT + comment_poster.READ_TIMEOUT
             + redis["socket_connect_timeout"] + redis["socket_timeout"])
    assert worst < CLAIM_IDLE_MS / 1000


def test_a_partial_attempt_does_not_wait_before_failing(live):
    limited = Reply(status=429, headers={"Retry-After": "60"},
                    body=error_body("RESOURCE_EXHAUSTED", 429))
    started = time.monotonic()
    with MockGemini(route=flaky(99, reply=limited)) as server:
        with pytest.raises(ReviewError, match="429"):
            run_with(server, live)(attempt(1))

    assert time.monotonic() - started < 10
