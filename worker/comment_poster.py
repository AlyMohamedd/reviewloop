"""Turn a review into one Markdown comment, then write it to the pull request or,
in dry run, log it. A pull request has one such comment: a later head commit
updates it in place (G-05).

Everything the reviewer wrote is untrusted. It is shown only inside code blocks
and code spans, where GitHub makes no mentions, links, issue references, images
or HTML.

Every failure raises CommentError and nothing is retried or waited for here: the
queue redelivers the job.

Every comment starts with a hidden marker line that names the pull request and
the head commit reviewed. Before the review the handler asks find_comment for the
comment this token's own account already has on the pull request. A job can run
twice (a lost reply, a lost acknowledgement), and a late job must not replace the
review of a newer head. See docs/PROGRESS.md (H-05, G-05) for what this does and
does not cover.
"""

import json
import logging
import os
import re
import textwrap
import time
import unicodedata
from dataclasses import dataclass

import requests
from urllib3.exceptions import HTTPError

import github_auth
import metrics
from diff_fetcher import API_URL, API_VERSION, bearer_auth, rate_limit_headers
from jobs import is_valid_repo, is_valid_sha

# The message of the dry-run log line, whose "body" field is the comment.
# M1-10's smoke test waits for it.
DRY_RUN_MESSAGE = "dry run: review comment not posted"

# GitHub refuses comments over 65536 characters. Counted here in bytes, which are
# never fewer than the characters, with some room to spare.
MAX_BODY_BYTES = 60_000
MAX_FILE_LENGTH = 300
_NOTE_BYTES = 200  # set aside for the note that findings were left out
# Of each list of files that were not reviewed.
MAX_LISTED_FILES = 30
MAX_LIST_BYTES = 8_000
_WRAP_WIDTH = 90

# Seconds. A review is done at most 40 seconds into a job, so these keep the
# writing of the comment and the acknowledgement inside the 60 second reclaim idle
# time.
CONNECT_TIMEOUT = 3
READ_TIMEOUT = 7
# For the writing as a whole: a PATCH answered 404 is followed by a POST, which
# gets only what the PATCH left, and is not started with less than MIN_POST_TIME.
WRITE_BUDGET = CONNECT_TIMEOUT + READ_TIMEOUT
MIN_POST_TIME = 4

# Finding the earlier comment. The lookup runs before the review, inside the job's
# 40 seconds (it only shortens the time the review has), so it adds nothing to the
# 50 seconds that end with the writing. It is not retried: a failure fails the job.
LOOKUP_BUDGET = 6  # seconds for all of its requests together, checked between reads
LOOKUP_CONNECT_TIMEOUT = 2
LOOKUP_READ_TIMEOUT = 3
PAGE_SIZE = 100  # GitHub's maximum
MAX_PAGES = 10  # up to 1000 comments; more fails the job rather than guess
MAX_PAGE_BYTES = 20 * 1024 * 1024
_CHUNK_BYTES = 64 * 1024

_NEXT_LINK = re.compile(r'<([^<>]*)>\s*;\s*rel="?next"?')
_BACKTICKS = re.compile(r"`+")
_REVIEWER_NAMES = {"claude": "Claude", "gemini": "Gemini"}
# The model ID is shown as plain text, so only the shape of an ID is.
_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._\-]{0,79}")

log = logging.getLogger("worker")


class CommentError(RuntimeError):
    """The comment was not posted, or may not have been. The job should be retried."""


class Unauthorized(CommentError):
    """GitHub answered 401: the token was refused, possibly because it expired."""

    unauthorized = True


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


def marker_for(job):
    """The hidden first line of every comment: an HTML comment, which GitHub keeps
    in the stored body and does not show. Built only from the job's fields after
    checking them, never from review text, and it cannot contain "-->"."""
    if not (isinstance(job.repo, str) and is_valid_repo(job.repo)):
        raise CommentError("invalid repository name")
    if type(job.pr_number) is not int or job.pr_number <= 0:
        raise CommentError("invalid pull request number")
    if not (isinstance(job.head_sha, str) and is_valid_sha(job.head_sha)):
        raise CommentError("invalid head commit")
    return (f"<!-- reviewloop:v1 repo={job.repo.lower()} pr={job.pr_number} "
            f"head={job.head_sha.lower()} -->")


