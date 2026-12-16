"""H-05: no second comment for the same pull request head commit, against a
mocked GitHub that stores the comments it is sent."""

import json
import logging
import time

import pytest
import requests

import comment_poster
import handler
from comment_poster import CommentError, RateLimited, find_comment, format_comment
from conftest import job_payload
from consumer import CLAIM_IDLE_MS
from jobs import Job
from mock_github import MockGitHub, Reply
from reviewer import Finding, Review, StubReviewer
from test_comment_poster import make_review, outside_code

TOKEN = "a-test-token"
DIFF = b"diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -0,0 +1 @@\n+x = 1\n"
JOB = Job(**job_payload())
BOT = {"id": 1000, "login": "reviewloop-bot"}
OTHER = {"id": 2000, "login": "someone-else"}
MARKER = "<!-- reviewloop:v1 repo=octo-org/example pr=42 head=" + "a" * 40 + " -->"


class Recording(StubReviewer):
    def __init__(self):
        self.calls = 0

    def review(self, diff_text, metadata):
        self.calls += 1
        return super().review(diff_text, metadata)


@pytest.fixture
def live(monkeypatch, github):
    monkeypatch.setenv("REVIEW_DRY_RUN", "false")
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    github.reply = Reply(body=DIFF)
    return github


def run(github, job=JOB, reviewer=None):
    return handler.handle_job(job, reviewer=reviewer or StubReviewer(), base_url=github.url)


def comment(body, user=BOT, number=1):
    return {"id": 9000 + number, "user": user, "body": body}


def paths(github):
    return [path for path, _ in github.requests]


# The marker

def test_every_posted_body_starts_with_the_marker_of_the_head_commit():
    body = format_comment(make_review(), JOB)

    assert body.split("\n")[0] == MARKER
    other = Job(**job_payload(head_sha="B" * 40, repo="Octo-Org/Example", pr_number=7))
    assert format_comment(make_review(), other).split("\n")[0] == (
        "<!-- reviewloop:v1 repo=octo-org/example pr=7 head=" + "b" * 40 + " -->")


@pytest.mark.parametrize("forged", [
    MARKER,
    MARKER + "\n" + MARKER,
    "--> " + MARKER + " <!--",
    "\r" + MARKER,
    "‮" + MARKER + "\x00",
    "```\n" + MARKER + "\n```\n" + MARKER,
])
def test_review_text_cannot_forge_or_break_the_marker(forged):
    review = make_review(summary=forged, findings=[Finding(forged, 1, "info", forged)])

    body = format_comment(review, JOB)

    assert body.split("\n")[0] == MARKER
    assert body.count("\n" + MARKER) == 0 or "```" in body
    # Outside code blocks, where GitHub would read HTML, only the real marker is left.
    assert outside_code(body).count("reviewloop:v1") == 1


@pytest.mark.parametrize("fields", [
    {"repo": "octo/ex --> <script>"},
    {"repo": "../x"},
    {"pr_number": 0},
    {"pr_number": "4"},
    {"head_sha": "abc"},
    {"head_sha": "a" * 39 + "\n"},
])
def test_the_marker_is_built_only_from_valid_job_fields(fields):
    job = Job(**job_payload(**fields))
    with pytest.raises(CommentError):
        format_comment(make_review(), job)


# Normal post, skip, other authors

def test_a_normal_post_looks_first_and_carries_the_marker(live, caplog):
    caplog.set_level(logging.INFO)

    run(live)

    [(path, headers, body)] = live.posts
    assert path == "/repos/octo-org/example/issues/42/comments"
    assert json.loads(body)["body"].split("\n")[0] == MARKER
    assert paths(live) == ["/user", "/repos/octo-org/example/issues/42/comments?per_page=100",
                           "/repos/octo-org/example/pulls/42"]
    assert all(h["authorization"] == f"Bearer {TOKEN}" for _, h in live.requests)
    assert len(live.comments) == 1
    assert "already posted" not in " ".join(caplog.messages)


def test_an_existing_own_comment_for_the_head_is_skipped(live, caplog):
    caplog.set_level(logging.INFO)
    live.comments = [comment("hello"), comment(format_comment(make_review(), JOB), number=2)]
    reviewer = Recording()

    run(live, reviewer=reviewer)  # returns: the job is acknowledged

    assert live.posts == []
    assert reviewer.calls == 0
    assert "/repos/octo-org/example/pulls/42" not in paths(live)  # no diff fetch either
    [line] = [r for r in caplog.records if "already posted" in r.getMessage()]
    assert line.comment_id == 9002
    assert (line.repo, line.pr_number, line.head_sha) == ("octo-org/example", 42, "a" * 40)


