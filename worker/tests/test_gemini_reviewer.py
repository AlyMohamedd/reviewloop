"""The Gemini reviewer and the choice of reviewer. Gemini is always a server on
127.0.0.1: no test needs a key, and none reaches Google."""

import json
import logging
import time
from functools import partial

import pytest
import requests

import gemini_reviewer
import handler
import reviewer
from conftest import Running, add_job, dead_entries, make_consumer, pending, wait_until
from fake_gemini import (MockGemini, Reply, candidate_reply, error_body, good_reply)
from fake_claude import review_json
from gemini_reviewer import DEFAULT_MODEL, GeminiReviewer
from logs import error_text, redact
from reviewer import (ClaudeReviewer, ReviewError, ReviewMetadata, ReviewerConfigError,
                      StubReviewer, make_reviewer)

DIFF = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -0,0 +1 @@\n+private_source\n"
KEY = "AIzaSyTest-not-a-real-key_0123456789abcd"
OTHER_KEY = "sk-ant-test-not-a-real-key"


def metadata(**overrides):
    values = {"repo": "octo-org/example", "pr_number": 42, "head_sha": "a" * 40}
    values.update(overrides)
    return ReviewMetadata(**values)


@pytest.fixture
def no_sleep(monkeypatch):
    """The reviewer never waits for a retry: sleeping is a failure."""
    def refuse(seconds):
        raise AssertionError(f"slept for {seconds}")

    monkeypatch.setattr(time, "sleep", refuse)


def reviewer_for(server, **kwargs):
    return GeminiReviewer(KEY, base_url=server.url, **kwargs)


def user_text(body):
    [turn] = body["contents"]
    assert turn["role"] == "user"
    return "".join(part["text"] for part in turn["parts"])


def logged(caplog):
    return "".join(f"{r.getMessage()} {vars(r)}" for r in caplog.records)


# The request


def test_a_review_is_one_request_with_the_key_in_a_header_only(no_sleep):
    with MockGemini() as server:
        review = reviewer_for(server).review(DIFF, metadata())

    [(path, headers, body)] = server.requests
    assert path == f"/v1beta/models/{DEFAULT_MODEL}:generateContent"
    assert headers["x-goog-api-key"] == KEY
    assert headers["content-type"] == "application/json"
    assert "authorization" not in headers
    assert KEY not in path and KEY not in json.dumps(body)
    assert body["systemInstruction"] == {"parts": [{"text": reviewer.SYSTEM_PROMPT}]}
    text = user_text(body)
    assert "octo-org/example" in text and "private_source" in text
    assert "diff-" in text  # the diff sits between tags with a random name
    config = body["generationConfig"]
    assert config["maxOutputTokens"] == gemini_reviewer.MAX_OUTPUT_TOKENS
    assert config["responseMimeType"] == "application/json"
    assert config["thinkingConfig"] == {"thinkingLevel": "low"}
    assert review.reviewer == "gemini"
    assert review.summary == "Adds a greeting helper."
    assert review.findings[0].file == "a.py" and review.findings[0].line == 3


def test_the_default_model_is_the_documented_stable_flash_model():
    assert DEFAULT_MODEL == "gemini-3.8-flash"


@pytest.mark.parametrize("model, thinking", [
    ("gemini-3.6-flash", True),
    ("models/gemini-3-flash-preview", True),
    ("gemini-2.5-flash-lite", False),  # older models reject thinkingLevel
])
def test_the_model_can_be_chosen_and_thinking_is_set_only_where_it_is_supported(model, thinking):
    with MockGemini() as server:
        chosen = reviewer_for(server, model=model)
        chosen.review(DIFF, metadata())

    [(path, _, body)] = server.requests
    assert path == f"/v1beta/models/{model.removeprefix('models/')}:generateContent"
    assert ("thinkingConfig" in body["generationConfig"]) is thinking


