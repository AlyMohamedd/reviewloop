"""G-05: one ReviewLoop comment per pull request, updated in place, against a
mocked GitHub."""

import json
import logging
import time

import pytest

import comment_poster
import handler
from comment_poster import CommentError, RateLimited, format_comment
from conftest import job_payload
from jobs import Job
from mock_github import Reply
from reviewer import Finding, Review, StubReviewer
from test_comment_poster import make_review
from test_duplicate_comments import (BOT, DIFF, JOB, MARKER, OTHER, TOKEN, Recording, comment,
                                     live, paths, run)

HEAD_B = "b" * 40
JOB_B = Job(**job_payload(head_sha=HEAD_B, delivery_id="second-push"))
LIST = "/repos/octo-org/example/issues/42/comments?per_page=100"
PULL = "/repos/octo-org/example/pulls/42"


def marker(head, pr=42):
    return f"<!-- reviewloop:v1 repo=octo-org/example pr={pr} head={head} -->"


def body_for(head, summary="An earlier review."):
    job = Job(**job_payload(head_sha=head))
    return format_comment(make_review(summary=summary), job)


class Gemini(StubReviewer):
    def review(self, diff_text, metadata):
        return Review(summary="The second review.", truncated=False,
                      findings=(Finding("a.py", 1, "info", "New."),),
                      reviewer="gemini", model="gemini-test-model", sample=False)


def push(github, head):
    github.head_sha = head


def test_the_first_review_is_posted(live):
    run(live)

    assert len(live.posts) == 1 and live.patches == []
    assert paths(live) == ["/user", LIST, PULL]  # no extra request without a comment


def test_a_new_push_updates_the_comment_in_place(live, caplog):
    caplog.set_level(logging.INFO)
    run(live)
    [first] = live.comments
    first_id = first["id"]
    push(live, HEAD_B)

    result = run(live, job=JOB_B, reviewer=Gemini())

    assert result.posted and not result.skipped
    assert len(live.posts) == 1
    [(path, headers, raw)] = live.patches
    assert path == f"/repos/octo-org/example/issues/comments/{first_id}"
    assert headers["authorization"] == f"Bearer {TOKEN}"
    [stored] = live.comments
    assert stored["id"] == first_id
    assert stored["body"] == json.loads(raw)["body"]
    # The whole body is replaced: marker head, reviewer and model, and review.
    assert stored["body"].split("\n")[0] == marker(HEAD_B)
    assert "Review by Gemini (gemini-test-model)" in stored["body"]
    assert "The second review." in stored["body"]
    assert "a" * 40 not in stored["body"] and "Stub review" not in stored["body"]
    assert "review comment updated" in caplog.messages


def test_a_duplicate_delivery_after_an_update_does_nothing(live):
    live.comments = [comment(body_for("a" * 40))]
    push(live, HEAD_B)
    run(live, job=JOB_B)
    reviewer = Recording()
    live.requests.clear()

    result = run(live, job=JOB_B, reviewer=reviewer)

    assert result.skipped and reviewer.calls == 0
    assert len(live.patches) == 1 and live.posts == []
    assert paths(live) == ["/user", LIST]


def test_someone_elses_comment_with_the_marker_is_never_edited(live):
    theirs = comment(body_for("a" * 40), user=OTHER, number=50)
    live.comments = [dict(theirs)]
    push(live, HEAD_B)

    run(live, job=JOB_B)

    assert live.patches == [] and len(live.posts) == 1
    assert live.comments[0] == theirs


def test_the_newest_own_comment_is_updated_and_the_older_ones_are_left(live):
    # What the previous behaviour left behind: one comment per push. The order of
    # the list does not matter, the highest ID (the newest comment) is chosen.
    older = comment(body_for("c" * 40), number=1)
    newest = comment(body_for("d" * 40), number=3)
    middle = comment(body_for("e" * 40), number=2)
    theirs = comment(body_for("f" * 40), user=OTHER, number=9)
    live.comments = [older, newest, middle, theirs]
    live.max_per_page = 2
    before = [dict(c) for c in live.comments]

    run(live)

    assert [p for p, _, _ in live.patches] == ["/repos/octo-org/example/issues/comments/9003"]
    assert live.posts == []
    assert [c for c in live.comments if c["id"] != 9003] == [c for c in before if c["id"] != 9003]


