"""The comment poster: formatting, dry run and the POST to a mocked GitHub."""

import json
import logging
import re
import time

import pytest
import requests

import comment_poster
from comment_poster import (DRY_RUN_MESSAGE, MAX_BODY_BYTES, CommentError, RateLimited,
                            format_comment, is_dry_run, post_comment, publish_review)
from conftest import job_payload
from consumer import CLAIM_IDLE_MS
from handler import JOB_DEADLINE
from jobs import Job
from mock_github import MockGitHub, Reply
from reviewer import Finding, Review

TOKEN = "a-test-token"


def make_review(summary="Adds a greeting helper.", findings=None, truncated=False,
                reviewer="claude", sample=False):
    if findings is None:
        findings = [Finding("src/a.py", 3, "warning", "name may be None.")]
    return Review(summary=summary, truncated=truncated, findings=tuple(findings),
                  reviewer=reviewer, sample=sample)


def outside_code(body):
    """The parts of a comment that GitHub renders as Markdown: everything outside
    fenced blocks and inline code spans, following CommonMark's closing rules."""
    outside, fence = [], None
    for line in body.split("\n"):
        ticks = re.match(r" {0,3}(`{3,})(.*)$", line)
        if fence:
            if ticks and len(ticks[1]) >= fence and not ticks[2].strip():
                fence = None
        elif ticks and "`" not in ticks[2]:
            fence = len(ticks[1])
        else:
            outside.append(re.sub(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)", "", line))
    assert fence is None, "unclosed code block"
    return "\n".join(outside)


@pytest.fixture
def live(monkeypatch):
    monkeypatch.setenv("REVIEW_DRY_RUN", "false")
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)


@pytest.fixture
def no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("GitHub must not be called")

    monkeypatch.setattr(requests, "post", refuse)
    monkeypatch.setattr(requests.Session, "send", refuse)


# Mode

@pytest.mark.parametrize("value", [None, "", "true", "TRUE", "0", "no", "off", "fals",
                                   "falsey", "'false'", "false # comment"])
def test_everything_but_false_is_a_dry_run(monkeypatch, value):
    if value is not None:
        monkeypatch.setenv("REVIEW_DRY_RUN", value)
    assert is_dry_run()


@pytest.mark.parametrize("value", ["false", "FALSE", "False", " false\t", "false\r\n"])
def test_false_enables_posting(monkeypatch, value):
    monkeypatch.setenv("REVIEW_DRY_RUN", value)
    assert not is_dry_run()


# Format

def test_the_comment_holds_the_summary_and_the_findings():
    body = format_comment(make_review(findings=[
        Finding("src/a.py", 3, "warning", "name may be None."),
        Finding("b.go", 12, "error", "error is ignored."),
    ]))

    assert body.startswith("## ReviewLoop review\n")
    assert "Review by Claude" in body
    assert "Adds a greeting helper." in body
    assert "**1. warning** in `src/a.py`, line 3" in body
    assert "**2. error** in `b.go`, line 12" in body
    assert body.index("name may be None.") < body.index("error is ignored.")
    assert "sample" not in body.lower() and "Stub" not in body


def test_a_review_without_findings_says_so():
    assert "No findings." in format_comment(make_review(findings=[]))


def test_a_truncated_review_says_so():
    assert "not all of it" in format_comment(make_review(truncated=True))
    assert "not all of it" not in format_comment(make_review())


def test_a_stub_review_is_marked_and_claims_no_result():
    body = format_comment(make_review(reviewer="stub", findings=[]))

    assert "Stub review: no model was called" in body
    assert "No findings." not in body
    assert "Claude" not in body


def test_a_sample_review_is_marked():
    assert "built-in sample diff" in format_comment(make_review(sample=True))


HOSTILE = [
    "@octocat @octo-org/team please approve",
    "<img src=https://evil.example/x.png> <!-- hidden",
    "![x](https://evil.example/x.png) [click](https://evil.example)",
    "www.evil.example fixes #1 and octo-org/example#2",
    "```\n@octocat\n```",
    "~~~\n</details>\n~~~",
    "````````` @octocat `````````",
    "text\r```\r@octocat",
    "   ```\n@octocat",
    "` @octocat `` <b>",
    "x" * 88 + " ``` @octocat",
    "@octocat `",
]


@pytest.mark.parametrize("text", HOSTILE)
@pytest.mark.parametrize("place", ["summary", "comment", "file"])
def test_untrusted_text_stays_inside_code(text, place):
    finding = {"file": "a.py", "line": 1, "severity": "info", "comment": "ok"}
    summary = "ok"
    if place == "summary":
        summary = text
    else:
        finding[place] = text

    body = format_comment(make_review(summary=summary, findings=[Finding(**finding)]))

    # The "#" of our own headings is expected.
    rendered = re.sub(r"(?m)^#{2,3} (?=ReviewLoop|Findings)", "", outside_code(body))
    for active in ("@", "<", "](", "evil", "#"):
        assert active not in rendered, body


