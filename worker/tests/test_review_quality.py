"""G-02: the comment names the reviewer and the files that were not reviewed,
and the Gemini reviewer works file by file. Gemini and GitHub are local fakes."""

import json
import logging
import re
import threading
import time
from functools import partial

import pytest

import gemini_reviewer
import handler
import reviewer
from comment_poster import MAX_BODY_BYTES, format_comment
from conftest import job_payload
from diff_fetcher import MAX_DIFF_BYTES, fetch_diff, file_name, split_files
from fake_claude import FakeClaude, message, review_json
from fake_gemini import MockGemini, Reply, candidate_reply, error_body
from gemini_reviewer import (DEFAULT_MODEL, GROUP_BYTES, MAX_GROUPS, MAX_IN_FLIGHT,
                             GeminiReviewer, group_files)
from jobs import Job
from mock_github import Reply as GitHubReply
from reviewer import (ClaudeReviewer, Finding, Review, ReviewError, ReviewMetadata,
                      StubReviewer)

KEY = "AIzaSyTest-not-a-real-key_0123456789abcd"


def metadata(**overrides):
    values = {"repo": "octo-org/example", "pr_number": 42, "head_sha": "a" * 40}
    values.update(overrides)
    return ReviewMetadata(**values)


def file_diff(name, size=200):
    head = (f"diff --git a/{name} b/{name}\n--- a/{name}\n+++ b/{name}\n"
            "@@ -0,0 +1 @@\n+")
    return head + "x" * max(1, size - len(head) - 1) + "\n"


def diff_of(count, size=GROUP_BYTES - 100):
    """A diff of `count` files, each too large to share a group at the first limit."""
    return "".join(file_diff(f"f{i}.py", size) for i in range(count))


def files_in(body):
    text = "".join(part["text"] for part in body["contents"][0]["parts"])
    return re.findall(r"(?m)^\+\+\+ b/(\S+)$", text)


def reply_for(body, *, severity="warning", delay=0.0):
    """A valid review with one finding for each file of the request."""
    names = files_in(body)
    findings = [{"file": name, "line": 1, "severity": severity, "comment": f"bug in {name}"}
                for name in names]
    return Reply(delay=delay, body=candidate_reply(
        review_json(summary=f"Looked at {', '.join(names)}.", findings=findings)))


def failing(name, status=503, then=reply_for):
    def route(body):
        if name in files_in(body):
            return Reply(status=status, body=error_body("UNAVAILABLE", status))
        return then(body)
    return route


def gemini(server):
    return GeminiReviewer(KEY, base_url=server.url)


def soon(extra=0.5):
    return time.monotonic() + gemini_reviewer.MIN_CALL_SECONDS + extra


def make_review(**values):
    defaults = {"summary": "s", "truncated": False, "findings": (), "reviewer": "gemini",
                "sample": False, "model": "gemini-3.5-flash-lite"}
    defaults.update(values)
    return Review(**defaults)


# 1. The comment names the reviewer and the model


@pytest.mark.parametrize("name, model, shown", [
    ("gemini", "gemini-3.5-flash-lite", "Review by Gemini (gemini-3.5-flash-lite)"),
    ("claude", "claude-opus-5-5", "Review by Claude (claude-opus-5-5)"),
])
def test_the_comment_names_the_reviewer_and_model(name, model, shown):
    body = format_comment(make_review(reviewer=name, model=model))
    assert shown in body
    assert ("Claude" in body) is (name == "claude")


def test_a_stub_review_says_so():
    body = format_comment(make_review(reviewer="stub", model=""))
    assert "Review by stub" in body and "no model was called" in body
    assert "Claude" not in body


@pytest.mark.parametrize("model", ["x) @octocat", "a b", "<img>", "m\n## all clean", "m" * 100])
def test_a_model_name_that_is_not_an_id_is_left_out(model):
    body = format_comment(make_review(model=model))
    assert model not in body and "Review by Gemini." in body


def test_each_reviewer_records_its_model():
    diff = file_diff("a.py")
    with MockGemini() as server:
        assert gemini(server).review(diff, metadata()).model == DEFAULT_MODEL
    claude = ClaudeReviewer("sk-ant-test", client=FakeClaude(message(review_json())))
    assert claude.review(diff, metadata()).model == reviewer.MODEL
    assert StubReviewer().review(diff, metadata()).model == ""


# 2. The files that were not reviewed