def test_the_review_is_the_same_whether_or_not_the_diff_is_truncated():
    with MockGemini(Reply(body=good_reply())) as server:
        review = reviewer_for(server).review(DIFF, metadata(truncated=True))

    # The model's own claim is ignored: only the fetcher knows.
    assert review.truncated is True
    assert "incomplete" in user_text(server.requests[0][2])


def test_a_reply_in_a_code_fence_is_accepted():
    fenced = "```json\n" + review_json() + "\n```"
    with MockGemini(Reply(body=candidate_reply(fenced))) as server:
        review = reviewer_for(server).review(DIFF, metadata())

    assert review.findings and len(server.requests) == 1


def test_thought_parts_are_not_part_of_the_answer():
    parts = [{"text": "thinking about private_source", "thought": True},
             {"text": review_json()}]
    with MockGemini(Reply(body=candidate_reply(parts=parts))) as server:
        review = reviewer_for(server).review(DIFF, metadata())

    assert review.summary == "Adds a greeting helper."


@pytest.mark.parametrize("truncated, words", [(False, "no changes"), (True, "too large")])
def test_an_empty_diff_is_not_sent(truncated, words):
    with MockGemini() as server:
        review = reviewer_for(server).review("  \n", metadata(truncated=truncated))

    assert server.requests == []
    assert words in review.summary and review.findings == () and review.reviewer == "gemini"


# Repair


def test_an_invalid_reply_gets_one_repair_request_without_the_bad_reply():
    bad = candidate_reply('{"summary": "private_reply", "findings": [{"file": "a"}]}')
    with MockGemini(Reply(body=bad), Reply(body=good_reply())) as server:
        review = reviewer_for(server).review(DIFF, metadata())

    assert review.reviewer == "gemini"
    first, second = (user_text(body) for _, _, body in server.requests)
    assert "rejected" not in first
    assert "rejected" in second and "private_source" in second
    assert "private_reply" not in second  # the bad reply is not sent back


def test_two_invalid_replies_fail_the_job_without_quoting_them(caplog):
    caplog.set_level(logging.DEBUG)
    bad = Reply(body=candidate_reply("private_reply, not JSON"))
    with MockGemini(bad, bad, bad) as server:
        with pytest.raises(ReviewError) as caught:
            reviewer_for(server).review(DIFF, metadata())

    assert len(server.requests) == 2
    assert "invalid review twice" in str(caught.value)
    assert "private_reply" not in str(caught.value) + logged(caplog)


@pytest.mark.parametrize("reply", [
    candidate_reply(review_json(), finish="MAX_TOKENS"),
    candidate_reply(None),  # STOP with no text
    candidate_reply(parts=[{"text": "all thought", "thought": True}]),
    {"candidates": [{"finishReason": "STOP"}]},  # no content at all
    candidate_reply(parts=[{"inlineData": {"mimeType": "image/png", "data": "AA=="}}]),
])
def test_a_cut_off_or_empty_reply_is_repaired_once(reply):
    with MockGemini(Reply(body=reply), Reply(body=good_reply())) as server:
        review = reviewer_for(server).review(DIFF, metadata())

    assert len(server.requests) == 2 and review.findings


def test_a_reply_cut_off_twice_fails_after_two_requests():
    cut = Reply(body=candidate_reply('{"summary": "x', finish="MAX_TOKENS"))
    with MockGemini(cut, cut, cut) as server:
        with pytest.raises(ReviewError, match="invalid review twice.*length limit"):
            reviewer_for(server).review(DIFF, metadata())

    assert len(server.requests) == 2


# Replies that fail the job at once