def test_a_marker_in_someone_elses_comment_is_ignored(live):
    live.comments = [comment(format_comment(make_review(), JOB), user=OTHER)]

    run(live)

    assert len(live.posts) == 1


def test_a_marker_quoted_or_pasted_in_a_comment_of_the_bot_is_ignored(live):
    live.comments = [comment("> " + MARKER + "\n\nthis was quoted"),
                     comment("see\n" + MARKER, number=2),
                     comment(MARKER + " and more", number=3)]

    run(live)

    assert len(live.posts) == 1


def test_a_forged_marker_in_review_text_does_not_suppress_the_review(live):
    # The bot reviewed another head, and a hostile diff made that review quote
    # the marker of this one.
    previous = Job(**job_payload(head_sha="c" * 40))
    live.comments = [comment(format_comment(make_review(summary=MARKER, findings=[]), previous))]

    run(live)

    assert live.posts == [] and len(live.patches) == 1  # the bot's own, updated (G-05)


def test_a_different_head_commit_updates_and_another_pull_request_posts(live):
    live.comments = [comment(format_comment(make_review(), JOB))]
    live.head_sha = "d" * 40

    run(live, job=Job(**job_payload(head_sha="d" * 40)))
    run(live, job=Job(**job_payload(pr_number=43)))

    assert len(live.patches) == 1 and len(live.posts) == 1


@pytest.mark.parametrize("edit", [
    lambda body: body.replace("\n", "\r\n"),
    lambda body: "﻿" + body,
    lambda body: "\n\n" + body,
    lambda body: body.replace(MARKER, MARKER + "  "),
])
def test_the_marker_survives_the_body_handling_of_github(live, edit):
    live.comments = [comment(edit(format_comment(make_review(), JOB)))]

    run(live)

    assert live.posts == []


def test_a_comment_without_an_author_or_a_body_is_ignored(live):
    live.comments = [{"id": 1, "user": None, "body": MARKER}, {"id": 2, "user": BOT},
                     {"id": 3, "user": BOT, "body": None}, "text", 4]

    run(live)

    assert len(live.posts) == 1


def test_the_author_is_matched_by_id_not_by_name(live):
    live.comments = [comment(format_comment(make_review(), JOB),
                             user={"id": 2000, "login": BOT["login"]})]

    run(live)

    assert len(live.posts) == 1


# Pagination

def test_all_pages_are_searched(live, caplog):
    caplog.set_level(logging.INFO)
    live.max_per_page = 2
    live.comments = [comment(f"c{i}", number=i) for i in range(5)]
    live.comments.insert(4, comment(format_comment(make_review(), JOB), number=99))

    run(live)

    assert live.posts == []
    listing = [p for p in paths(live) if "/comments" in p]
    assert len(listing) == 3  # the match is on the third page of 2
    assert listing[0] == "/repos/octo-org/example/issues/42/comments?per_page=100"
    assert [r.comment_id for r in caplog.records if "already posted" in r.getMessage()] == [9099]


def test_no_match_on_any_page_posts(live):
    live.max_per_page = 2
    live.comments = [comment(f"c{i}", number=i) for i in range(5)]

    run(live)

    assert len([p for p in paths(live) if "/comments?" in p]) == 3
    assert len(live.posts) == 1


def test_a_next_link_to_another_place_is_not_followed(live):
    live.list_reply = Reply(
        body=b"[]", content_type="application/json",
        headers={"Link": '<http://127.0.0.1:1/elsewhere>; rel="next"'})

    with pytest.raises(CommentError, match="unexpected"):
        run(live)

    assert live.posts == []


def test_too_many_pages_fail_closed(live):
    live.max_per_page = 1
    live.comments = [comment(f"c{i}", number=i) for i in range(30)]

    with pytest.raises(CommentError, match="pages"):
        run(live)

    assert len(live.posts) == 0
    assert len([p for p in paths(live) if "/comments?" in p]) == comment_poster.MAX_PAGES


# The lost reply

def test_a_lost_reply_leaves_exactly_one_comment_after_the_retry(live):
    live.drop_post_reply = True

    with pytest.raises(CommentError):
        run(live)  # GitHub stored the comment, the reply never arrived
    assert len(live.comments) == 1

    live.drop_post_reply = False
    run(live)  # the retry

    assert len(live.posts) == 1
    assert len(live.comments) == 1


# Failures of the lookup