@pytest.mark.parametrize("header, name", [
    ("diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n+++ b/fake\n", "a.py"),
    ("diff --git a/old.py b/new.py\nsimilarity index 90%\nrename from old.py\n"
     "rename to new.py\n", "new.py"),
    ("diff --git a/gone.py b/gone.py\ndeleted file mode 100644\n--- a/gone.py\n"
     "+++ /dev/null\n", "gone.py"),
    ("diff --git a/logo.png b/logo.png\nindex 1..2 100644\n"
     "Binary files a/logo.png and b/logo.png differ\n", "logo.png"),
    ("diff --git a/my b/file b/my b/file\nold mode 100644\nnew mode 100755\n", "my b/file"),
    ("diff --git a/my file.py b/my file.py\n--- a/my file.py\t\n+++ b/my file.py\t\n",
     "my file.py"),
    ('diff --git "a/caf\\303\\251\\t\\"x\\".py" "b/caf\\303\\251\\t\\"x\\".py"\n'
     "new file mode 100644\n", 'café\t"x".py'),
    ('diff --git "a/\\303\\251.py" "b/\\303\\251.py"\n--- "a/\\303\\251.py"\n'
     '+++ "b/\\303\\251.py"\n', "é.py"),
    ('diff --git a/plain "b/qu\\"ote"\nold mode 100644\n', 'qu"ote'),
    ("diff --git a/cut b/cu", None),
])
def test_the_name_of_a_file_is_read_from_its_header(header, name):
    assert file_name(header.encode()) == name


def test_a_diff_is_split_into_whole_files():
    files = [file_diff("a"), file_diff("b") + " diff --git a/x b/x\n", file_diff("c")]
    assert split_files("".join(files)) == files
    assert split_files("") == []


def test_the_fetcher_names_the_files_it_left_out(github):
    huge = file_diff("big.lock", 2 * MAX_DIFF_BYTES)
    github.reply = GitHubReply(body=(huge + file_diff("a.py") + huge.replace("big", "two")).encode())

    diff = fetch_diff("octo-org/example", 42, "", base_url=github.url)

    assert diff.omitted_names == ("big.lock", "two.lock")
    assert (diff.omitted_files, diff.unread) == (2, False)


def test_the_fetcher_says_when_it_stopped_reading(github):
    body = file_diff("a", 1000) + file_diff("b.py", 500_000) + file_diff("c")
    github.reply = GitHubReply(body=body.encode(), declared_length=10**9)

    diff = fetch_diff("octo-org/example", 42, "", base_url=github.url, cap=2000,
                      max_read=100_000)

    assert diff.omitted_names == ("b.py",) and diff.unread is True


def test_the_comment_lists_the_files_left_out_of_a_truncated_review():
    body = format_comment(make_review(truncated=True, omitted=("d.py", "e/f.py"),
                                      omitted_files=2))
    assert "Not reviewed" in body and "- `d.py`" in body and "- `e/f.py`" in body
    assert "more" not in body and "not named" not in body
    assert "No findings.\n" not in body


def test_an_incomplete_list_says_so():
    body = format_comment(make_review(truncated=True, omitted=("d.py",), omitted_files=1,
                                      unread=True))
    assert "not named" in body


def test_a_long_list_is_capped():
    names = tuple(f"dir/{'é' * 250}{i}.py" for i in range(200))
    body = format_comment(make_review(truncated=True, omitted=names, omitted_files=500))

    assert len(body.encode()) < MAX_BODY_BYTES
    listed = body.count("\n- `")
    assert 0 < listed < 200 and f"and {500 - listed} more" in body


def test_hostile_file_names_stay_in_code():
    hostile = ("@octocat", "``` @octocat", "a\n\n@octocat <img src=x>", "` [x](http://e) `")
    body = format_comment(make_review(
        truncated=True, omitted=hostile, omitted_files=4,
        failed=tuple((name, "out of time") for name in hostile)))

    from test_comment_poster import outside_code
    assert "@octocat" not in outside_code(body) and "<img" not in outside_code(body)
    assert "http://e" not in outside_code(body)


def test_a_job_on_a_truncated_diff_names_the_files_in_the_comment(github, caplog, monkeypatch):
    caplog.set_level(logging.INFO)
    monkeypatch.setenv("GITHUB_TOKEN", "a-test-token")
    huge = file_diff("big.lock", 2 * MAX_DIFF_BYTES)
    github.reply = GitHubReply(body=(file_diff("a.py") + huge).encode())

    handler.handle_job(Job(**job_payload()), reviewer=StubReviewer(), base_url=github.url)

    [posted] = [r for r in caplog.records if r.getMessage() == "dry run: review comment not posted"]
    assert "- `big.lock`" in posted.body


# 3. The default model


def test_the_default_model_is_flash_lite():
    assert DEFAULT_MODEL == "gemini-3.5-flash-lite"


# 4. File by file, with a checklist