def test_an_older_comment_for_this_head_does_not_leave_a_stale_newest_one(live):
    # Back to a head that only an older comment reviewed: the maintained comment
    # is about another head, so it is brought up to date.
    live.comments = [comment(body_for("a" * 40), number=1), comment(body_for(HEAD_B), number=2)]

    run(live)

    assert [p for p, _, _ in live.patches] == ["/repos/octo-org/example/issues/comments/9002"]


@pytest.mark.parametrize("imitation", [
    marker("a" * 40),
    "> " + marker("c" * 40),
    "```\n" + marker("c" * 40) + "\n```",
    "--> " + marker("c" * 40) + " <!--",
])
def test_a_marker_imitated_in_model_output_is_not_picked_up(live, imitation):
    # The comment on pull request 7 quotes this pull request's marker, as could a
    # person, and it is not ours to edit for this one.
    other_pr = Job(**job_payload(pr_number=7))
    quoting = format_comment(make_review(summary=imitation, findings=[]), other_pr)
    live.comments = [comment(quoting)]

    run(live)

    assert live.patches == [] and len(live.posts) == 1


@pytest.mark.parametrize("first_line", [
    marker("a" * 40, pr=43),
    marker(HEAD_B).replace("octo-org/example", "octo-org/other"),
    marker("b" * 39),
    marker(HEAD_B) + " more",
    "## ReviewLoop review",
])
def test_only_a_marker_of_this_pull_request_counts(live, first_line):
    live.comments = [comment(first_line + "\n\n" + marker("c" * 40))]

    run(live)

    assert live.patches == [] and len(live.posts) == 1


# A deleted comment

def test_a_comment_deleted_before_the_job_is_posted_again(live):
    run(live)
    live.comments.clear()
    push(live, HEAD_B)

    run(live, job=JOB_B)

    assert len(live.posts) == 2 and live.patches == []


def test_a_comment_deleted_between_lookup_and_update_is_posted_fresh(live, caplog):
    caplog.set_level(logging.INFO)
    live.comments = [comment(body_for("a" * 40))]
    push(live, HEAD_B)

    class Deleting(StubReviewer):
        def review(self, diff_text, metadata):
            live.comments.clear()
            return super().review(diff_text, metadata)

    result = run(live, job=JOB_B, reviewer=Deleting())

    assert result.posted
    assert len(live.patches) == 1 and len(live.posts) == 1
    [stored] = live.comments
    assert stored["body"].split("\n")[0] == marker(HEAD_B)
    assert "review comment posted" in caplog.messages


@pytest.mark.parametrize("status", [401, 403, 410, 422, 500, 502, 201, 302])
def test_any_other_answer_to_the_update_fails_the_job_and_posts_nothing(live, status):
    live.comments = [comment(body_for("a" * 40))]
    push(live, HEAD_B)
    live.patch_reply = Reply(status=status)

    with pytest.raises(CommentError, match=str(status)):
        run(live, job=JOB_B)

    assert len(live.patches) == 1 and live.posts == []


def test_a_rate_limited_update_fails_the_job(live):
    live.comments = [comment(body_for("a" * 40))]
    push(live, HEAD_B)
    live.patch_reply = Reply(status=429, headers={"Retry-After": "9"})

    with pytest.raises(RateLimited):
        run(live, job=JOB_B)

    assert live.posts == []


# Lost replies

def test_a_lost_reply_to_an_applied_update_is_found_by_the_retry(live):
    live.comments = [comment(body_for("a" * 40))]
    push(live, HEAD_B)
    live.drop_patch_reply = True
    with pytest.raises(CommentError) as raised:
        run(live, job=JOB_B)
    assert raised.value.review is not None  # for the record of the failed attempt

    live.drop_patch_reply = False
    reviewer = Recording()
    result = run(live, job=JOB_B, reviewer=reviewer)

    assert result.skipped and reviewer.calls == 0
    assert len(live.patches) == 1 and live.posts == [] and len(live.comments) == 1


