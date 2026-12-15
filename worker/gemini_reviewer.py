"""The Gemini reviewer: asks Google's Gemini API (generateContent) for a review.

It shares the schema, the prompt, the parsing and the repair rule with the Claude
reviewer in reviewer.py. As there, the diff and the model's reply are untrusted:
neither is logged or put in an error message, and a reply counts only if it
passes the schema.

The API key goes in the x-goog-api-key header, never in the URL. It is checked
when the reviewer is built, so that no library error can echo it, and no error
here mentions anything but the type of a failure, a status and a few words that
the API's own error format allows.

The worker never sleeps or retries inside a job. A rate limit, an overload or a
network error fails the job at once, and the queue's own retry delay applies.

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

import requests

import reviewer as base
from reviewer import (
    DEFAULT_BUDGET, MIN_CALL_SECONDS, SYSTEM_PROMPT, InvalidReview, ReviewError,
    ReviewerConfigError, _describe, _empty_diff_review, _repair_note, _review_from_text)

# The stable Flash model named by the models page when this was written. The
# environment variable GEMINI_MODEL overrides it.
DEFAULT_MODEL = "gemini-3.8-flash"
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
        self._url = base_url.rstrip("/") + API_PATH.format(model=model)
        # The library's own log levels could show request details.
        for name in ("urllib3", "requests"):
            logging.getLogger(name).setLevel(logging.WARNING)

    def __repr__(self):
        return f"GeminiReviewer(model={self.model!r})"

    def review(self, diff_text, metadata):
        if not diff_text.strip():
            return _empty_diff_review(metadata, "gemini")

        deadline = metadata.deadline
        if deadline is None:
            deadline = base._now() + DEFAULT_BUDGET
        parts = [{"text": text} for text in _describe(diff_text, metadata)]
        problem = None
        for attempt in (1, 2):
            left = deadline - base._now()
            if left < MIN_CALL_SECONDS:
                after = f" to repair an invalid reply ({problem})" if problem else ""
                raise ReviewError(f"not enough time left to call Gemini{after}")
            # A new single-turn request: the bad reply is not sent back.
            sent = parts + ([{"text": _repair_note(problem)}] if problem else [])
            data = self._call(self._request_body(sent), left)
            try:
                return self._parse(data, metadata)
            except InvalidReview as exc:
                problem = str(exc)
                log.warning("gemini reply is not a valid review",
                            extra={"call": attempt, "problem": problem,
                                   "finish_reason": _finish_reason(data)})
        raise ReviewError(f"Gemini returned an invalid review twice: {problem}")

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
        network, not the whole call, so it runs on its own thread."""
        results = queue.SimpleQueue()
        abandoned = threading.Event()

        def run():
            try:
                results.put((self._request(body, seconds, abandoned), None))
            except BaseException as exc:
                results.put((None, exc))

        # The context carries the job's log fields to the thread.
        threading.Thread(
            target=contextvars.copy_context().run, args=(run,), daemon=True).start()
        try:
            reply, error = results.get(timeout=seconds)
        except queue.Empty:
            abandoned.set()
            raise ReviewError(
                f"Gemini did not finish within the time budget ({seconds:.0f} seconds)"
            ) from None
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
        return ReviewError(text)

    # The reply

    def _parse(self, data, metadata):
        feedback = data.get("promptFeedback")
        reason = feedback.get("blockReason") if isinstance(feedback, dict) else None
        if reason not in (None, "", "BLOCK_REASON_UNSPECIFIED"):
            raise ReviewError(
                f"Gemini blocked the diff and did not review it: {_word(reason, 'no reason')}")
        candidates = data.get("candidates")
        candidate = candidates[0] if isinstance(candidates, list) and candidates else None
        if not isinstance(candidate, dict):
            raise ReviewError("Gemini returned no answer and gave no block reason")

        finish = candidate.get("finishReason")
        if finish == "MAX_TOKENS":
            # Thinking counts towards the limit, so the answer may be missing or short.
            raise InvalidReview("the reply was cut off at the length limit, so make it shorter")
        if finish != "STOP":
            # SAFETY, RECITATION, BLOCKLIST, PROHIBITED_CONTENT, SPII, OTHER, ...
            raise ReviewError(
                f"Gemini stopped without finishing the review: {_word(finish, 'no finish reason')}")

        content = candidate.get("content")
        parts = content.get("parts") if isinstance(content, dict) else None
        # Thought summaries, if any, are not part of the answer.
        text = "".join(
            part["text"] for part in parts or []
            if isinstance(part, dict) and isinstance(part.get("text"), str)
            and not part.get("thought")).strip()
        if not text:
            raise InvalidReview("the reply had no text")
        return _review_from_text(text, metadata, "gemini")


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
