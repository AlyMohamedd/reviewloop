"""The Gemini reviewer: asks Google's Gemini API (generateContent) for a review.

It shares the schema, the prompt, the parsing and the repair rule with the Claude
reviewer in reviewer.py. A larger diff is reviewed file by file, or a few small
files at a time, and the findings are merged into one review. If some of those
calls fail, the review holds the others' findings and names the files that were
not reviewed; if all fail, so does the job. As there, the diff and the model's reply are untrusted:
neither is logged or put in an error message, and a reply counts only if it
passes the schema.

The API key goes in the x-goog-api-key header, never in the URL. It is checked
when the reviewer is built, so that no library error can echo it, and no error
here mentions anything but the type of a failure, a status and a few words that
the API's own error format allows.

The worker never sleeps or retries inside a job. A rate limit, an overload or a
network error fails that call at once (the whole job, if no call succeeds, and
the queue's own retry delay applies). After a rate limit no further call is
started. All calls end by the job's deadline, and at most MAX_IN_FLIGHT requests
are open at any time, counting ones that were given up on.

Sources (read for G-01, see docs/PROGRESS.md): the Gemini API reference for
models.generateContent, the models, thinking, rate limit and error pages at
ai.google.dev (now served from aistudio.google.com).
"""

import contextvars
import json
import logging
import queue
import re
import threading
from dataclasses import asdict, replace

import requests

import metrics
import reviewer as base
from diff_fetcher import file_name, split_files
from reviewer import (
    DEFAULT_BUDGET, MAX_SUMMARY_LENGTH, MIN_CALL_SECONDS, SEVERITIES, SYSTEM_PROMPT,
    InvalidReview, ReviewError, ReviewerConfigError, _build_review, _describe,
    _empty_diff_review, _repair_note, _review_from_text)

# The model that answered within the deadline in the first trial (see
# docs/PROGRESS.md, G-02). The environment variable GEMINI_MODEL overrides it.
DEFAULT_MODEL = "gemini-3.5-flash-lite"
# Not configurable: the diff is sent only here.
API_URL = "https://generativelanguage.googleapis.com"
API_PATH = "/v1beta/models/{model}:generateContent"
MAX_OUTPUT_TOKENS = 16_000  # thinking tokens count towards this
# Gemini 3 models take thinkingLevel (and cannot switch thinking off); older ones
# reject it, so it is sent only to models named gemini-3...
THINKING_LEVEL = "low"

CONNECT_TIMEOUT = 5
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_ERROR_BYTES = 64 * 1024
_CHUNK_BYTES = 64 * 1024

# Files share a call while they fit in GROUP_BYTES together; a larger file goes
# alone. If that would take more than MAX_GROUPS calls, the limit is raised.
GROUP_BYTES = 4 * 1024
MAX_GROUPS = 8
MAX_IN_FLIGHT = 3
_COLLECT_GRACE = 0.5  # seconds to hand over results that were ready at the deadline

_KEY = re.compile(r"[\x21-\x7e]{1,512}")  # what an HTTP header value may safely hold
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._\-]{0,79}")
_WORD = re.compile(r"[A-Z][A-Z_]{0,59}")  # an enum of the API, e.g. RESOURCE_EXHAUSTED
_VERSION = re.compile(r"[A-Za-z0-9._\-]{1,60}")
_RETRY_AFTER = re.compile(r"[0-9A-Za-z ,:]{1,40}")
_RETRY_DELAY = re.compile(r"\d{1,6}(\.\d{1,9})?s")

log = logging.getLogger("worker")

_HINTS = {
    400: "the request was rejected: check GEMINI_MODEL (an invalid GEMINI_API_KEY is also "
         "reported as 400)",
    401: "check GEMINI_API_KEY",
    403: "check GEMINI_API_KEY, that the key's Google project is verified and may use "
         "the model, and the region",
    404: "check GEMINI_MODEL: the model was not found",
    429: "rate limit or quota exceeded: the queue retries the job later",
}


def _no_auth(request):
    """Stops requests from adding credentials from a netrc file."""
    return request


class _Reply:
    def __init__(self, status, retry_after, body):
        self.status, self.retry_after, self.body = status, retry_after, body