def test_an_update_that_was_not_applied_is_made_again_by_the_retry(live):
    # A failed PATCH is never assumed done: the retry looks at what is there.
    live.comments = [comment(body_for("a" * 40))]
    push(live, HEAD_B)
    live.patch_reply = Reply(status=502)
    with pytest.raises(CommentError):
        run(live, job=JOB_B)

    live.patch_reply = None
    run(live, job=JOB_B)

    assert len(live.patches) == 2 and live.posts == []
    assert live.comments[0]["body"].split("\n")[0] == marker(HEAD_B)


# An older job after a newer push

def test_an_older_job_does_not_overwrite_the_review_of_a_newer_head(live, caplog):
    caplog.set_level(logging.INFO)
    live.comments = [comment(body_for(HEAD_B))]
    push(live, HEAD_B)
    before = live.comments[0]["body"]
    reviewer = Recording()

    result = run(live, reviewer=reviewer)  # the job of head "a", retried late

    assert result.skipped and reviewer.calls == 0
    assert live.patches == [] and live.posts == []
    assert live.comments[0]["body"] == before
    assert paths(live) == ["/user", LIST, PULL]  # no diff fetch
    assert any(m.startswith("stale job") for m in caplog.messages)


def test_a_job_for_a_head_that_is_no_longer_current_leaves_the_comment(live):
    # The newer head has not been reviewed yet: its own job will do that.
    live.comments = [comment(body_for("c" * 40))]
    push(live, "d" * 40)

    assert run(live).skipped
    assert live.patches == [] and live.posts == []


def test_the_current_head_is_compared_without_regard_to_case(live):
    live.comments = [comment(body_for("a" * 40))]
    push(live, HEAD_B.upper())

    run(live, job=JOB_B)

    assert len(live.patches) == 1


@pytest.mark.parametrize("reply", [
    Reply(status=500),
    Reply(status=404),
    Reply(status=200, body=b"not json"),
    Reply(status=200, body=b"[]"),
    Reply(status=200, body=b'{"head": {"sha": "abc"}}'),
    Reply(status=200, body=b'{"head": null}'),
])
def test_an_unknown_current_head_fails_the_job_without_writing(live, reply):
    live.comments = [comment(body_for("c" * 40))]
    live.pull_reply = reply
    reviewer = Recording()

    with pytest.raises(CommentError):
        run(live, reviewer=reviewer)

    assert reviewer.calls == 0 and live.patches == [] and live.posts == []


# Dry run

def test_dry_run_writes_nothing_even_with_an_earlier_comment(monkeypatch, github):
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    github.reply = Reply(body=DIFF)
    github.comments = [comment(body_for("c" * 40))]

    handler.handle_job(JOB, reviewer=StubReviewer(), base_url=github.url)

    assert github.posts == [] and github.patches == []
    assert paths(github) == [PULL]


# Timing: the PATCH and the POST after its 404 share one budget

def write(github, **options):
    return comment_poster.write_comment(
        "octo-org/example", 42, "hi", TOKEN, 123, base_url=github.url, **options)


def test_the_write_budget_is_that_of_one_request():
    assert comment_poster.WRITE_BUDGET == (
        comment_poster.CONNECT_TIMEOUT + comment_poster.READ_TIMEOUT)
    assert 0 < comment_poster.MIN_POST_TIME < comment_poster.WRITE_BUDGET


def test_the_post_after_a_slow_404_gets_only_the_time_left(github, monkeypatch):
    seen = []
    original = comment_poster.post_comment

    def observed(*args, **kwargs):
        seen.append(kwargs["connect_timeout"] + kwargs["read_timeout"])
        return original(*args, **kwargs)

    monkeypatch.setattr(comment_poster, "post_comment", observed)
    github.patch_reply = Reply(status=404, delay=0.5)

    write(github, budget=6, minimum=1)

    [allowed] = seen
    assert 0 < allowed <= 5.5


def test_no_post_is_started_without_enough_time(github):
    github.patch_reply = Reply(status=404, delay=0.5)

    with pytest.raises(CommentError, match="time"):
        write(github, budget=1, minimum=0.8)

    assert len(github.patches) == 1 and github.posts == []


def test_a_slow_post_after_a_404_ends_within_the_budget(github):
    github.post_reply = Reply(status=201, delay=30)
    started = time.monotonic()

    with pytest.raises(CommentError):
        write(github, budget=2, minimum=0.5)

    assert time.monotonic() - started < 3.5
    assert len(github.patches) == 1 and len(github.posts) == 1