@pytest.mark.parametrize("finish", [
    "SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "LANGUAGE", "OTHER",
    "MALFORMED_FUNCTION_CALL", "FINISH_REASON_UNSPECIFIED", None, "stop", 5,
])
def test_a_reply_that_did_not_stop_normally_fails_at_once(finish):
    # Even if it holds text that looks like a review.
    with MockGemini(Reply(body=candidate_reply(review_json(), finish=finish))) as server:
        with pytest.raises(ReviewError, match="stopped without finishing") as caught:
            reviewer_for(server).review(DIFF, metadata())

    assert len(server.requests) == 1
    assert "private" not in str(caught.value)
    if finish in ("SAFETY", "RECITATION"):
        assert finish in str(caught.value)


@pytest.mark.parametrize("reason", ["SAFETY", "OTHER", "BLOCKLIST", "PROHIBITED_CONTENT",
                                    "IMAGE_SAFETY"])
def test_a_blocked_prompt_fails_at_once_with_the_reason(reason):
    reply = {"promptFeedback": {"blockReason": reason}, "usageMetadata": {}}
    with MockGemini(Reply(body=reply)) as server:
        with pytest.raises(ReviewError, match=f"blocked the diff.*{reason}"):
            reviewer_for(server).review(DIFF, metadata())

    assert len(server.requests) == 1


def test_an_odd_block_reason_is_not_echoed():
    reply = {"promptFeedback": {"blockReason": f"see {KEY} private_source"}}
    with MockGemini(Reply(body=reply)) as server:
        with pytest.raises(ReviewError) as caught:
            reviewer_for(server).review(DIFF, metadata())

    assert KEY not in str(caught.value) and "private_source" not in str(caught.value)


@pytest.mark.parametrize("body", [
    {}, {"candidates": []}, {"candidates": "x"}, {"candidates": [None]},
    {"promptFeedback": {"blockReason": "BLOCK_REASON_UNSPECIFIED"}},
])
def test_a_reply_with_no_candidate_fails_at_once(body):
    with MockGemini(Reply(body=body)) as server:
        with pytest.raises(ReviewError, match="no answer"):
            reviewer_for(server).review(DIFF, metadata())

    assert len(server.requests) == 1


@pytest.mark.parametrize("body", [b"not json private_reply", b"[]", b'"x"', b"null", b""])
def test_a_200_that_is_not_a_json_object_fails_at_once(body, caplog):
    caplog.set_level(logging.DEBUG)
    with MockGemini(Reply(body=body)) as server:
        with pytest.raises(ReviewError, match="not a JSON object") as caught:
            reviewer_for(server).review(DIFF, metadata())

    assert "private_reply" not in str(caught.value) + logged(caplog)


def test_an_oversized_reply_fails(monkeypatch):
    monkeypatch.setattr(gemini_reviewer, "MAX_RESPONSE_BYTES", 100)
    with MockGemini() as server:
        with pytest.raises(ReviewError, match="too large"):
            reviewer_for(server).review(DIFF, metadata())


# HTTP errors: one request, no sleep, no key


@pytest.mark.parametrize("status, code, hint", [
    (400, "INVALID_ARGUMENT", "GEMINI_MODEL"),
    (401, "UNAUTHENTICATED", "GEMINI_API_KEY"),
    (403, "PERMISSION_DENIED", "GEMINI_API_KEY"),
    (404, "NOT_FOUND", "GEMINI_MODEL"),
    (429, "RESOURCE_EXHAUSTED", "rate limit"),
    (500, "INTERNAL", "unavailable"),
    (503, "UNAVAILABLE", "unavailable"),
    (504, "DEADLINE_EXCEEDED", "unavailable"),
])
def test_an_http_error_fails_the_job_with_one_request_and_a_useful_message(
        status, code, hint, caplog, no_sleep):
    caplog.set_level(logging.DEBUG)
    # A server that echoes the key and the diff in its message.
    body = error_body(code, status, message=f"bad key {KEY} for private_source")
    with MockGemini(Reply(status=status, body=body)) as server:
        with pytest.raises(ReviewError) as caught:
            reviewer_for(server).review(DIFF, metadata())

    message = str(caught.value)
    assert len(server.requests) == 1  # no repair, no retry
    assert f"HTTP {status} {code}" in message and hint in message
    assert KEY not in message + logged(caplog) and "private_source" not in message