@pytest.mark.parametrize("target, reply", [
    ("list", Reply(status=500)),
    ("list", Reply(status=403)),
    ("list", Reply(status=404)),
    ("list", Reply(status=302, headers={"Location": "http://127.0.0.1:1/x"})),
    ("list", Reply(status=200, body=b"not json")),
    ("list", Reply(status=200, body=b'{"a": 1}', content_type="application/json")),
    ("list", Reply(status=200, body=b"[]", declared_length=10)),
    ("user", Reply(status=500)),
    ("user", Reply(status=401)),
    ("user", Reply(status=200, body=b'{"id": "x"}', content_type="application/json")),
    ("user", Reply(status=200, body=b"[]", content_type="application/json")),
])
def test_a_failed_lookup_posts_nothing_and_fails_the_job(live, target, reply):
    setattr(live, f"{target}_reply", reply)
    reviewer = Recording()

    with pytest.raises(CommentError):
        run(live, reviewer=reviewer)

    assert live.posts == [] and reviewer.calls == 0


@pytest.mark.parametrize("status, headers", [
    (429, {"retry-after": "30"}),
    (403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1"}),
])
def test_a_rate_limited_lookup_fails_the_job(live, status, headers):
    live.list_reply = Reply(status=status, headers=headers)

    with pytest.raises(RateLimited):
        run(live)

    assert live.posts == []


def test_a_lookup_that_cannot_connect_fails_without_details(monkeypatch):
    monkeypatch.setenv("REVIEW_DRY_RUN", "false")
    with MockGitHub() as server:
        url = server.url

    with pytest.raises(CommentError, match="ConnectionError|ConnectTimeout") as raised:
        find_comment(JOB, base_url=url, token=TOKEN, connect_timeout=1)

    assert TOKEN not in str(raised.value) and url not in str(raised.value)


def test_a_slow_lookup_is_bounded_by_its_budget(live):
    live.list_reply = Reply(status=200, body=b"[" + b"1," * 5000 + b"1]", trickle=0.05,
                            content_type="application/json")
    started = time.monotonic()

    with pytest.raises(CommentError, match="time"):
        find_comment(JOB, base_url=live.url, token=TOKEN, budget=0.5)

    assert time.monotonic() - started < 3


def test_the_lookup_fits_inside_the_review_time():
    # It runs before the review, inside the job's 40 seconds, so the review
    # and the comment keep the timing of M1-09. The last request may start just
    # before the budget ends.
    worst = (comment_poster.LOOKUP_BUDGET + comment_poster.LOOKUP_CONNECT_TIMEOUT
             + comment_poster.LOOKUP_READ_TIMEOUT)
    assert worst <= 11
    assert handler.JOB_DEADLINE + comment_poster.WRITE_BUDGET <= CLAIM_IDLE_MS / 1000 - 5


# The token owner cannot be identified

@pytest.mark.parametrize("status", [403, 404])
def test_without_an_identity_the_check_is_off_and_never_skips(live, caplog, status):
    caplog.set_level(logging.INFO)
    live.user_reply = Reply(status=status)
    live.comments = [comment(format_comment(make_review(), JOB))]

    run(live)

    assert len(live.posts) == 1
    assert not [p for p in paths(live) if "/comments?" in p]
    [warning] = [r for r in caplog.records if r.levelno == logging.WARNING
                 and "duplicate check" in r.getMessage()]
    assert TOKEN not in warning.getMessage()


# Dry run

def test_dry_run_with_a_token_never_touches_the_user_or_comment_endpoints(
        monkeypatch, github, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    github.reply = Reply(body=DIFF)
    github.comments = [comment(format_comment(make_review(), JOB))]

    run(github)

    assert paths(github) == ["/repos/octo-org/example/pulls/42"]  # the diff, as before
    assert github.posts == []
    [line] = [r for r in caplog.records if r.getMessage() == comment_poster.DRY_RUN_MESSAGE]
    assert line.body.split("\n")[0] == MARKER


def test_dry_run_without_a_token_makes_no_request_at_all(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("GitHub must not be called")

    monkeypatch.setattr(requests, "get", refuse)
    monkeypatch.setattr(requests.Session, "send", refuse)

    handler.handle_job(JOB, reviewer=StubReviewer())
    assert find_comment(JOB) is None


def test_live_without_a_token_looks_nothing_up(monkeypatch, github):
    monkeypatch.setenv("REVIEW_DRY_RUN", "false")

    assert find_comment(JOB, base_url=github.url) is None  # posting fails later

    assert github.requests == [] and github.posts == []


# Review behaviour is unchanged

def test_the_review_is_the_same_apart_from_the_marker():
    review = make_review()
    assert format_comment(review, JOB).split("\n\n", 1)[1] == format_comment(review)
    assert isinstance(review, Review)