def _byline(review):
    if review.reviewer == "stub":
        return ("Review by stub. **Stub review: no model was called** and the changes were "
                "not reviewed.")
    name = _REVIEWER_NAMES.get(review.reviewer, "an unknown reviewer")
    if _MODEL_ID.fullmatch(review.model):
        name += f" ({review.model})"
    return f"Review by {name}. It is automated, can be wrong and does not replace a human review."


def _file_list(entries, total):
    """A Markdown list of (name, note), capped in length. total counts all the
    files, named or not."""
    lines, size = [], 0
    for name, note in entries[:MAX_LISTED_FILES]:
        line = f"- {_code_span(name)}{note}"
        size += len(line.encode()) + 1
        if size > MAX_LIST_BYTES:
            break
        lines.append(line)
    if total > len(lines):
        lines.append(f"- and {total - len(lines)} more")
    return "\n".join(lines)


def format_comment(review, job=None):
    """The Markdown body of the summary comment, at most MAX_BODY_BYTES long.
    With a job, its marker is the first line."""
    parts = [] if job is None else [marker_for(job)]
    parts.append("## ReviewLoop review")
    if review.sample:
        parts.append("**Sample review:** this is about ReviewLoop's built-in sample diff, "
                     "not about this pull request.")
    parts.append(_byline(review))
    if review.truncated:
        parts.append("**Incomplete:** the diff was too large, so not all of it was reviewed.")
        total = max(review.omitted_files, len(review.omitted))
        if total:
            parts.append("Not reviewed, left out because of the size limit:")
            parts.append(_file_list([(name, "") for name in review.omitted], total))
        if review.unread:
            parts.append("Reading the diff stopped at its size limit, so there may be further "
                         "files that are not named or counted here.")
    if review.failed:
        parts.append("**Incomplete:** these files were not reviewed, because the call to the "
                     "model failed:")
        # The reasons are fixed words of the reviewer, never text from a reply.
        parts.append(_file_list([(name, f" ({why})") for name, why in review.failed],
                                len(review.failed)))
    parts.append(_code_block(review.summary))

    total = len(review.findings)
    if not total:
        if review.truncated or review.failed:
            parts.append("No findings in what was reviewed. The rest was not reviewed.")
        elif review.reviewer != "stub":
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


def publish_review(job, review, *, base_url=API_URL, comment_id=None, credentials=None):
    """Write the review to the pull request, over the comment comment_id if there
    is one, or only log it in dry run. Returns whether it was written.

    In app mode the job's installation token is already held by credentials when
    this runs (the lookup before the review fetched it), so no authentication
    request is made here. A 401 drops the token and fails the job: the retry gets
    a new one, and this stage's time is not extended."""
    body = format_comment(review, job)
    details = {"repo": job.repo, "pr_number": job.pr_number, "reviewer": review.reviewer,
               "findings": len(review.findings), "truncated": review.truncated,
               "sample": review.sample, "failed_files": len(review.failed)}
    if is_dry_run():
        log.info(DRY_RUN_MESSAGE, extra={**details, "body": body})
        return False
    # A live run never fetches the sample; this holds even if that changes.
    if review.sample:
        raise CommentError("refusing to post a review of the built-in sample diff")
    if credentials is None:
        credentials = github_auth.credentials(job)
    if not credentials.available:
        raise CommentError("GITHUB_TOKEN is not set, so the comment cannot be posted")
    token = credentials.token()
    if review.reviewer == "stub":
        log.warning("posting a stub review: no model was called", extra=details)
    try:
        done = write_comment(job.repo, job.pr_number, body, token, comment_id,
                             base_url=base_url)
    except Unauthorized:
        credentials.reject(token)
        raise
    # The body may quote the diff, so a live run does not log it.
    log.info(f"review comment {done}", extra=details)
    return True