class GeminiReviewer:
    """Asks Gemini through generateContent, with one repair request for a reply
    that is not a valid review. Everything else raises ReviewError at once."""

    def __init__(self, api_key, *, model=DEFAULT_MODEL, base_url=API_URL):
        if not isinstance(api_key, str) or not _KEY.fullmatch(api_key):
            raise ReviewerConfigError(
                "GEMINI_API_KEY has characters that cannot be sent in a header "
                "(spaces, line breaks or non-ASCII text): check that it was copied whole")
        model = model.strip()
        if model.startswith("models/"):
            model = model[len("models/"):]
        if not _MODEL.fullmatch(model):
            raise ReviewerConfigError(
                "GEMINI_MODEL is not a model ID: it may hold letters, digits, dots, "
                "dashes and underscores, like gemini-3.8-flash")
        self._api_key = api_key
        self.model = model
        # One per request that is really open, so that abandoned ones count too.
        self._slots = threading.BoundedSemaphore(MAX_IN_FLIGHT)
        self._url = base_url.rstrip("/") + API_PATH.format(model=model)
        # The library's own log levels could show request details.
        for name in ("urllib3", "requests"):
            logging.getLogger(name).setLevel(logging.WARNING)

    def __repr__(self):
        return f"GeminiReviewer(model={self.model!r})"

    def review(self, diff_text, metadata):
        if not diff_text.strip():
            return _empty_diff_review(metadata, "gemini", self.model)

        deadline = metadata.deadline
        if deadline is None:
            deadline = base._now() + DEFAULT_BUDGET
        groups = group_files(split_files(diff_text))
        outcomes = self._review_groups(groups, metadata, deadline)
        return self._merge(groups, outcomes, metadata)

    def _review_groups(self, groups, metadata, deadline):
        """For each group its Review, or the ReviewError that stopped it."""
        waiting, done = queue.SimpleQueue(), queue.SimpleQueue()
        for index, files in enumerate(groups):
            waiting.put((index, "".join(files)))
        rate_limited = threading.Event()

        def work():
            while True:
                try:
                    index, text = waiting.get_nowait()
                except queue.Empty:
                    return
                try:
                    outcome = self._review_text(
                        text, metadata, deadline, rate_limited, partial=len(groups) > 1)
                except ReviewError as exc:
                    outcome = exc
                except BaseException as exc:
                    outcome = ReviewError(f"Gemini request failed: {type(exc).__name__}")
                done.put((index, outcome))

        for _ in range(min(MAX_IN_FLIGHT, len(groups))):
            # A copy each: the context carries the job's log fields to the thread.
            threading.Thread(
                target=contextvars.copy_context().run, args=(work,), daemon=True).start()

        outcomes = [None] * len(groups)
        for _ in groups:
            try:
                index, outcome = done.get(
                    timeout=max(0.0, deadline - base._now()) + _COLLECT_GRACE)
            except queue.Empty:
                break
            outcomes[index] = outcome
        late = ReviewError("Gemini did not finish within the time budget", reason="out of time")
        return [late if outcome is None else outcome for outcome in outcomes]

    def _review_text(self, diff_text, metadata, deadline, rate_limited, partial):
        """One group: a call, and a repair call if the reply is not a review."""
        parts = [{"text": text} for text in _describe(diff_text, metadata, partial)]
        problem = None
        for attempt in (1, 2):
            after = f" to repair an invalid reply ({problem})" if problem else ""
            no_time = ReviewError(
                f"not enough time left to call Gemini{after}", reason="out of time")
            # Waits only while earlier, abandoned requests hold every slot.
            if not self._slots.acquire(
                    timeout=max(0.0, deadline - base._now() - MIN_CALL_SECONDS)):
                raise no_time
            left = deadline - base._now()
            if rate_limited.is_set() or left < MIN_CALL_SECONDS:
                self._slots.release()
                if rate_limited.is_set():
                    raise ReviewError("not sent after a rate limit (HTTP 429)",
                                      reason="not sent after a rate limit, HTTP 429")
                raise no_time
            # A new single-turn request: the bad reply is not sent back.
            sent = parts + ([{"text": _repair_note(problem)}] if problem else [])
            try:
                data = self._call(self._request_body(sent), left)
            except ReviewError as exc:
                if exc.status == 429:
                    rate_limited.set()
                raise
            try:
                return self._parse(data, metadata)
            except InvalidReview as exc:
                problem = str(exc)
                log.warning("gemini reply is not a valid review",
                            extra={"call": attempt, "problem": problem,
                                   "finish_reason": _finish_reason(data)})
        raise ReviewError(f"Gemini returned an invalid review twice: {problem}",
                          reason="invalid reply")

    def _merge(self, groups, outcomes, metadata):
        """One review from the groups that succeeded. Raises if none did."""
        reviews = [item for item in outcomes if not isinstance(item, ReviewError)]
        errors = [item for item in outcomes if isinstance(item, ReviewError)]
        if not reviews:
            # A rate limit says more than the calls it stopped from being sent.
            first = next((error for error in errors if error.status == 429), errors[0])
            if len(groups) == 1:
                raise first
            raise ReviewError(f"all {len(groups)} calls failed, one of them: {first}")

        failed = tuple(
            (file_name(text.encode()) or "(a file with an unreadable name)", outcome.reason)
            for files, outcome in zip(groups, outcomes, strict=True)
            if isinstance(outcome, ReviewError)
            for text in files)
        if failed:
            log.warning("gemini review is partial",
                        extra={"calls": len(groups), "failed_calls": len(errors),
                               "failed_files": len(failed)})

        # The most severe first, so that the comment's size limit drops the least.
        findings, seen = [], set()
        for finding in sorted((f for review in reviews for f in review.findings),
                              key=lambda f: -SEVERITIES.index(f.severity)):
            key = (finding.file, finding.line, " ".join(finding.comment.split()).casefold())
            if key not in seen:
                seen.add(key)
                findings.append(asdict(finding))
        data = {"summary": _merge_summaries([r.summary for r in reviews], len(groups), failed),
                "truncated": metadata.truncated, "findings": findings}
        review = _build_review(data, metadata, "gemini", self.model)
        return replace(review, failed=failed)

    def _request_body(self, parts):
        config = {"maxOutputTokens": MAX_OUTPUT_TOKENS, "responseMimeType": "application/json"}
        if self.model.startswith("gemini-3"):
            config["thinkingConfig"] = {"thinkingLevel": THINKING_LEVEL}
        return {
            "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": config,
        }

    # The call

    def _call(self, body, seconds):
        """One request, abandoned if it takes longer than `seconds`, and the
        reply's decoded JSON. The library's timeouts bound each wait for the
        network, not the whole call, so it runs on its own thread. The caller
        holds a slot, which that thread gives back when the request has really
        ended."""
        results = queue.SimpleQueue()
        abandoned = threading.Event()

        def run():
            try:
                results.put((self._request(body, seconds, abandoned), None))
            except BaseException as exc:
                results.put((None, exc))
            finally:
                self._slots.release()

        # The context carries the job's log fields to the thread.
        threading.Thread(
            target=contextvars.copy_context().run, args=(run,), daemon=True).start()
        try:
            reply, error = results.get(timeout=seconds)
        except queue.Empty:
            abandoned.set()
            raise ReviewError(
                f"Gemini did not finish within the time budget ({seconds:.0f} seconds)",
                reason="out of time") from None
        if error is not None:
            if isinstance(error, ReviewError):
                raise error
            # Only the type: a library message could quote the request.
            raise ReviewError(f"Gemini request failed: {type(error).__name__}") from None
        if reply.status != 200:
            raise self._failure(reply)
        try:
            data = json.loads(reply.body)
        except (ValueError, RecursionError):
            data = None
        if not isinstance(data, dict):
            raise ReviewError("Gemini returned a reply that is not a JSON object")
        usage = data.get("usageMetadata")
        usage = usage if isinstance(usage, dict) else {}
        version = data.get("modelVersion")
        log.info("gemini replied", extra={
            "model": version if isinstance(version, str) and _VERSION.fullmatch(version)
            else self.model,
            "finish_reason": _finish_reason(data),
            "input_tokens": _count(usage.get("promptTokenCount")),
            "output_tokens": _count(usage.get("candidatesTokenCount")),
            "thought_tokens": _count(usage.get("thoughtsTokenCount"))})
        return data

    @metrics.external("gemini")
    def _request(self, body, seconds, abandoned):
        try:
            with requests.post(
                self._url,
                json=body,
                headers={"x-goog-api-key": self._api_key, "User-Agent": "reviewloop-worker"},
                auth=_no_auth,
                timeout=(min(CONNECT_TIMEOUT, seconds), seconds),
                # The key goes to the API URL and nowhere else.
                allow_redirects=False,
                stream=True,
            ) as response:
                status = response.status_code
                limit = MAX_RESPONSE_BYTES if status == 200 else MAX_ERROR_BYTES
                chunks, size = [], 0
                while True:
                    if abandoned.is_set():
                        raise ReviewError("the call was abandoned")
                    # read1 returns what has arrived, so a slow response cannot
                    # postpone the check above.
                    data = response.raw.read1(_CHUNK_BYTES, decode_content=True)
                    if not data:
                        break
                    size += len(data)
                    if size > limit:
                        if status == 200:
                            raise ReviewError("Gemini's reply is too large")
                        break  # an error body is read only for its first part
                    chunks.append(data)
                return _Reply(status, response.headers.get("retry-after"), b"".join(chunks))
        except (requests.RequestException, OSError, ValueError) as exc:
            raise ReviewError(f"Gemini request failed: {type(exc).__name__}") from None

    def _failure(self, reply):
        """The ReviewError for an HTTP status other than 200, with what the API's
        error format says in words that cannot hold the request."""
        status = reply.status
        words, delay = _error_details(reply.body)
        text = f"Gemini API returned HTTP {status}"
        if words:
            text += " " + " ".join(words)
        retry_after = reply.retry_after
        if retry_after is not None and not _RETRY_AFTER.fullmatch(retry_after):
            retry_after = "unreadable"
        if status == 429 or status >= 500:
            log.warning("gemini request failed", extra={
                "status": status, "retry_after": retry_after or "none",
                "retry_delay": delay or "none", "error_status": words[0] if words else "none"})
            text += f" (Retry-After: {retry_after or 'none'}"
            if delay:
                text += f", retry delay {delay}"
            text += ")"
        if status in _HINTS:
            text += f": {_HINTS[status]}"
        elif status >= 500:
            text += ": Gemini is unavailable or overloaded: the queue retries the job later"
        return ReviewError(text, reason=f"Gemini returned HTTP {status}", status=status)

    # The reply

    def _parse(self, data, metadata):
        feedback = data.get("promptFeedback")
        reason = feedback.get("blockReason") if isinstance(feedback, dict) else None
        if reason not in (None, "", "BLOCK_REASON_UNSPECIFIED"):
            raise ReviewError(
                f"Gemini blocked the diff and did not review it: {_word(reason, 'no reason')}",
                reason="Gemini did not finish: blocked")
        candidates = data.get("candidates")
        candidate = candidates[0] if isinstance(candidates, list) and candidates else None
        if not isinstance(candidate, dict):
            raise ReviewError("Gemini returned no answer and gave no block reason",
                              reason="Gemini did not finish: no answer")

        finish = candidate.get("finishReason")
        if finish == "MAX_TOKENS":
            # Thinking counts towards the limit, so the answer may be missing or short.
            raise InvalidReview("the reply was cut off at the length limit, so make it shorter: "
                                "write shorter comments and leave out the least important")
        if finish != "STOP":
            # SAFETY, RECITATION, BLOCKLIST, PROHIBITED_CONTENT, SPII, OTHER, ...
            raise ReviewError(
                f"Gemini stopped without finishing the review: {_word(finish, 'no finish reason')}",
                reason=f"Gemini did not finish: {_word(finish, 'no finish reason')}")

        content = candidate.get("content")
        parts = content.get("parts") if isinstance(content, dict) else None
        # Thought summaries, if any, are not part of the answer.
        text = "".join(
            part["text"] for part in parts or []
            if isinstance(part, dict) and isinstance(part.get("text"), str)
            and not part.get("thought")).strip()
        if not text:
            raise InvalidReview("the reply had no text")
        return _review_from_text(text, metadata, "gemini", self.model)