def test_api_key_invalid_is_named_without_echoing_anything_else():
    body = error_body("INVALID_ARGUMENT", 400, reason="API_KEY_INVALID",
                      message="API key not valid: " + KEY)
    with MockGemini(Reply(status=400, body=body)) as server:
        with pytest.raises(ReviewError) as caught:
            reviewer_for(server).review(DIFF, metadata())

    assert "INVALID_ARGUMENT API_KEY_INVALID" in str(caught.value)
    assert KEY not in str(caught.value)


def test_a_rate_limit_logs_retry_after_and_never_waits_or_loops(caplog, no_sleep):
    caplog.set_level(logging.INFO)
    limited = Reply(status=429, headers={"Retry-After": "37"},
                    body=error_body("RESOURCE_EXHAUSTED", 429, retry_delay="37s"))
    with MockGemini(limited) as server:
        started = time.monotonic()
        with pytest.raises(ReviewError) as caught:
            reviewer_for(server).review(DIFF, metadata())

    assert time.monotonic() - started < 3  # it did not wait for 37 seconds
    assert len(server.requests) == 1
    assert "Retry-After: 37" in str(caught.value)
    [record] = [r for r in caplog.records if r.getMessage() == "gemini request failed"]
    assert record.status == 429 and record.retry_after == "37"
    assert record.retry_delay == "37s" and record.error_status == "RESOURCE_EXHAUSTED"


def test_each_attempt_of_a_job_makes_exactly_one_request(no_sleep):
    # The queue calls review() once per attempt; a failing API is asked once each time.
    with MockGemini(*[Reply(status=429, headers={"Retry-After": "1"}, body={})
                      for _ in range(3)]) as server:
        gemini = reviewer_for(server)
        for attempt in (1, 2, 3):
            with pytest.raises(ReviewError):
                gemini.review(DIFF, metadata())
            assert len(server.requests) == attempt


@pytest.mark.parametrize("value, shown", [
    ("Wed, 21 Oct 2026 07:28:00 GMT", "Wed, 21 Oct 2026 07:28:00 GMT"),
    ("soon <script>" + KEY, "unreadable"),
])
def test_retry_after_is_logged_only_in_a_plain_form(value, shown, caplog):
    caplog.set_level(logging.INFO)
    with MockGemini(Reply(status=503, headers={"Retry-After": value}, body={})) as server:
        with pytest.raises(ReviewError) as caught:
            reviewer_for(server).review(DIFF, metadata())

    assert f"Retry-After: {shown}" in str(caught.value)
    assert KEY not in str(caught.value) + logged(caplog)


@pytest.mark.parametrize("body", [b"", b"<html>private_reply</html>", b"[1]", b'{"error": 5}',
                                  b'{"error": {"status": "lower case private", "details": 3}}'])
def test_an_error_body_that_is_not_in_the_api_format_adds_nothing(body):
    with MockGemini(Reply(status=500, body=body)) as server:
        with pytest.raises(ReviewError) as caught:
            reviewer_for(server).review(DIFF, metadata())

    assert str(caught.value).startswith("Gemini API returned HTTP 500 (Retry-After: none)")
    assert "private" not in str(caught.value)


def test_a_redirect_is_not_followed_so_the_key_goes_nowhere_else():
    with MockGemini() as elsewhere:
        redirect = Reply(status=307, body={}, headers={"Location": elsewhere.url + "/x"})
        with MockGemini(redirect) as server:
            with pytest.raises(ReviewError, match="HTTP 307"):
                reviewer_for(server).review(DIFF, metadata())

    assert len(server.requests) == 1 and elsewhere.requests == []