def write_comment(repo, pr_number, body, token, comment_id, *, base_url=API_URL,
                  budget=WRITE_BUDGET, minimum=MIN_POST_TIME):
    """Update the comment comment_id, or create one if comment_id is None or the
    comment no longer exists. Returns "updated" or "posted".

    Only a 404 to the update leads to a new comment. After any other failure the
    old one may or may not have been changed, so the job fails and the retry
    looks again.
    """
    if comment_id is None:
        post_comment(repo, pr_number, body, token, base_url=base_url)
        return "posted"
    give_up_at = time.monotonic() + budget
    if update_comment(repo, comment_id, body, token, base_url=base_url):
        return "updated"
    log.warning("the earlier review comment is gone, so a new one is posted",
                extra={"repo": repo, "pr_number": pr_number, "comment_id": comment_id})
    left = give_up_at - time.monotonic()
    if left < minimum:
        # The retry finds no comment and posts one.
        raise CommentError("not enough time left to post a new comment")
    connect_timeout = min(CONNECT_TIMEOUT, left / 2)
    post_comment(repo, pr_number, body, token, base_url=base_url,
                 connect_timeout=connect_timeout,
                 read_timeout=min(READ_TIMEOUT, left - connect_timeout))
    return "posted"


def post_comment(repo, pr_number, body, token, *, base_url=API_URL,
                 connect_timeout=CONNECT_TIMEOUT, read_timeout=READ_TIMEOUT):
    """Create one comment on a pull request. Only HTTP 201 is success."""
    # Both end up in the URL.
    if not isinstance(repo, str) or not is_valid_repo(repo):
        raise CommentError("invalid repository name")
    if type(pr_number) is not int or pr_number <= 0:
        raise CommentError("invalid pull request number")
    # In GitHub's API, a comment on a pull request as a whole is an issue comment.
    _write(requests.post, f"{base_url}/repos/{repo}/issues/{pr_number}/comments", body, token,
           (connect_timeout, read_timeout), expected=201)


def update_comment(repo, comment_id, body, token, *, base_url=API_URL,
                   connect_timeout=CONNECT_TIMEOUT, read_timeout=READ_TIMEOUT):
    """Replace the body of a comment. Only HTTP 200 is success. Returns False if
    there is no such comment (404)."""
    if not isinstance(repo, str) or not is_valid_repo(repo):
        raise CommentError("invalid repository name")
    if type(comment_id) is not int or comment_id <= 0:
        raise CommentError("invalid comment id")
    return _write(requests.patch, f"{base_url}/repos/{repo}/issues/comments/{comment_id}", body,
                  token, (connect_timeout, read_timeout), expected=200, may_be_gone=True)


@metrics.external("github")
def _write(send, url, body, token, timeouts, *, expected, may_be_gone=False):
    try:
        auth = bearer_auth(token)
    except ValueError as exc:
        raise CommentError(str(exc)) from None

    try:
        with send(
            url,
            json={"body": body},
            headers={"Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": API_VERSION,
                     "User-Agent": "reviewloop-worker"},
            auth=auth,
            timeout=timeouts,
            # The token goes to the API URL above and nowhere else.
            allow_redirects=False,
            # The status says enough, so the response body is never read.
            stream=True,
        ) as response:
            if may_be_gone and response.status_code == 404:
                return False
            _check_response(response, expected)
            return True
    except (requests.RequestException, HTTPError, OSError) as exc:
        # Only the type: library messages are not guaranteed to be free of
        # request details.
        raise CommentError(f"GitHub request failed: {type(exc).__name__}") from None


def _check_response(response, expected):
    status = response.status_code
    if status == expected:
        return
    limits = rate_limit_headers(response)
    if limits is not None:
        log.warning("github rate limit reached", extra={"status": status, **limits})
        details = "".join(f" {name}={value}" for name, value in limits.items())
        raise RateLimited(f"GitHub rate limit reached: HTTP {status}{details}")
    if status == 401:
        raise Unauthorized("GitHub returned HTTP 401 to the comment (the token was refused)")
    raise CommentError(f"GitHub returned HTTP {status} to the comment")


# Finding an earlier comment

@dataclass(frozen=True)
class Earlier:
    """The review comment a pull request already has."""

    comment_id: int
    same_head: bool  # it is about the job's head commit: nothing is left to do
    stale: bool  # the job's head commit is no longer the pull request's