def group_files(files):
    """The file diffs in groups, one call each, keeping their order: at most
    MAX_GROUPS groups, and every file in exactly one."""
    limit = GROUP_BYTES
    while True:
        groups, size = [], 0
        for text in files:
            length = len(text.encode())
            if not groups or size + length > limit:
                groups.append([])
                size = 0
            groups[-1].append(text)
            size += length
        if len(groups) <= MAX_GROUPS:
            return groups
        limit += limit // 4


def _merge_summaries(summaries, calls, failed):
    """The groups' summaries within the schema's limit, each cut to an equal share."""
    if calls == 1:
        return summaries[0]
    head = ("Partial review: some files were not reviewed." if failed
            else f"Reviewed in {calls} separate parts.")
    share = (MAX_SUMMARY_LENGTH - len(head)) // len(summaries) - 1  # 1 for the line break
    lines = [head]
    for summary in summaries:
        line = " ".join(summary.split())
        lines.append(line if len(line) <= share else line[:share - 3].rstrip() + "...")
    return "\n".join(lines)


def _word(value, default):
    return value if isinstance(value, str) and _WORD.fullmatch(value) else default


def _finish_reason(data):
    candidates = data.get("candidates")
    first = candidates[0] if isinstance(candidates, list) and candidates else None
    return _word(first.get("finishReason") if isinstance(first, dict) else None, "none")


def _count(value):
    return value if type(value) is int else None


def _error_details(body):
    """([error status, reason], retry delay) from an error body, keeping only
    words of the API's own formats. Anything else is dropped."""
    try:
        error = json.loads(body).get("error")
    except (ValueError, RecursionError, AttributeError):
        return [], None
    if not isinstance(error, dict):
        return [], None
    words = []
    if _word(error.get("status"), None):
        words.append(error["status"])
    delay = None
    details = error.get("details")
    for item in details if isinstance(details, list) else []:
        if not isinstance(item, dict):
            continue
        if len(words) < 2 and _word(item.get("reason"), None):
            words.append(item["reason"])
        value = item.get("retryDelay")
        if delay is None and isinstance(value, str) and _RETRY_DELAY.fullmatch(value):
            delay = value
    return words, delay