def test_a_network_error_names_only_its_type(caplog, no_sleep):
    caplog.set_level(logging.DEBUG)
    with MockGemini() as server:
        url = server.url
    with pytest.raises(ReviewError, match="Gemini request failed: ConnectionError") as caught:
        GeminiReviewer(KEY, base_url=url).review(DIFF, metadata())

    assert url not in str(caught.value) and KEY not in str(caught.value) + logged(caplog)


def test_a_reply_that_does_not_come_fails_at_the_deadline(no_sleep):
    with MockGemini(Reply(delay=30)) as server:
        started = time.monotonic()
        with pytest.raises(ReviewError, match="time budget"):
            reviewer_for(server).review(
                DIFF, metadata(deadline=time.monotonic() + gemini_reviewer.MIN_CALL_SECONDS + 0.5))

    assert time.monotonic() - started < 10 and len(server.requests) == 1


def test_no_call_is_made_with_too_little_time_left():
    with MockGemini() as server:
        with pytest.raises(ReviewError, match="not enough time"):
            reviewer_for(server).review(DIFF, metadata(deadline=time.monotonic() + 1))

    assert server.requests == []


def test_no_repair_is_started_with_too_little_time_left():
    bad = Reply(body=candidate_reply("not JSON"))
    with MockGemini(bad) as server:
        deadline = time.monotonic() + gemini_reviewer.MIN_CALL_SECONDS + 0.3
        gemini = reviewer_for(server)
        original = gemini._call

        def slow(body, seconds):
            result = original(body, seconds)
            time.sleep(0.6)  # the first call used up the time
            return result

        gemini._call = slow
        with pytest.raises(ReviewError, match="not enough time.*repair"):
            gemini.review(DIFF, metadata(deadline=deadline))

    assert len(server.requests) == 1


# The key


def test_the_key_never_appears_in_logs_on_success_or_failure(caplog):
    caplog.set_level(logging.DEBUG)
    gemini_reviewer.GeminiReviewer(KEY)
    with MockGemini(Reply(), Reply(status=500, body=error_body("INTERNAL", 500))) as server:
        gemini = reviewer_for(server)
        gemini.review(DIFF, metadata())
        with pytest.raises(ReviewError):
            gemini.review(DIFF, metadata())
        assert KEY not in repr(gemini) and KEY not in str(vars(gemini).get("model"))

    text = logged(caplog)
    assert "gemini replied" in text and KEY not in text and "private_source" not in text


@pytest.mark.parametrize("key", ["", " key", "a b", "key\n", "key\r\nX-Evil: 1", "schlüssel",
                                 "k" * 600, None])
def test_a_key_that_cannot_be_sent_is_refused_without_echoing_it(key):
    with pytest.raises(ReviewerConfigError) as caught:
        GeminiReviewer(key)

    assert "GEMINI_API_KEY" in str(caught.value)
    if key and key.strip():
        assert key.strip() not in str(caught.value)


@pytest.mark.parametrize("model", ["", "a b", "gemini/../x", "x?key=1", "gemini\n3", "m" * 100,
                                   "modèle", "-x"])
def test_a_model_that_is_not_an_id_is_refused(model):
    with pytest.raises(ReviewerConfigError, match="GEMINI_MODEL") as caught:
        GeminiReviewer(KEY, model=model)

    assert KEY not in str(caught.value)


def test_netrc_credentials_are_not_added(tmp_path, monkeypatch):
    netrc = tmp_path / "netrc"
    netrc.write_text("machine 127.0.0.1 login someone password netrc-secret\n")
    monkeypatch.setenv("NETRC", str(netrc))
    with MockGemini() as server:
        reviewer_for(server).review(DIFF, metadata())

    assert "authorization" not in server.requests[0][1]


def test_the_urllib3_and_requests_loggers_stay_quiet():
    GeminiReviewer(KEY)
    for name in ("urllib3", "requests"):
        assert logging.getLogger(name).getEffectiveLevel() >= logging.WARNING


# Redaction