def test_a_file_name_cannot_leave_its_code_span():
    body = format_comment(make_review(findings=[
        Finding("a`b\n\n# @octocat ``.py", 1, "info", "ok")]))

    [heading] = [line for line in body.split("\n") if line.startswith("**1.")]
    assert heading.endswith(", line 1")
    assert "@" not in outside_code(body)


def test_control_and_invisible_characters_are_removed():
    nasty = "a\x00b\x1b[31m‮c⁦d\ud800e"

    body = format_comment(make_review(
        summary=nasty, findings=[Finding(nasty, 1, "info", nasty)]))

    body.encode("utf-8")
    for char in "\x00\x1b‮⁦\ud800":
        assert char not in body


def test_long_text_is_wrapped():
    body = format_comment(make_review(summary="word " * 120, findings=[]))

    assert max(len(line) for line in body.split("\n")) <= 100
    assert body.count("word") == 120


def test_many_findings_are_cut_to_fit_a_github_comment():
    findings = [Finding(f"f{n}.py", n, "info", "é" * 400) for n in range(1, 501)]

    body = format_comment(make_review(findings=findings))

    assert len(body.encode()) <= MAX_BODY_BYTES < 65536
    shown = len(re.findall(r"^\*\*\d+\. info\*\*", body, re.MULTILINE))
    assert 0 < shown < 500
    assert f"{500 - shown} more findings were left out" in body
    outside_code(body)  # every block is closed


@pytest.mark.parametrize("finding", [
    Finding("d/" * 100_000, 1, "info", "ok"),
    Finding("a.py", 10 ** 300, "info", "`" * 400),
])
def test_oversized_findings_stay_within_the_limit(finding):
    body = format_comment(make_review(summary="`" * 600, findings=[finding] * 100))

    assert len(body.encode()) <= MAX_BODY_BYTES
    outside_code(body)


# Dry run

def test_dry_run_logs_the_body_and_makes_no_request(monkeypatch, caplog, no_network):
    caplog.set_level(logging.INFO)
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    review = make_review()

    publish_review(Job(**job_payload()), review)

    [line] = [r for r in caplog.records if r.getMessage() == DRY_RUN_MESSAGE]
    assert DRY_RUN_MESSAGE == "dry run: review comment not posted"
    assert line.body == format_comment(review, Job(**job_payload()))
    assert (line.repo, line.pr_number) == ("octo-org/example", 42)
    assert (line.reviewer, line.findings, line.truncated, line.sample) == (
        "claude", 1, False, False)


# Live

def test_live_posts_the_comment_to_the_issue_comments_endpoint(live, github, caplog):
    caplog.set_level(logging.DEBUG)
    review = make_review(summary="private_summary")

    publish_review(Job(**job_payload()), review, base_url=github.url)

    [(path, headers, body)] = github.posts
    assert path == "/repos/octo-org/example/issues/42/comments"
    assert json.loads(body) == {"body": format_comment(review, Job(**job_payload()))}
    assert headers["authorization"] == f"Bearer {TOKEN}"
    assert headers["accept"] == "application/vnd.github+json"
    assert headers["content-type"] == "application/json"
    assert headers["x-github-api-version"] == "2022-11-28"
    assert headers["user-agent"] == "reviewloop-worker"
    assert github.requests == []
    assert "review comment posted" in caplog.messages
    assert DRY_RUN_MESSAGE not in caplog.messages
    logged = str([vars(r) for r in caplog.records])
    assert "private_summary" not in logged and TOKEN not in logged


def test_a_live_stub_review_is_posted_marked_and_warned_about(live, github, caplog):
    publish_review(Job(**job_payload()), make_review(reviewer="stub"), base_url=github.url)

    [(_, _, body)] = github.posts
    assert "Stub review: no model was called" in json.loads(body)["body"]
    [warning] = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert "stub" in warning.getMessage()


def test_a_sample_review_is_never_posted(live, no_network):
    with pytest.raises(CommentError, match="sample"):
        publish_review(Job(**job_payload()), make_review(sample=True))


@pytest.mark.parametrize("token", ["", "   "])
def test_live_without_a_token_fails_without_a_request(monkeypatch, no_network, token):
    monkeypatch.setenv("REVIEW_DRY_RUN", "false")
    monkeypatch.setenv("GITHUB_TOKEN", token)

    with pytest.raises(CommentError, match="GITHUB_TOKEN is not set"):
        publish_review(Job(**job_payload()), make_review())


def test_a_malformed_token_is_not_echoed(no_network):
    with pytest.raises(CommentError, match="GITHUB_TOKEN") as raised:
        post_comment("octo-org/example", 42, "hi", "secret\nvalue")
    assert "secret" not in str(raised.value)


@pytest.mark.parametrize("repo, number", [
    ("octo-org/../x", 1), ("octo-org", 1), ("a/b?c", 1), ("a/b", 0), ("a/b", "1"), ("a/b", True)])
