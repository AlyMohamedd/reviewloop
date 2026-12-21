"""Fetch a pull-request diff from the GitHub REST API, capped by whole files.

The response is read as a stream. A file goes into the result if it still fits
within the cap, in the order GitHub sends them; a file that does not fit is left
out and later, smaller files are still considered. The diff held in memory is
bounded by the cap, and reading by MAX_READ_BYTES and DEADLINE.

Every failure raises DiffFetchError and nothing is retried or waited for here:
the queue redelivers the job.
"""

import logging
import re
import time
from dataclasses import dataclass

import requests
from urllib3.exceptions import HTTPError

import metrics
from jobs import is_valid_repo

API_URL = "https://api.github.com"
DIFF_MEDIA_TYPE = "application/vnd.github.diff"
API_VERSION = "2022-11-28"

MAX_DIFF_BYTES = 200 * 1024
MAX_READ_BYTES = 10 * 1024 * 1024  # the rest of a larger response is not read

# Seconds. The timeouts bound each wait for the network, and DEADLINE the whole
# fetch, checked between reads. Together they keep a job well inside the 60
# second reclaim idle time.
CONNECT_TIMEOUT = 5
READ_TIMEOUT = 10
DEADLINE = 20

# Of files that are left out, this many are named; the rest are only counted.
MAX_OMITTED_NAMES = 200
_HEADER_BYTES = 16 * 1024  # of each file, enough to hold the lines that name it

_CHUNK_BYTES = 64 * 1024
_FILE_START = b"diff --git "
# Inside a file, every line of a diff starts with another character.
_BOUNDARY = b"\n" + _FILE_START
_TOKEN = re.compile(r"[\x21-\x7e]*")  # printable ASCII, no spaces
_RATE_LIMIT_HEADERS = {
    "retry_after": "retry-after",
    "ratelimit_remaining": "x-ratelimit-remaining",
    "ratelimit_reset": "x-ratelimit-reset",
}

log = logging.getLogger("worker")


class DiffFetchError(RuntimeError):
    """The diff could not be fetched. The job should be retried."""


class Unauthorized(DiffFetchError):
    """GitHub answered 401: the token was refused, possibly because it expired."""

    unauthorized = True


class RateLimited(DiffFetchError):
    """GitHub refused the request because of a rate limit."""


@dataclass(frozen=True)
class Diff:
    text: str
    truncated: bool  # some of the pull request's diff is missing from text
    files: int  # files in text
    omitted_files: int  # a lower bound if reading stopped at the read limit
    sample: bool = False  # the built-in sample, not the pull request
    omitted_names: tuple = ()  # of the files left out, at most MAX_OMITTED_NAMES
    unread: bool = False  # reading stopped, so there may be files not even counted


class _WholeFiles:
    """Collects whole files from a streamed diff while they fit within the cap."""

    def __init__(self, cap):
        self.cap = cap
        self.kept = bytearray()
        self.files = 0
        self.omitted = 0
        self.omitted_names = []
        self._head = bytearray()  # the start of the current file, kept or not
        self._pending = bytearray()  # not yet assigned to a file
        self._file = bytearray()  # the current file, while it still fits
        self._size = 0  # of the current file, whether or not it fits
        self._started = False

    def feed(self, data):
        self._pending += data
        if not self._started:
            if len(self._pending) < len(_FILE_START):
                return
            self._check_start()
        while (found := self._pending.find(_BOUNDARY)) >= 0:
            self._add(found + 1)
            self._end_file()
        # The last bytes may be the beginning of a boundary.
        self._add(len(self._pending) - len(_BOUNDARY) + 1)

    def finish(self, complete):
        """End of input. If the input is incomplete, so is the last file."""
        if self._pending and not self._started:
            self._check_start()
        self._add(len(self._pending))
        if not complete:
            self._omit()
        elif self._size:
            self._end_file()

    def _check_start(self):
        if not self._pending.startswith(_FILE_START):
            raise DiffFetchError("GitHub response is not a diff")
        self._started = True

    def _fits(self):
        return len(self.kept) + self._size <= self.cap

    def _add(self, count):
        """Move the first count pending bytes to the current file."""
        if count <= 0:
            return
        self._head += self._pending[:min(count, max(0, _HEADER_BYTES - len(self._head)))]
        self._size += count
        if self._fits():
            self._file += self._pending[:count]
        else:
            self._file.clear()
        del self._pending[:count]

    def _end_file(self):
        if self._fits():
            self.kept += self._file
            self.files += 1
        else:
            self._omit()
        self._file.clear()
        self._head.clear()
        self._size = 0

    def _omit(self):
        self.omitted += 1
        if len(self.omitted_names) < MAX_OMITTED_NAMES:
            name = file_name(bytes(self._head))
            if name:
                self.omitted_names.append(name)