@pytest.mark.parametrize("text", [
    f"GET /v1beta/models/m:generateContent?key={KEY} failed",
    f"headers {{'x-goog-api-key': '{KEY}'}}",
    f"x-goog-api-key: {KEY}",
    f"X-Goog-Api-Key={KEY}",
    f"the key was {KEY}",
    "AIzaSy" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P",
])
def test_log_redaction_covers_gemini_keys(text):
    cleaned = redact(text)
    assert "AIza" not in cleaned and "a1B2c3" not in cleaned and "Test-not-a-real" not in cleaned


def test_log_redaction_covers_a_configured_gemini_key_of_any_shape(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "an-unusual-gemini-value")
    assert redact("got an-unusual-gemini-value back") == "got [REDACTED] back"
    assert "unusual" not in error_text(RuntimeError("oops an-unusual-gemini-value"))


def test_ordinary_text_with_the_word_key_is_unchanged():
    text = "the key is optional; see monkey=1 and primary_key=2"
    assert redact(text) == text


# Choosing a reviewer


def test_unset_provider_keeps_the_old_rule(monkeypatch):
    assert isinstance(make_reviewer(), StubReviewer)
    monkeypatch.setenv("REVIEW_PROVIDER", "  ")
    assert isinstance(make_reviewer(), StubReviewer)
    monkeypatch.setenv("ANTHROPIC_API_KEY", OTHER_KEY)
    assert isinstance(make_reviewer(), ClaudeReviewer)
    monkeypatch.delenv("REVIEW_PROVIDER")
    assert isinstance(make_reviewer(), ClaudeReviewer)