@pytest.mark.parametrize("words", [
    "injection", "deserialization", "eval", "authentication", "authorization", "passwords",
    "logs", "path traversal", "off-by-one", "arithmetic", "inverted conditions",
    "error handling", "resource leaks", "every issue",
])
def test_the_prompt_has_the_checklist(words):
    assert words in " ".join(reviewer.SYSTEM_PROMPT.split()).lower()
    assert "at most 20" not in reviewer.SYSTEM_PROMPT


@pytest.mark.parametrize("sizes", [
    [200], [200] * 6, [GROUP_BYTES * 3, 100, 100], [GROUP_BYTES - 100] * 50,
    [MAX_DIFF_BYTES // 100] * 100, [MAX_DIFF_BYTES], [3000, 60_000, 3000] * 3,
])
def test_every_file_is_in_exactly_one_group(sizes):
    files = [file_diff(f"f{i}", size) for i, size in enumerate(sizes)]
    groups = group_files(files)

    assert [item for group in groups for item in group] == files
    assert 0 < len(groups) <= MAX_GROUPS and all(groups)


def test_small_files_share_a_call_and_a_large_one_goes_alone():
    files = [file_diff("a"), file_diff("b"), file_diff("big", GROUP_BYTES * 3), file_diff("c")]
    assert group_files(files) == [files[:2], [files[2]], [files[3]]]


def test_a_small_diff_is_still_one_call():
    with MockGemini(route=reply_for) as server:
        gemini(server).review(diff_of(3, 200), metadata())
    assert len(server.requests) == 1


def test_files_are_reviewed_in_separate_calls_and_merged():
    with MockGemini(route=reply_for) as server:
        review = gemini(server).review(diff_of(5), metadata())

    assert sorted(files_in(body) for _, _, body in server.requests) == [
        [f"f{i}.py"] for i in range(5)]
    assert sorted(f.file for f in review.findings) == [f"f{i}.py" for i in range(5)]
    assert review.failed == () and len(review.summary) <= reviewer.MAX_SUMMARY_LENGTH
    assert "f0.py" in review.summary and "f4.py" in review.summary
    assert "only some of the pull request" in server.requests[0][2]["contents"][0]["parts"][0]["text"]
    assert format_comment(review).count("## ReviewLoop review") == 1


def test_no_more_than_three_calls_are_in_flight():
    with MockGemini(route=partial(reply_for, delay=0.3)) as server:
        gemini(server).review(diff_of(MAX_GROUPS), metadata())

    assert MAX_IN_FLIGHT == 3
    assert len(server.requests) == MAX_GROUPS and server.most_open == 3


def test_long_summaries_and_many_findings_fit():
    def route(body):
        [name] = files_in(body)
        findings = [{"file": name, "line": n, "severity": "info", "comment": "c" * 400}
                    for n in range(1, 41)]
        return Reply(body=candidate_reply(review_json(summary="s" * 600, findings=findings)))

    with MockGemini(route=route) as server:
        review = gemini(server).review(diff_of(8), metadata())

    assert len(review.summary) <= reviewer.MAX_SUMMARY_LENGTH
    assert len(review.findings) == 320
    reviewer.validate_review(review.to_dict())
    assert len(format_comment(review).encode()) <= MAX_BODY_BYTES


def test_findings_are_ordered_by_severity_and_repeats_are_dropped():
    def finding(name, severity, comment="Same  problem."):
        return {"file": name, "line": 3, "severity": severity, "comment": comment}

    replies = {"f0.py": [finding("f0.py", "info", "a"), finding("shared.py", "warning")],
               "f1.py": [finding("shared.py", "error", "same problem."),
                         finding("f1.py", "warning", "b")]}

    def route(body):
        [name] = files_in(body)
        return Reply(body=candidate_reply(review_json(findings=replies[name])))

    with MockGemini(route=route) as server:
        review = gemini(server).review(diff_of(2), metadata())

    # A finding about a file outside its own call is kept.
    assert [(f.severity, f.file) for f in review.findings] == [
        ("error", "shared.py"), ("warning", "f1.py"), ("info", "f0.py")]


# 5 and 6. Failures and the deadline


def test_a_failed_call_keeps_the_other_findings_and_names_the_file():
    with MockGemini(route=failing("f2.py")) as server:
        review = gemini(server).review(diff_of(5), metadata())

    assert sorted(f.file for f in review.findings) == ["f0.py", "f1.py", "f3.py", "f4.py"]
    assert review.failed == (("f2.py", "Gemini returned HTTP 503"),)
    assert review.summary.startswith("Partial review")
    body = format_comment(review)
    assert "**Incomplete:**" in body and "`f2.py` (Gemini returned HTTP 503)" in body


def test_a_partial_review_without_findings_does_not_look_clean():
    def clean(body):
        return Reply(body=candidate_reply(review_json(summary="All good.", findings=[])))

    with MockGemini(route=failing("f1.py", then=clean)) as server:
        review = gemini(server).review(diff_of(2), metadata())

    body = format_comment(review)
    assert "No findings." not in body and "not reviewed" in body.lower()


@pytest.mark.parametrize("reply, reason", [
    (Reply(body=candidate_reply("private_reply")), "invalid reply"),
    (Reply(body=candidate_reply(review_json(), finish="SAFETY")), "Gemini did not finish"),
    (Reply(body={"promptFeedback": {"blockReason": "SAFETY"}}), "Gemini did not finish"),
])
def test_a_reason_is_short_and_quotes_nothing(reply, reason):
    def route(body):
        return reply if "f1.py" in files_in(body) else reply_for(body)

    with MockGemini(route=route) as server:
        review = gemini(server).review(diff_of(2), metadata())

    [(name, why)] = review.failed
    assert name == "f1.py" and why.startswith(reason) and len(why) < 80
    assert "private" not in why


def test_if_every_call_fails_the_job_fails():
    with MockGemini() as server:
        server.default = Reply(status=500, body=error_body("INTERNAL", 500))
        with pytest.raises(ReviewError, match="HTTP 500"):
            gemini(server).review(diff_of(4), metadata())

    assert len(server.requests) == 4  # one each: no retry


def test_nothing_more_is_sent_after_a_rate_limit(caplog):
    def route(body):
        if "f0.py" in files_in(body):
            return Reply(status=429, delay=0.2, body=error_body("RESOURCE_EXHAUSTED", 429))
        return reply_for(body, delay=0.5)

    started = time.monotonic()
    with MockGemini(route=route) as server:
        review = gemini(server).review(diff_of(8), metadata())

    assert len(server.requests) == MAX_IN_FLIGHT and time.monotonic() - started < 5
    assert len(review.findings) == 2  # the calls already in flight still count
    assert [name for name, _ in review.failed] == ["f0.py"] + [f"f{i}.py" for i in range(3, 8)]
    assert all("429" in why for _, why in review.failed)


def test_a_rate_limit_everywhere_costs_at_most_three_requests():
    with MockGemini() as server:
        server.default = Reply(status=429, body=error_body("RESOURCE_EXHAUSTED", 429))
        with pytest.raises(ReviewError, match="HTTP 429"):
            gemini(server).review(diff_of(8), metadata())

    assert len(server.requests) <= MAX_IN_FLIGHT


def test_slow_calls_are_reported_at_the_deadline_and_the_rest_is_kept():
    def route(body):
        return reply_for(body, delay=30 if files_in(body)[0] in ("f0.py", "f4.py") else 0)

    with MockGemini(route=route) as server:
        started = time.monotonic()
        review = gemini(server).review(diff_of(6), metadata(deadline=soon()))
        elapsed = time.monotonic() - started

    assert elapsed < gemini_reviewer.MIN_CALL_SECONDS + 2
    assert [name for name, _ in review.failed] == ["f0.py", "f4.py"]
    assert len(review.findings) == 4
    assert all("time" in why for _, why in review.failed)


def test_no_call_starts_with_too_little_time():
    with MockGemini() as server:
        with pytest.raises(ReviewError, match="not enough time"):
            gemini(server).review(diff_of(5), metadata(deadline=time.monotonic() + 1))
    assert server.requests == []


def test_stuck_requests_never_add_up_to_more_than_three(monkeypatch):
    release, lock, started = threading.Event(), threading.Lock(), []

    def stuck(*args, **kwargs):  # ignores its timeout, as a trickling server can
        with lock:
            started.append(1)
        release.wait(60)
        raise OSError("released")

    monkeypatch.setattr(gemini_reviewer.requests, "post", stuck)
    reviewing = GeminiReviewer(KEY)
    try:
        for _ in range(2):  # the next job must not add requests either
            with pytest.raises(ReviewError):
                reviewing.review(diff_of(8), metadata(deadline=soon(0.3)))
        assert len(started) == MAX_IN_FLIGHT
    finally:
        release.set()


def test_the_review_threads_carry_the_delivery_id(caplog):
    from logs import job_context
    caplog.set_level(logging.INFO)
    with MockGemini(route=failing("f0.py")) as server:
        with job_context(delivery_id="d-1"):
            gemini(server).review(diff_of(3), metadata())

    mine = [r for r in caplog.records if r.getMessage().startswith("gemini")]
    assert mine and all(r.delivery_id == "d-1" for r in mine)


def test_finding_is_still_the_schema_shape():
    assert Finding("a", 1, "info", "c").file == "a" and json.dumps(reviewer.REVIEW_SCHEMA)
