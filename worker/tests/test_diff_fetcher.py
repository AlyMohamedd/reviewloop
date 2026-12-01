"""The diff fetcher against a mock GitHub API. No Redis needed."""

import gzip
import logging
import socket
import time

import pytest

from consumer import CLAIM_IDLE_MS
from diff_fetcher import (API_URL, CONNECT_TIMEOUT, DEADLINE, MAX_DIFF_BYTES, READ_TIMEOUT,
                          DiffFetchError, RateLimited, _WholeFiles, fetch_diff)
from logs import error_text
from mock_github import MockGitHub, Reply

TOKEN = "an-unusual-test-token-value"


def file_diff(name, size=None):
    """The diff of one file; padded to exactly `size` bytes if given."""
    head = (f"diff --git a/{name} b/{name}\n--- a/{name}\n+++ b/{name}\n"
            "@@ -0,0 +1 @@\n+").encode()
    if size is None:
        return head + b"hello\n"
    assert size > len(head)
    return head + b"x" * (size - len(head) - 1) + b"\n"


def fetch(github, **kwargs):
    kwargs.setdefault("token", TOKEN)
    return fetch_diff("octo-org/example", 42, base_url=github.url, **kwargs)


def test_the_cap_is_200_kb_and_the_api_is_github():
    assert MAX_DIFF_BYTES == 200 * 1024
    assert API_URL == "https://api.github.com"


@pytest.mark.parametrize("chunked", [False, True])
def test_fetches_a_normal_diff(github, chunked):
    body = file_diff("a.py") + file_diff("dir/b.py")
    github.reply = Reply(body=body, chunked=chunked)

    diff = fetch(github)

    assert diff.text == body.decode()
    assert (diff.truncated, diff.files, diff.omitted_files, diff.sample) == (False, 2, 0, False)
    [(path, headers)] = github.requests
    assert path == "/repos/octo-org/example/pulls/42"
    assert headers["accept"] == "application/vnd.github.diff"
    assert headers["authorization"] == f"Bearer {TOKEN}"
    assert headers["x-github-api-version"] == "2022-11-28"
    assert headers["user-agent"] == "reviewloop-worker"


@pytest.mark.parametrize("chunked", [False, True])
def test_decompresses_a_gzip_response(github, chunked):
    body = file_diff("a.py", 150_000) + file_diff("b.py")
    github.reply = Reply(body=gzip.compress(body), headers={"Content-Encoding": "gzip"},
                         chunked=chunked)

    assert fetch(github).text == body.decode()


def test_an_empty_diff_is_not_truncated(github):
    diff = fetch(github)
    assert (diff.text, diff.truncated, diff.files) == ("", False, 0)


def test_invalid_utf8_is_replaced(github):
    github.reply = Reply(body=file_diff("a.py") + b"+caf\xe9\n")
    assert "caf�" in fetch(github).text


def test_diff_text_inside_a_file_does_not_split_it(github):
    body = file_diff("a.md") + b"+diff --git a/x b/x\n diff --git a/y b/y\n"
    github.reply = Reply(body=body)
    assert fetch(github).files == 1


def test_a_diff_exactly_at_the_cap_is_kept_whole(github):
    body = file_diff("a", 100_000) + file_diff("b", MAX_DIFF_BYTES - 100_000)
    github.reply = Reply(body=body)

    diff = fetch(github)

    assert (diff.text.encode(), diff.truncated, diff.files) == (body, False, 2)


def test_truncates_by_whole_files(github):
    first, second = file_diff("a", 150_000), file_diff("b", MAX_DIFF_BYTES - 150_000 + 1)
    github.reply = Reply(body=first + second)

    diff = fetch(github)

    assert diff.text.encode() == first
    assert (diff.truncated, diff.files, diff.omitted_files) == (True, 1, 1)


def test_skips_files_that_do_not_fit_and_keeps_later_ones_in_order(github):
    huge = file_diff("package-lock.json", 3 * MAX_DIFF_BYTES)
    first, second = file_diff("a.py", 150_000), file_diff("b.py", 100_000)
    last = file_diff("c.py", 1000)
    github.reply = Reply(body=huge + first + second + last + huge)

    diff = fetch(github)

    assert diff.text.encode() == first + last
    assert (diff.truncated, diff.files, diff.omitted_files) == (True, 2, 3)