def find_comment(job, *, base_url=API_URL, token=None, credentials=None, budget=LOOKUP_BUDGET,
                 connect_timeout=LOOKUP_CONNECT_TIMEOUT,
                 read_timeout=LOOKUP_READ_TIMEOUT, max_pages=MAX_PAGES):
    """The comment this account already has on the job's pull request, as an
    Earlier, or None. In dry run nothing is requested.

    Of several (one per head commit, before G-05) it is the newest, the one with
    the highest ID. When it is about another head commit than the job's, GitHub is
    also asked for the current head: a job that is behind must not replace it.

    "This account" is, in app mode, the app's bot ("<slug>[bot]", the slug from
    GET /app): a comment counts only if its author has that login, so another
    bot's or a person's comment with the same marker is ignored. With a
    GITHUB_TOKEN it is the user GET /user reports for the token. If GitHub says
    that endpoint is not available to this kind of token (403 or 404) the account
    is unknown, so no comment can be called "ours": the check is off and None is
    returned, with a warning. Any other failure raises, and the caller must not
    write: the comment might exist.

    After a 401 in app mode the installation token is replaced once and the
    lookup is repeated, within the same budget.
    """
    if is_dry_run():
        return None
    if credentials is None:
        credentials = (github_auth.TokenCredentials(token) if token is not None
                       else github_auth.credentials(job))
    if not credentials.available:
        # Nothing to look up with. Posting fails for the same reason, after the
        # review, as before.
        return None
    give_up_at = time.monotonic() + budget

    def look(current_token):
        return _look(job, credentials, current_token, base_url, give_up_at, connect_timeout,
                     read_timeout, max_pages)

    return github_auth.with_refresh(credentials, look)


def _look(job, credentials, token, base_url, give_up_at, connect_timeout, read_timeout,
          max_pages):
    current = marker_for(job)
    # The marker of any head commit of this pull request, as a whole line.
    any_head = re.compile(re.escape(current.replace(job.head_sha.lower(), "HEAD"))
                          .replace("HEAD", "([0-9a-f]{40})"))
    try:
        auth = bearer_auth(token)
    except ValueError as exc:
        raise CommentError(str(exc)) from None
    get = _Getter(auth, give_up_at, connect_timeout, read_timeout)

    if credentials.is_app:
        owner = credentials.bot_login()
    else:
        owner = _token_owner(get, base_url)
    if owner is None:
        log.warning(
            "duplicate check is off: GitHub does not tell this token's account, so an "
            "earlier comment cannot be recognised as ours",
            extra={"repo": job.repo, "pr_number": job.pr_number})
        return None

    first = f"{base_url}/repos/{job.repo}/issues/{job.pr_number}/comments"
    url = f"{first}?per_page={PAGE_SIZE}"
    newest = None  # (comment ID, head commit)
    for _ in range(max_pages):
        comments, url = _comments_page(get, url, first)
        for item in comments:
            head = _our_head(item, owner, any_head)
            if head and (newest is None or item["id"] > newest[0]):
                newest = (item["id"], head)
        if url is None:
            break
    else:
        raise CommentError(
            f"more than {max_pages} pages of comments: cannot tell whether the review was posted")
    if newest is None:
        return None
    comment_id, head = newest
    same_head = head == job.head_sha.lower()
    stale = not same_head and _current_head(get, base_url, job) != job.head_sha.lower()
    return Earlier(comment_id, same_head, stale)