def split_files(text):
    """The diff of each file in a diff, in order."""
    return [part for part in re.split(r"(?m)^(?=diff --git )", text) if part]


# How git writes a path with unusual characters: in double quotes, like a C string.
_QUOTED = re.compile(rb'"((?:[^"\\]|\\.)*)"')
_ESCAPE = re.compile(rb"\\([0-7]{3}|.)")
_ESCAPES = {b"a": b"\a", b"b": b"\b", b"f": b"\f", b"n": b"\n", b"r": b"\r", b"t": b"\t",
            b"v": b"\v"}


def _unquote(match):
    code = match[1]
    if len(code) == 3:
        return bytes([int(code, 8) & 0xFF])
    return _ESCAPES.get(code, code)


def _path(raw, prefix=b""):
    """A path as one header line gives it, or None for /dev/null."""
    quoted = _QUOTED.match(raw)
    if quoted:
        raw = _ESCAPE.sub(_unquote, quoted[1])
    else:
        raw = raw.split(b"\t")[0]  # git ends a path that has spaces with a tab
    if raw == b"/dev/null":
        return None
    return raw.removeprefix(prefix).decode("utf-8", errors="replace") or None


def _new_path_of_git_line(rest):
    """The second path of "diff --git <old> <new>"."""
    if rest.startswith(b'"'):
        first = _QUOTED.match(rest)
        return _path(rest[first.end() + 1:], b"b/") if first else None
    if rest.endswith(b'"'):
        return _path(rest[rest.find(b' "') + 1:], b"b/")
    # Unquoted paths may hold spaces. Unless renamed, both are the same.
    same = rest[2:2 + (len(rest) - 5) // 2]
    if rest == b"a/" + same + b" b/" + same:
        return _path(same)
    _, found, new = rest.rpartition(b" b/")
    return _path(new) if found else None


def file_name(header):
    """The path, in the new version, of the file whose diff starts with these
    bytes, or None if it cannot be told."""
    lines = header.split(b"\n")[:-1]  # the last piece is empty or cut off
    if not lines or not lines[0].startswith(_FILE_START):
        return None
    found = {}
    for line in lines[1:]:
        # What follows is the file's content, which may look like anything.
        if line.startswith((b"@@", b"GIT binary patch", b"Binary files ")):
            break
        for start, prefix in ((b"rename to ", b""), (b"copy to ", b""),
                              (b"+++ ", b"b/"), (b"--- ", b"a/")):
            if line.startswith(start):
                found[start] = _path(line[len(start):], prefix)
    return (found.get(b"rename to ") or found.get(b"copy to ") or found.get(b"+++ ")
            or found.get(b"--- ") or _new_path_of_git_line(lines[0][len(_FILE_START):]))


def bearer_auth(token):
    """The `auth` argument of a GitHub request. An empty token sends no
    credentials. Raises ValueError, without the value, for an impossible token."""
    token = token.strip()
    # Checked here because the HTTP library's error would quote the value.
    if not _TOKEN.fullmatch(token):
        raise ValueError("GITHUB_TOKEN contains characters that a token cannot have")

    def authorize(request):
        # Passed as `auth` even without a token, so that requests never takes
        # credentials from a netrc file.
        if token:
            request.headers["Authorization"] = f"Bearer {token}"
        return request

    return authorize


def rate_limit_headers(response):
    """The rate-limit headers of a response that refuses a request because of a
    rate limit, or None for any other response."""
    limits = {name: response.headers[header][:40]
              for name, header in _RATE_LIMIT_HEADERS.items() if header in response.headers}
    status = response.status_code
    if status == 429 or (status == 403 and (
            "retry_after" in limits or limits.get("ratelimit_remaining") == "0")):
        return limits
    return None


@metrics.external("github")
def fetch_diff(repo, pr_number, token, *, base_url=API_URL, cap=MAX_DIFF_BYTES,
               max_read=MAX_READ_BYTES, connect_timeout=CONNECT_TIMEOUT,
               read_timeout=READ_TIMEOUT, deadline=DEADLINE):
    """The current diff of a pull request. An empty token sends no credentials."""
    # Both end up in the URL.
    if not isinstance(repo, str) or not is_valid_repo(repo):
        raise DiffFetchError("invalid repository name")
    if type(pr_number) is not int or pr_number <= 0:
        raise DiffFetchError("invalid pull request number")
    try:
        auth = bearer_auth(token)
    except ValueError as exc:
        raise DiffFetchError(str(exc)) from None

    give_up_at = time.monotonic() + deadline
    try:
        with requests.get(
            f"{base_url}/repos/{repo}/pulls/{pr_number}",
            headers={"Accept": DIFF_MEDIA_TYPE, "X-GitHub-Api-Version": API_VERSION,
                     "User-Agent": "reviewloop-worker"},
            auth=auth,
            timeout=(connect_timeout, read_timeout),
            # The token goes to the API URL above and nowhere else.
            allow_redirects=False,
            stream=True,
        ) as response:
            _check_response(response)
            collector = _WholeFiles(cap)
            complete = _read(response, collector, max_read, give_up_at, deadline)
    except (requests.RequestException, HTTPError, OSError) as exc:
        # Only the type: library messages are not guaranteed to be free of
        # request details.
        raise DiffFetchError(f"GitHub request failed: {type(exc).__name__}") from None

    collector.finish(complete)
    return Diff(
        text=collector.kept.decode("utf-8", errors="replace"),
        truncated=collector.omitted > 0,
        files=collector.files,
        omitted_files=collector.omitted,
        omitted_names=tuple(collector.omitted_names),
        unread=not complete,
    )


def _check_response(response):
    """Raise unless the response is a successful diff."""
    status = response.status_code
    if status != 200:
        limits = rate_limit_headers(response)
        if limits is not None:
            log.warning("github rate limit reached", extra={"status": status, **limits})
            details = "".join(f" {name}={value}" for name, value in limits.items())
            raise RateLimited(f"GitHub rate limit reached: HTTP {status}{details}")
        if status == 401:
            raise Unauthorized("GitHub returned HTTP 401 (the token was refused)")
        hint = ""
        if status == 404:
            hint = " (no such pull request, or no access to it)"
        elif status == 406:
            hint = " (the diff may be too large for GitHub to serve)"
        raise DiffFetchError(f"GitHub returned HTTP {status}{hint}")
    content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type != DIFF_MEDIA_TYPE:
        raise DiffFetchError("GitHub response is not a diff: unexpected content type")


def _read(response, collector, max_read, give_up_at, deadline):
    """Feed the body to the collector. Reports whether all of it was read."""
    received = 0
    while True:
        if time.monotonic() > give_up_at:
            raise DiffFetchError(f"GitHub response took longer than {deadline} seconds")
        # read1 returns what has arrived instead of waiting for a full chunk, so
        # that a slow response cannot postpone the deadline check.
        data = response.raw.read1(_CHUNK_BYTES, decode_content=True)
        if not data:
            return True
        collector.feed(data)
        received += len(data)
        if received > max_read:
            return False