def test_the_cap_counts_bytes_not_characters(github):
    big = file_diff("a") + b"+" + "é".encode() * (MAX_DIFF_BYTES // 2) + b"\n"
    github.reply = Reply(body=big)

    diff = fetch(github)

    assert (diff.text, diff.truncated, diff.omitted_files) == ("", True, 1)


@pytest.mark.parametrize("cap", range(60, 600, 23))
def test_never_exceeds_the_cap_or_splits_a_file(github, cap):
    files = [file_diff(f"f{i}", 60 + 13 * i) for i in range(6)]
    github.reply = Reply(body=b"".join(files))

    diff = fetch(github, cap=cap)

    kept, used = [], 0
    for item in files:
        if used + len(item) <= cap:
            kept.append(item)
            used += len(item)
    assert diff.text.encode() == b"".join(kept)
    assert (diff.files, diff.omitted_files) == (len(kept), len(files) - len(kept))


@pytest.mark.parametrize("piece", [1, 2, 5, 11, 12, 13, 64])
def test_file_boundaries_may_fall_anywhere_in_the_stream(piece):
    files = [file_diff("a"), file_diff("big", 500), file_diff("c")]
    body = b"".join(files)
    collector = _WholeFiles(200)

    for start in range(0, len(body), piece):
        collector.feed(body[start:start + piece])
    collector.finish(complete=True)

    assert bytes(collector.kept) == files[0] + files[2]
    assert (collector.files, collector.omitted) == (2, 1)


def test_stops_reading_at_the_read_limit(github):
    kept = file_diff("a", 1000)
    # Declares far more than it sends: reading to the end would fail.
    github.reply = Reply(body=kept + file_diff("b", 500_000) + file_diff("c"),
                         declared_length=10**9)

    diff = fetch(github, cap=2000, max_read=100_000)

    assert diff.text.encode() == kept
    assert (diff.truncated, diff.files, diff.omitted_files) == (True, 1, 1)


@pytest.mark.parametrize("status", [204, 401, 403, 404, 406, 422, 500, 502, 503])
def test_error_statuses_raise(github, status):
    github.reply = Reply(status=status, body=b"" if status == 204 else b'{"message": "no"}',
                         content_type="application/json")

    with pytest.raises(DiffFetchError, match=str(status)) as raised:
        fetch(github)

    assert not isinstance(raised.value, RateLimited)
    assert len(github.requests) == 1  # the queue retries, not the fetcher


@pytest.mark.parametrize("status, headers", [
    (429, {}),
    (429, {"Retry-After": "3600"}),
    (403, {"Retry-After": "3600"}),
    (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1900000000"}),
])
def test_rate_limits_raise_without_waiting(github, caplog, status, headers):
    github.reply = Reply(status=status, headers=headers, content_type="application/json")
    started = time.monotonic()

    with pytest.raises(RateLimited, match=str(status)) as raised:
        fetch(github)

    assert time.monotonic() - started < 2
    assert len(github.requests) == 1
    [record] = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert record.status == status
    for name, value in headers.items():
        field = name.lower().removeprefix("x-").replace("-", "_")
        assert getattr(record, field) == value
        assert value in str(raised.value)


@pytest.mark.parametrize("location", ["{other}/steal", "/repositories/1/pulls/42"])
def test_redirects_are_not_followed(github, location):
    with MockGitHub() as other:
        github.reply = Reply(status=302, headers={"Location": location.format(other=other.url)})

        with pytest.raises(DiffFetchError, match="302"):
            fetch(github)

        assert other.requests == []
    assert len(github.requests) == 1


@pytest.mark.parametrize("content_type, body", [
    ("text/html", b"<html>sign in to the network</html>"),
    ("application/json", b'{"number": 42}'),
    ("application/vnd.github.diff", b"<html>not really</html>"),
    ("application/vnd.github.diff", b"diff"),
])
def test_a_response_that_is_not_a_diff_raises(github, content_type, body):
    github.reply = Reply(body=body, content_type=content_type)
    with pytest.raises(DiffFetchError, match="not a diff"):
        fetch(github)


@pytest.mark.parametrize("chunked", [False, True])
def test_a_response_cut_short_raises(github, chunked):
    github.reply = Reply(body=file_diff("a", 20_000), declared_length=30_000, chunked=chunked)
    with pytest.raises(DiffFetchError, match="request failed"):
        fetch(github)


def test_a_slow_response_times_out(github):
    github.reply = Reply(body=file_diff("a"), delay=5)
    started = time.monotonic()

    with pytest.raises(DiffFetchError, match="Timeout"):
        fetch(github, read_timeout=0.2)

    assert time.monotonic() - started < 3


def test_a_trickling_response_hits_the_deadline(github):
    github.reply = Reply(body=file_diff("a", 10_000), trickle=0.05)
    started = time.monotonic()

    with pytest.raises(DiffFetchError, match="took longer"):
        fetch(github, read_timeout=1, deadline=0.5)

    assert time.monotonic() - started < 3


def test_default_timeouts_stay_inside_the_reclaim_idle_time():
    worst = CONNECT_TIMEOUT + READ_TIMEOUT + DEADLINE + READ_TIMEOUT
    assert worst <= CLAIM_IDLE_MS / 1000 * 0.75


def test_a_connection_failure_raises():
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        port = unused.getsockname()[1]
    with pytest.raises(DiffFetchError, match="ConnectionError|ConnectTimeout"):
        fetch_diff("o/n", 1, TOKEN, base_url=f"http://127.0.0.1:{port}")


@pytest.mark.parametrize("repo, pr_number", [
    ("no-slash", 1), ("a/b/c", 1), ("../x", 1), ("o/..", 1), ("o/n?x=1", 1), ("o/n#", 1),
    ("o/n%2f", 1), ("o/n\n", 1), ("", 1), (None, 1),
    ("o/n", 0), ("o/n", -1), ("o/n", True), ("o/n", "1"), ("o/n", 1.0), ("o/n", None),
])
def test_invalid_repo_or_number_makes_no_request(github, repo, pr_number):
    with pytest.raises(DiffFetchError, match="invalid"):
        fetch_diff(repo, pr_number, TOKEN, base_url=github.url)
    assert github.requests == []


@pytest.mark.parametrize("token", ["", "   "])
def test_no_token_sends_no_authorization(github, token):
    fetch(github, token=token)
    assert "authorization" not in github.requests[0][1]


@pytest.mark.parametrize("token", ["", TOKEN])
def test_netrc_credentials_are_not_used(github, monkeypatch, tmp_path, token):
    netrc = tmp_path / "netrc"
    netrc.write_text("machine 127.0.0.1\nlogin someone\npassword netrc-password\n")
    netrc.chmod(0o600)
    monkeypatch.setenv("NETRC", str(netrc))

    fetch(github, token=token)

    expected = f"Bearer {token}" if token else None
    assert github.requests[0][1].get("authorization") == expected


def test_surrounding_whitespace_is_stripped_from_the_token(github):
    fetch(github, token=f" {TOKEN}\r\n")
    assert github.requests[0][1]["authorization"] == f"Bearer {TOKEN}"


@pytest.mark.parametrize("token", [
    "first-part\nsecond-part", "first-part second-part", "first-part☃second-part"])
def test_a_malformed_token_is_rejected_without_echoing_it(github, token):
    with pytest.raises(DiffFetchError, match="GITHUB_TOKEN") as raised:
        fetch(github, token=token)

    assert github.requests == []
    assert "part" not in str(raised.value)
    assert raised.value.__cause__ is None


@pytest.mark.parametrize("reply", [
    Reply(body=file_diff("a")),
    Reply(status=404),
    Reply(status=429, headers={"Retry-After": "1"}),
    Reply(status=302, headers={"Location": "/elsewhere"}),
    Reply(body=b"<html>", content_type="text/html"),
])
def test_the_token_is_never_logged_or_put_in_errors(github, caplog, reply):
    caplog.set_level(logging.DEBUG)
    github.reply = reply
    try:
        fetch(github)
    except DiffFetchError as exc:
        assert TOKEN not in error_text(exc) + str(exc) + repr(exc)

    assert all(TOKEN not in str(vars(record)) for record in caplog.records)