class _Getter:
    """GET with the lookup's limits: no redirects, no netrc, and a deadline."""

    def __init__(self, auth, give_up_at, connect_timeout, read_timeout):
        self.auth, self.give_up_at = auth, give_up_at
        self.timeouts = (connect_timeout, read_timeout)

    @metrics.external("github")
    def __call__(self, url):
        """(status, link header, body). The body is read only for a 200. A rate
        limit, or any failure to talk to GitHub, raises."""
        self._check_time()
        try:
            with requests.get(
                url,
                headers={"Accept": "application/vnd.github+json",
                         "X-GitHub-Api-Version": API_VERSION,
                         "User-Agent": "reviewloop-worker"},
                auth=self.auth,
                timeout=self.timeouts,
                # The token goes to the API URL and nowhere else.
                allow_redirects=False,
                stream=True,
            ) as response:
                status = response.status_code
                if status == 401:
                    raise Unauthorized("GitHub returned HTTP 401 (the token was refused)")
                if status != 200:
                    limits = rate_limit_headers(response)
                    if limits is not None:
                        log.warning("github rate limit reached",
                                    extra={"status": status, **limits})
                        details = "".join(f" {name}={value}" for name, value in limits.items())
                        raise RateLimited(f"GitHub rate limit reached: HTTP {status}{details}")
                    return status, "", b""
                body, size = [], 0
                while True:
                    self._check_time()
                    # read1 returns what has arrived, so a slow response cannot
                    # postpone the deadline check.
                    data = response.raw.read1(_CHUNK_BYTES, decode_content=True)
                    if not data:
                        return status, response.headers.get("link", ""), b"".join(body)
                    size += len(data)
                    if size > MAX_PAGE_BYTES:
                        raise CommentError("GitHub's list of comments is too large")
                    body.append(data)
        except (requests.RequestException, HTTPError, OSError) as exc:
            raise CommentError(f"GitHub request failed: {type(exc).__name__}") from None

    def _check_time(self):
        if time.monotonic() > self.give_up_at:
            raise CommentError("the lookup of earlier comments took too long: out of time")


def _decode(body, what):
    try:
        return json.loads(body)
    except (ValueError, RecursionError):
        raise CommentError(f"GitHub's answer to the {what} is not JSON") from None


def _token_owner(get, base_url):
    """The numeric id of the token's account, or None if GitHub does not offer it."""
    status, _, body = get(f"{base_url}/user")
    if status in (403, 404):
        return None
    if status != 200:
        raise CommentError(f"GitHub returned HTTP {status} to the request for the account")
    user = _decode(body, "request for the account")
    owner = user.get("id") if isinstance(user, dict) else None
    if type(owner) is not int or owner <= 0:
        raise CommentError("GitHub's answer about the token's account is not usable")
    return owner


def _comments_page(get, url, first):
    """(the comments on a page, the URL of the next page or None)."""
    status, link, body = get(url)
    if status != 200:
        raise CommentError(f"GitHub returned HTTP {status} to the request for the comments")
    comments = _decode(body, "request for the comments")
    if not isinstance(comments, list):
        raise CommentError("GitHub's list of comments is not a list")
    match = _NEXT_LINK.search(link)
    if match is None:
        return comments, None
    # The token is only ever sent to this pull request's own comments.
    following = match.group(1)
    if not following.startswith(first + "?"):
        raise CommentError("GitHub's list of comments links to an unexpected place")
    return comments, following


def _current_head(get, base_url, job):
    """The head commit the pull request has now, in lower case."""
    what = "request for the pull request"
    status, _, body = get(f"{base_url}/repos/{job.repo}/pulls/{job.pr_number}")
    if status != 200:
        raise CommentError(f"GitHub returned HTTP {status} to the {what}")
    pull = _decode(body, what)
    head = pull.get("head") if isinstance(pull, dict) else None
    sha = head.get("sha") if isinstance(head, dict) else None
    if not (isinstance(sha, str) and is_valid_sha(sha)):
        raise CommentError("GitHub's answer about the pull request is not usable")
    return sha.lower()


def _our_head(item, owner, any_head):
    """The head commit a listed comment is about, if it is by our account (owner:
    a numeric user id, or the app's bot login) and starts with the marker of this
    pull request. Otherwise None."""
    if not isinstance(item, dict):
        return None
    user, body, number = item.get("user"), item.get("body"), item.get("id")
    if not isinstance(user, dict):
        return None
    if isinstance(owner, str):
        login = user.get("login")
        if not isinstance(login, str) or login.lower() != owner.lower():
            return None
    elif type(user.get("id")) is not int or user["id"] != owner:
        return None
    if not isinstance(body, str) or type(number) is not int:
        return None
    # Only the first line counts. Review text is never there and a quote ("> ...")
    # does not match. GitHub may store line breaks as CRLF, and a byte order mark
    # or blank lines may precede it.
    first_line = body.lstrip("﻿ \t\r\n").split("\n", 1)[0].strip()
    found = any_head.fullmatch(first_line)
    return found[1] if found else None