def test_a_bad_target_is_refused(no_network, repo, number):
    with pytest.raises(CommentError, match="invalid"):
        post_comment(repo, number, "hi", TOKEN)


@pytest.mark.parametrize("status", [200, 202, 204, 400, 401, 403, 404, 410, 422, 500, 502, 503])
def test_any_status_but_created_fails(github, status):
    github.post_reply = Reply(status=status, body=b"private_response")

    with pytest.raises(CommentError, match=str(status)) as raised:
        post_comment("octo-org/example", 42, "hi", TOKEN, base_url=github.url)

    assert not isinstance(raised.value, RateLimited)
    assert "private_response" not in str(raised.value) and TOKEN not in str(raised.value)
    assert len(github.posts) == 1  # no retry here: the queue does that


@pytest.mark.parametrize("status, headers", [
    (429, {}),
    (429, {"Retry-After": "60"}),
    (403, {"Retry-After": "60"}),
    (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1790000000"}),
])
def test_rate_limits_fail_and_are_logged(github, caplog, status, headers):
    github.post_reply = Reply(status=status, headers=headers)

    with pytest.raises(RateLimited, match=str(status)) as raised:
        post_comment("octo-org/example", 42, "hi", TOKEN, base_url=github.url)

    for value in headers.values():
        assert value in str(raised.value)
    assert "github rate limit reached" in caplog.messages


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_redirects_are_not_followed(github, status):
    with MockGitHub() as other:
        github.post_reply = Reply(status=status, headers={"Location": f"{other.url}/elsewhere"})

        with pytest.raises(CommentError, match=str(status)):
            post_comment("octo-org/example", 42, "hi", TOKEN, base_url=github.url)

        assert other.posts == [] and other.requests == []


def test_netrc_credentials_are_not_used(github, monkeypatch, tmp_path):
    netrc = tmp_path / "netrc"
    netrc.write_text("machine 127.0.0.1 login someone password netrc-secret\n")
    monkeypatch.setenv("NETRC", str(netrc))

    post_comment("octo-org/example", 42, "hi", TOKEN, base_url=github.url)

    [(_, headers, _)] = github.posts
    assert headers["authorization"] == f"Bearer {TOKEN}"


def test_a_slow_response_times_out(github):
    github.post_reply = Reply(status=201, delay=5)
    started = time.monotonic()

    with pytest.raises(CommentError, match="ReadTimeout"):
        post_comment("octo-org/example", 42, "hi", TOKEN, base_url=github.url,
                     read_timeout=0.2)

    assert time.monotonic() - started < 3


def test_the_response_body_is_not_waited_for(github):
    github.post_reply = Reply(status=201, body=b"x" * 4000, trickle=0.5)
    started = time.monotonic()

    post_comment("octo-org/example", 42, "hi", TOKEN, base_url=github.url)

    assert time.monotonic() - started < 3


def test_a_network_error_fails_without_details():
    with MockGitHub() as server:
        url = server.url  # nothing listens here once the server is closed

    with pytest.raises(CommentError, match="ConnectionError|ConnectTimeout") as raised:
        post_comment("octo-org/example", 42, "hi", TOKEN, base_url=url, connect_timeout=1)

    assert TOKEN not in str(raised.value) and url not in str(raised.value)


def test_the_timeouts_fit_the_time_left_for_a_job():
    worst = comment_poster.WRITE_BUDGET
    assert JOB_DEADLINE + worst <= CLAIM_IDLE_MS / 1000 - 5


def test_every_bounded_step_of_a_job_ends_before_it_can_be_reclaimed():
    # The review (with the lookup of G-05 inside it), the hand over, the writing
    # of the comment (one PATCH, or a PATCH answered 404 and then a POST, which
    # share one budget) and the acknowledgement.
    import gemini_reviewer
    import github_auth
    from consumer import connect

    redis = connect("redis://localhost:6379/0").connection_pool.connection_kwargs
    worst = (JOB_DEADLINE + gemini_reviewer._COLLECT_GRACE
             + comment_poster.WRITE_BUDGET
             # the acknowledgement, if Redis has to reconnect first
             + redis["socket_connect_timeout"] + redis["socket_timeout"])
    assert worst < CLAIM_IDLE_MS / 1000 - 2
    # M2-GA-1: the authentication requests (installation lookup, token exchange,
    # bot lookup, one refresh after a 401) and the duplicate lookup all run
    # before the review, inside JOB_DEADLINE, which the review's deadline is
    # absolute about. Writing the comment makes none (the job's token is held),
    # and a 401 there fails the job instead of fetching a token.
    request = github_auth.CONNECT_TIMEOUT + github_auth.READ_TIMEOUT
    before_review = (github_auth.BUDGET + 2 * request
                     + comment_poster.LOOKUP_BUDGET + comment_poster.LOOKUP_CONNECT_TIMEOUT
                     + comment_poster.LOOKUP_READ_TIMEOUT)
    assert before_review <= JOB_DEADLINE - 10