def test_a_gemini_key_alone_does_not_send_anything_to_google(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setenv("GEMINI_API_KEY", KEY)

    assert isinstance(make_reviewer(), StubReviewer)
    assert "REVIEW_PROVIDER is not gemini" in caplog.text and KEY not in logged(caplog)


def test_a_gemini_key_does_not_change_the_claude_choice(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", KEY)
    monkeypatch.setenv("ANTHROPIC_API_KEY", OTHER_KEY)

    assert isinstance(make_reviewer(), ClaudeReviewer)


@pytest.mark.parametrize("value", ["gemini", "GEMINI", " Gemini "])
def test_gemini_is_chosen_with_its_key(monkeypatch, caplog, value):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("REVIEW_PROVIDER", value)
    monkeypatch.setenv("GEMINI_API_KEY", f" {KEY} ")
    monkeypatch.setenv("ANTHROPIC_API_KEY", OTHER_KEY)  # not used

    chosen = make_reviewer()

    assert isinstance(chosen, GeminiReviewer) and chosen.model == DEFAULT_MODEL
    record = [r for r in caplog.records if r.getMessage() == "using the Gemini reviewer"][0]
    assert record.model == DEFAULT_MODEL and record.provider == "gemini"
    assert KEY not in logged(caplog) and OTHER_KEY not in logged(caplog)


def test_gemini_model_overrides_the_default(monkeypatch):
    monkeypatch.setenv("REVIEW_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", KEY)
    monkeypatch.setenv("GEMINI_MODEL", " gemini-3.6-flash ")

    assert make_reviewer().model == "gemini-3.6-flash"
    monkeypatch.setenv("GEMINI_MODEL", "")
    assert make_reviewer().model == DEFAULT_MODEL
    monkeypatch.setenv("GEMINI_MODEL", "bad model")
    with pytest.raises(ReviewerConfigError, match="GEMINI_MODEL"):
        make_reviewer()


@pytest.mark.parametrize("key", [None, "", "   "])
def test_gemini_without_its_key_is_an_error(monkeypatch, key):
    monkeypatch.setenv("REVIEW_PROVIDER", "gemini")
    monkeypatch.setenv("ANTHROPIC_API_KEY", OTHER_KEY)
    if key is not None:
        monkeypatch.setenv("GEMINI_API_KEY", key)

    with pytest.raises(ReviewerConfigError, match="GEMINI_API_KEY") as caught:
        make_reviewer()

    assert OTHER_KEY not in str(caught.value)


def test_claude_without_its_key_is_an_error(monkeypatch):
    monkeypatch.setenv("REVIEW_PROVIDER", "claude")
    monkeypatch.setenv("GEMINI_API_KEY", KEY)

    with pytest.raises(ReviewerConfigError, match="ANTHROPIC_API_KEY") as caught:
        make_reviewer()

    assert KEY not in str(caught.value)


def test_claude_is_chosen_explicitly(monkeypatch):
    monkeypatch.setenv("REVIEW_PROVIDER", "claude")
    monkeypatch.setenv("ANTHROPIC_API_KEY", OTHER_KEY)

    assert isinstance(make_reviewer(), ClaudeReviewer)


def test_stub_is_chosen_explicitly_even_with_keys(monkeypatch):
    monkeypatch.setenv("REVIEW_PROVIDER", "stub")
    monkeypatch.setenv("ANTHROPIC_API_KEY", OTHER_KEY)
    monkeypatch.setenv("GEMINI_API_KEY", KEY)

    assert isinstance(make_reviewer(), StubReviewer)


@pytest.mark.parametrize("value", ["openai", "gemni", "gemini,claude", "true", "AIzaSyLooksLikeAKey"])
def test_an_unknown_provider_is_an_error_that_does_not_echo_it(monkeypatch, value):
    monkeypatch.setenv("REVIEW_PROVIDER", value)
    monkeypatch.setenv("GEMINI_API_KEY", KEY)

    with pytest.raises(ReviewerConfigError, match="REVIEW_PROVIDER") as caught:
        make_reviewer()

    assert value not in str(caught.value) and KEY not in str(caught.value)
    assert "stub, claude, gemini" in str(caught.value)


# Through the job handler and the queue


def run_with(gemini):
    return partial(handler.handle_job, reviewer=gemini)


def test_a_job_with_gemini_completes_in_dry_run(client, caplog):
    caplog.set_level(logging.INFO)
    with MockGemini() as server:
        add_job(client)
        with Running(make_consumer(client, run_with(reviewer_for(server)))):
            wait_until(lambda: "job completed" in caplog.messages, message="completion")

    assert len(server.requests) == 1
    [posted] = [r for r in caplog.records if r.getMessage() == "dry run: review comment not posted"]
    assert posted.reviewer == "gemini" and posted.sample is True
    assert not pending(client) and dead_entries(client) == []
    assert KEY not in logged(caplog)


def test_a_rate_limited_job_costs_one_request_per_attempt_then_dead_letters(client, caplog):
    caplog.set_level(logging.INFO)
    limited = Reply(status=429, headers={"Retry-After": "60"},
                    body=error_body("RESOURCE_EXHAUSTED", 429))
    with MockGemini() as server:
        server.default = limited
        add_job(client)
        with Running(make_consumer(client, run_with(reviewer_for(server)))):
            [dead] = wait_until(lambda: dead_entries(client), message="dead letter")

    assert len(server.requests) == 3  # three attempts, one request each
    assert b"HTTP 429" in dead[b"error"] and KEY.encode() not in dead[b"error"]
    assert not pending(client)
    failures = [r for r in caplog.records if r.getMessage() == "gemini request failed"]
    assert len(failures) == 3 and all(r.retry_after == "60" for r in failures)


def test_a_job_succeeds_once_gemini_recovers(client, caplog):
    caplog.set_level(logging.INFO)
    with MockGemini(Reply(status=503, body=error_body("UNAVAILABLE", 503))) as server:
        add_job(client)
        with Running(make_consumer(client, run_with(reviewer_for(server)))):
            wait_until(lambda: "job completed" in caplog.messages, message="completion")

    assert len(server.requests) == 2
    assert not pending(client) and dead_entries(client) == []
