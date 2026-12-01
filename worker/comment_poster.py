"""Turn a review into one Markdown comment, then post it or, in dry run, log it.

Everything the reviewer wrote is untrusted. It is shown only inside code blocks
and code spans, where GitHub makes no mentions, links, issue references, images
or HTML.

Every failure raises CommentError and nothing is retried or waited for here: the
queue redelivers the job.
"""

import logging
import os
import re
import textwrap
import unicodedata

import requests
from urllib3.exceptions import HTTPError

from diff_fetcher import API_URL, API_VERSION, bearer_auth, rate_limit_headers
from jobs import is_valid_repo

# The message of the dry-run log line, whose "body" field is the comment.
# M1-10's smoke test waits for it.
DRY_RUN_MESSAGE = "dry run: review comment not posted"

# GitHub refuses comments over 65536 characters. Counted here in bytes, which are
# never fewer than the characters, with some room to spare.
MAX_BODY_BYTES = 60_000
MAX_FILE_LENGTH = 300
_NOTE_BYTES = 200  # set aside for the note that findings were left out
_WRAP_WIDTH = 90

# Seconds. A review is done at most 45 seconds into a job, so these keep the POST
# and the acknowledgement inside the 60 second reclaim idle time.
CONNECT_TIMEOUT = 3
READ_TIMEOUT = 7

_BACKTICKS = re.compile(r"`+")

log = logging.getLogger("worker")


class CommentError(RuntimeError):
    """The comment was not posted, or may not have been. The job should be retried."""


class RateLimited(CommentError):
    """GitHub refused the request because of a rate limit."""


def is_dry_run():
    """Only REVIEW_DRY_RUN "false" turns dry run off, so a typo cannot post."""
    return os.environ.get("REVIEW_DRY_RUN", "").strip().lower() != "false"


def _clean(text):
    """Drop control characters, invisible formatting such as text direction
    overrides, and lone surrogates. Newlines and tabs stay."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return "".join(
        char for char in text
        if char in "\n\t" or unicodedata.category(char) not in ("Cc", "Cf", "Cs"))


def _longest_backticks(text):
    return max((len(run) for run in _BACKTICKS.findall(text)), default=0)


def _code_block(text):
    # Wrapped here because GitHub does not wrap code blocks.
    lines = []
    for line in _clean(text).split("\n"):
        lines += textwrap.wrap(line, _WRAP_WIDTH, break_on_hyphens=False) or [""]
    content = "\n".join(lines)
    # Only a fence at least as long as the opening one ends a block.
    fence = "`" * max(3, _longest_backticks(content) + 1)
    return f"{fence}text\n{content}\n{fence}"


def _code_span(text):
    # On one line: a blank line would end the span.
    text = " ".join(_clean(text).split())
    if len(text) > MAX_FILE_LENGTH:
        text = "..." + text[-MAX_FILE_LENGTH:]
    # A span ends only at a run of exactly as many backticks as opened it.
    fence = "`" * (_longest_backticks(text) + 1)
    if not text or text.startswith("`") or text.endswith("`"):
        text = f" {text} "
    return f"{fence}{text}{fence}"


def format_comment(review):
    """The Markdown body of the summary comment, at most MAX_BODY_BYTES long."""
    parts = ["## ReviewLoop review"]
    if review.sample:
        parts.append("**Sample review:** this is about ReviewLoop's built-in sample diff, "
                     "not about this pull request.")
    if review.reviewer == "stub":
        parts.append("**Stub review: no model was called** and the changes were not reviewed.")
    else:
        parts.append("Review by Claude. It is automated, can be wrong and does not replace "
                     "a human review.")
    if review.truncated:
        parts.append("**Incomplete:** the diff was too large, so not all of it was reviewed.")
    parts.append(_code_block(review.summary))

    total = len(review.findings)
    if not total:
        if review.reviewer != "stub":
            parts.append("No findings.")
        return "\n\n".join(parts) + "\n"

    parts.append(f"### Findings ({total})")
    size = len("\n\n".join(parts).encode()) + _NOTE_BYTES
    for number, finding in enumerate(review.findings, start=1):
        entry = (f"**{number}. {finding.severity}** in {_code_span(finding.file)}, "
                 f"line {finding.line}\n\n{_code_block(finding.comment)}")
        size += len(entry.encode()) + 2
        if size > MAX_BODY_BYTES:
            parts.append(f"{total - number + 1} more findings were left out to fit "
                         "GitHub's comment size limit.")
            break
        parts.append(entry)
    return "\n\n".join(parts) + "\n"


def publish_review(job, review, *, base_url=API_URL):
    """Post the review on the pull request, or only log it in dry run."""
    body = format_comment(review)
    details = {"repo": job.repo, "pr_number": job.pr_number, "reviewer": review.reviewer,
               "findings": len(review.findings), "truncated": review.truncated,
               "sample": review.sample}
    if is_dry_run():
        log.info(DRY_RUN_MESSAGE, extra={**details, "body": body})
        return
    # A live run never fetches the sample; this holds even if that changes.
    if review.sample:
        raise CommentError("refusing to post a review of the built-in sample diff")
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        raise CommentError("GITHUB_TOKEN is not set, so the comment cannot be posted")
    if review.reviewer == "stub":
        log.warning("posting a stub review: no model was called", extra=details)
    post_comment(job.repo, job.pr_number, body, token, base_url=base_url)
    # The body may quote the diff, so a live run does not log it.
    log.info("review comment posted", extra=details)


def post_comment(repo, pr_number, body, token, *, base_url=API_URL,
                 connect_timeout=CONNECT_TIMEOUT, read_timeout=READ_TIMEOUT):
    """Create one comment on a pull request. Only HTTP 201 is success."""
    # Both end up in the URL.
    if not isinstance(repo, str) or not is_valid_repo(repo):
        raise CommentError("invalid repository name")
    if type(pr_number) is not int or pr_number <= 0:
        raise CommentError("invalid pull request number")
    try:
        auth = bearer_auth(token)
    except ValueError as exc:
        raise CommentError(str(exc)) from None

    try:
        # In GitHub's API, a comment on a pull request as a whole is an issue comment.
        with requests.post(
            f"{base_url}/repos/{repo}/issues/{pr_number}/comments",
            json={"body": body},
            headers={"Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": API_VERSION,
                     "User-Agent": "reviewloop-worker"},
            auth=auth,
            timeout=(connect_timeout, read_timeout),
            # The token goes to the API URL above and nowhere else.
            allow_redirects=False,
            # The status says enough, so the response body is never read.
            stream=True,
        ) as response:
            _check_response(response)
    except (requests.RequestException, HTTPError, OSError) as exc:
        # Only the type: library messages are not guaranteed to be free of
        # request details.
        raise CommentError(f"GitHub request failed: {type(exc).__name__}") from None


def _check_response(response):
    status = response.status_code
    if status == 201:
        return
    limits = rate_limit_headers(response)
    if limits is not None:
        log.warning("github rate limit reached", extra={"status": status, **limits})
        details = "".join(f" {name}={value}" for name, value in limits.items())
        raise RateLimited(f"GitHub rate limit reached: HTTP {status}{details}")
    raise CommentError(f"GitHub returned HTTP {status} to the comment")
