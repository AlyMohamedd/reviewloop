"""M2-GA-1: the worker as a GitHub App. Fakes only: a local mock of GitHub and an
RSA key generated here, never a real key, token or GitHub call."""

import json
import logging
import threading

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

import comment_poster
import github_auth
import handler
import logs
import main as worker_main
from comment_poster import CommentError, find_comment
from conftest import job_payload
from diff_fetcher import DiffFetchError, fetch_diff
from github_auth import AppConfigError, AuthError, GitHubApp
from jobs import InvalidPayload, Job, parse_job
from mock_github import MockGitHub, Reply
from reviewer import StubReviewer

DIFF = b"diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -0,0 +1 @@\n+x = 1\n"
MARKER = "<!-- reviewloop:v1 repo=octo-org/example pr=42 head=" + "a" * 40 + " -->"
BOT = {"id": 4000, "login": "reviewloop-app[bot]", "type": "Bot"}
OTHER_BOT = {"id": 4001, "login": "another-app[bot]", "type": "Bot"}
PERSON = {"id": 1000, "login": "someone", "type": "User"}


@pytest.fixture(scope="module")
def private_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def pem(private_key):
    return private_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()).decode()


@pytest.fixture(scope="module")
def public_key(private_key):
    return private_key.public_key()


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


def make_app(github, private_key, clock=None, app_id=123456):
    return GitHubApp(app_id, private_key, base_url=github.url, clock=clock or Clock())


def job(**overrides):
    return Job(**job_payload(**overrides))


def creds(app, **overrides):
    return github_auth.AppCredentials(app, job(**overrides))


# JWT

def test_the_jwt_is_rs256_with_a_backdated_iat_and_a_short_exp(github, private_key, public_key):
    clock = Clock()
    token = make_app(github, private_key, clock).make_jwt()

    assert jwt.get_unverified_header(token)["alg"] == "RS256"
    claims = jwt.decode(token, public_key, algorithms=["RS256"],
                        options={"verify_iat": False, "verify_exp": False})
    assert claims["iss"] == "123456"
    assert claims["iat"] == clock.now - 60
    assert 0 < claims["exp"] - clock.now <= 9 * 60
    assert claims["exp"] - claims["iat"] <= 10 * 60


# Installation id

def test_the_installation_id_of_the_payload_is_used_without_a_lookup(github, private_key):
    app = make_app(github, private_key)

    token = creds(app, installation_id=555).token()

    assert github.app_requests == []
    assert [i for i, _ in github.exchanges] == [555]
    assert token.startswith("ghs_")


def test_without_it_the_repository_is_asked_with_the_app_jwt(github, private_key, public_key):
    github.repo_installation = 888
    app = make_app(github, private_key)

    creds(app).token()

    (path, headers), = github.app_requests
    assert path == "/repos/octo-org/example/installation"
    claims = jwt.decode(headers["authorization"].removeprefix("Bearer "), public_key,
                        algorithms=["RS256"], options={"verify_iat": False, "verify_exp": False})
    assert claims["iss"] == "123456"
    assert [i for i, _ in github.exchanges] == [888]
    # The exchange is signed by the JWT too, never by an installation token.
    assert not github.exchanges[0][1]["authorization"].startswith("Bearer ghs_")


def test_the_repository_lookup_is_remembered(github, private_key):
    app = make_app(github, private_key)
    creds(app).token()
    creds(app).token()
    assert len(github.app_requests) == 1


@pytest.mark.parametrize("body", [b"{}", b'{"id": "7"}', b'{"id": 0}', b"[]", b"not json"])
def test_an_unusable_installation_answer_fails(github, private_key, body):
    github.installation_reply = Reply(body=body, content_type="application/json")
    with pytest.raises(AuthError):
        creds(make_app(github, private_key)).token()


def test_an_app_that_is_not_installed_fails_with_a_hint(github, private_key):
    github.installation_reply = Reply(status=404, body=b"{}", content_type="application/json")
    with pytest.raises(AuthError, match="HTTP 404.*installed"):
        creds(make_app(github, private_key)).token()


# Token cache

def test_the_token_is_cached_until_shortly_before_it_expires(github, private_key):
    clock = Clock()
    app = GitHubApp(1, private_key, base_url=github.url, clock=clock)
    github.token_expires = _iso(clock.now + 3600)

    first = creds(app, installation_id=5).token()
    clock.now += 3600 - 6 * 60  # six minutes left: still used
    assert creds(app, installation_id=5).token() == first
    assert github.issued == 1

    clock.now += 2 * 60  # four minutes left: replaced
    github.token_expires = _iso(clock.now + 3600)
    second = creds(app, installation_id=5).token()

    assert second != first and github.issued == 2


def _iso(epoch):
    import datetime
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def test_tokens_are_kept_per_installation(github, private_key):
    app = make_app(github, private_key)
    one = creds(app, installation_id=1).token()
    two = creds(app, installation_id=2).token()
    assert one != two and github.issued == 2


def test_concurrent_jobs_exchange_once(github, private_key):
    app = make_app(github, private_key)
    results = []

    def run():
        results.append(creds(app, installation_id=9).token())

    threads = [threading.Thread(target=run) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(set(results)) == 1 and github.issued == 1


@pytest.mark.parametrize("answer", [
    {"token": "", "expires_at": "2099-01-01T00:00:00Z"},
    {"token": "has space", "expires_at": "2099-01-01T00:00:00Z"},
    {"token": "ghs_x" * 4, "expires_at": "yesterday"},
    {"token": "ghs_x" * 4},
    {"expires_at": "2099-01-01T00:00:00Z"},
])
def test_an_unusable_token_answer_fails(github, private_key, answer):
    github.exchange_reply = Reply(status=201, body=json.dumps(answer).encode(),
                                  content_type="application/json")
    with pytest.raises(AuthError, match="not usable"):
        creds(make_app(github, private_key), installation_id=1).token()


@pytest.mark.parametrize("status", [401, 403, 404, 422, 500])
def test_a_refused_exchange_fails(github, private_key, status):
    github.exchange_reply = Reply(status=status, body=b"{}", content_type="application/json")
    with pytest.raises(AuthError, match=f"HTTP {status}"):
        creds(make_app(github, private_key), installation_id=1).token()


# Every call uses the installation token; refresh on 401

@pytest.fixture
def live_app(monkeypatch, github, private_key):
    monkeypatch.setenv("REVIEW_DRY_RUN", "false")
    github.reply = Reply(body=DIFF)
    github.repo_installation = 777
    app = make_app(github, private_key)
    github_auth.set_app(app)
    return app


def run_job(github, **overrides):
    return handler.handle_job(job(**overrides), reviewer=StubReviewer(), base_url=github.url)


def bearers(github):
    found = [headers["authorization"] for _, headers in github.requests]
    found += [headers["authorization"] for _, headers, _ in github.posts + github.patches]
    return found


def test_a_job_uses_one_installation_token_for_diff_lookup_and_post(github, live_app):
    run_job(github, installation_id=321)

    assert github.issued == 1
    assert [i for i, _ in github.exchanges] == [321]
    used = set(bearers(github))
    assert used == {"Bearer ghs_0001" + "x" * 30}
    assert len(github.posts) == 1 and "reviewloop:v1" in json.loads(github.posts[0][2])["body"]


def test_a_second_job_adds_no_authentication_request(github, live_app):
    run_job(github, installation_id=321)
    auth_before = (len(github.app_requests), len(github.exchanges))

    run_job(github, installation_id=321, head_sha="b" * 40)

    assert (len(github.app_requests), len(github.exchanges)) == auth_before


def test_a_401_refreshes_the_token_once_and_goes_on(github, live_app):
    github.revoked = {"ghs_0001" + "x" * 30}
    live_app.installation_token(321, float("inf"))  # the cached token is the revoked one

    run_job(github, installation_id=321)

    assert github.issued == 2
    assert len(github.posts) == 1
    assert github.posts[0][1]["authorization"] == "Bearer ghs_0002" + "x" * 30


def test_a_second_401_is_not_retried_again(github, live_app):
    github.revoked = {f"ghs_{i:04d}" + "x" * 30 for i in range(1, 6)}

    with pytest.raises(comment_poster.Unauthorized):
        run_job(github, installation_id=321)

    assert github.issued == 2  # one refresh, no more
    assert github.posts == []


def test_a_401_when_writing_drops_the_token_so_the_retry_gets_a_new_one(github, live_app):
    # The token works for the lookup and the diff, and is refused for the post.
    original = comment_poster.write_comment

    def revoke_then_write(*args, **kwargs):
        github.revoked.add("ghs_0001" + "x" * 30)
        return original(*args, **kwargs)

    comment_poster.write_comment, saved = revoke_then_write, original
    try:
        with pytest.raises(comment_poster.Unauthorized):
            run_job(github, installation_id=321)
    finally:
        comment_poster.write_comment = saved

    assert github.issued == 1  # no authentication request while writing
    run_job(github, installation_id=321)
    assert github.issued == 2
    assert len(github.posts) == 2  # the refused attempt, then the retry's


def test_a_patch_also_uses_the_installation_token(github, live_app):
    github.comments = [{"id": 6001, "user": BOT, "body": MARKER.replace("a" * 40, "c" * 40)}]
    github.head_sha = "a" * 40

    run_job(github, installation_id=321)

    assert github.patches and github.patches[0][1]["authorization"].startswith("Bearer ghs_")
    assert github.posts == []


def test_dry_run_with_an_app_fetches_the_real_diff_and_posts_nothing(
        monkeypatch, github, private_key, caplog):
    monkeypatch.delenv("REVIEW_DRY_RUN", raising=False)  # the default: dry run
    github.reply = Reply(body=DIFF)
    github_auth.set_app(make_app(github, private_key))
    caplog.set_level(logging.INFO)

    run_job(github, installation_id=321)

    assert github.posts == [] and github.patches == []
    assert [path for path, _ in github.requests] == ["/repos/octo-org/example/pulls/42"]
    assert github.requests[0][1]["authorization"].startswith("Bearer ghs_")


# The duplicate check with an app token

def test_the_check_finds_the_apps_own_comment_by_its_bot_login(github, live_app):
    github.comments = [{"id": 6001, "user": BOT, "body": MARKER}]

    earlier = find_comment(job(), base_url=github.url, credentials=creds(live_app,
                                                                         installation_id=1))

    assert earlier == comment_poster.Earlier(6001, True, False)
    assert [p for p, _ in github.app_requests] == ["/app"]
    assert all(path != "/user" for path, _ in github.requests)


def test_another_bots_or_a_persons_comment_with_the_marker_is_ignored(github, live_app):
    github.comments = [{"id": 6001, "user": OTHER_BOT, "body": MARKER},
                       {"id": 6002, "user": PERSON, "body": MARKER}]

    assert find_comment(job(), base_url=github.url,
                        credentials=creds(live_app, installation_id=1)) is None


def test_the_login_is_not_taken_from_the_marker_account_id_alone(github, live_app):
    # Same numeric id as the app's own id, different login: not ours.
    github.comments = [{"id": 6001, "user": {"id": 1, "login": "impostor"}, "body": MARKER}]
    assert find_comment(job(), base_url=github.url,
                        credentials=creds(live_app, installation_id=1)) is None


def test_the_newest_of_the_apps_comments_wins_and_others_are_skipped(github, live_app):
    github.comments = [{"id": 6001, "user": BOT, "body": MARKER},
                       {"id": 6005, "user": OTHER_BOT, "body": MARKER},
                       {"id": 6003, "user": BOT, "body": MARKER}]
    earlier = find_comment(job(), base_url=github.url,
                           credentials=creds(live_app, installation_id=1))
    assert earlier.comment_id == 6003


def test_the_slug_is_looked_up_once(github, live_app):
    github.comments = []
    for _ in range(3):
        find_comment(job(), base_url=github.url, credentials=creds(live_app, installation_id=1))
    assert len(github.app_requests) == 1


def test_a_failed_slug_lookup_fails_the_job_and_never_posts(github, live_app):
    github.app_reply = Reply(status=500, body=b"{}", content_type="application/json")
    with pytest.raises(AuthError):
        run_job(github, installation_id=1)
    assert github.posts == []


def test_a_job_end_to_end_skips_an_already_posted_head(github, live_app):
    github.comments = [{"id": 6001, "user": BOT, "body": MARKER}]
    result = run_job(github, installation_id=1)
    assert result.skipped and github.posts == []


def test_token_mode_still_uses_the_user_endpoint(monkeypatch, github):
    monkeypatch.setenv("REVIEW_DRY_RUN", "false")
    monkeypatch.setenv("GITHUB_TOKEN", "a-test-token")
    github.reply = Reply(body=DIFF)
    run_job(github)
    assert "/user" in [path for path, _ in github.requests]
    assert github.app_requests == [] and github.exchanges == []


# Configuration

@pytest.fixture
def key_file(tmp_path, pem):
    path = tmp_path / "key.pem"
    path.write_text(pem)
    return path


def test_the_app_is_off_when_nothing_is_set(tmp_path):
    empty = tmp_path / "placeholder.pem"
    empty.write_text("")
    assert github_auth.load_from_environment(str(empty)) is None
    assert github_auth.load_from_environment(str(tmp_path / "missing.pem")) is None


def test_a_complete_configuration_builds_the_app(monkeypatch, key_file):
    monkeypatch.setenv("GITHUB_APP_ID", "42")
    app = github_auth.load_from_environment(str(key_file))
    assert app.app_id == 42


@pytest.mark.parametrize("app_id, setup, message", [
    ("42", "missing", "private key file is missing"),
    ("42", "empty", "private key file is empty"),
    ("42", "garbage", "cannot be read as a PEM key"),
    ("42", "unreadable", "cannot be read"),
    ("forty", "good", "must be a number"),
    ("0", "good", "must be a number"),
    ("", "good", "GITHUB_APP_ID is not set"),
])
def test_half_configurations_fail_clearly(monkeypatch, tmp_path, pem, app_id, setup, message):
    path = tmp_path / "key.pem"
    if setup == "good":
        path.write_text(pem)
    elif setup == "empty":
        path.write_text("")
    elif setup == "garbage":
        path.write_text("-----BEGIN PRIVATE KEY-----\nnot a key\n-----END PRIVATE KEY-----\n")
    elif setup == "unreadable":
        path.mkdir()  # a directory cannot be read as a file
    if app_id:
        monkeypatch.setenv("GITHUB_APP_ID", app_id)
    if setup == "unreadable" and not app_id:
        pytest.skip("not applicable")

    with pytest.raises(AppConfigError, match=message) as raised:
        github_auth.load_from_environment(str(path))

    assert "not a key" not in str(raised.value)


def test_a_non_rsa_key_is_refused(monkeypatch, tmp_path):
    from cryptography.hazmat.primitives.asymmetric import ec
    other = ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()).decode()
    path = tmp_path / "k.pem"
    path.write_text(other)
    monkeypatch.setenv("GITHUB_APP_ID", "1")
    with pytest.raises(AppConfigError, match="not an RSA key"):
        github_auth.load_from_environment(str(path))


def test_the_worker_does_not_start_on_a_half_configuration(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(github_auth, "KEY_PATH", str(tmp_path / "missing.pem"))
    monkeypatch.setenv("GITHUB_APP_ID", "42")
    monkeypatch.setenv("GITHUB_TOKEN", "a-test-token")  # no fallback to it
    monkeypatch.setattr(worker_main, "setup_logging", lambda: None)
    caplog.set_level(logging.ERROR)

    assert worker_main.main() == 1

    assert "GitHub App is not configured correctly" in caplog.text
    assert "a-test-token" not in caplog.text
    assert github_auth.current_app() is None


def test_both_set_the_app_wins(monkeypatch, key_file):
    monkeypatch.setattr(github_auth, "KEY_PATH", str(key_file))
    monkeypatch.setenv("GITHUB_APP_ID", "42")
    monkeypatch.setenv("GITHUB_TOKEN", "a-test-token")

    app = github_auth.setup()

    assert app is not None
    assert github_auth.credentials(job()).is_app


def test_only_a_token_falls_back_to_it(monkeypatch, tmp_path):
    monkeypatch.setattr(github_auth, "KEY_PATH", str(tmp_path / "empty-placeholder.pem"))
    (tmp_path / "empty-placeholder.pem").write_text("")
    monkeypatch.setenv("GITHUB_TOKEN", "a-test-token")

    assert github_auth.setup() is None
    found = github_auth.credentials(job())
    assert not found.is_app and found.token() == "a-test-token"


def test_nothing_set_means_the_sample_diff_in_dry_run(monkeypatch, tmp_path, github):
    (tmp_path / "empty-placeholder.pem").write_text("")
    monkeypatch.setattr(github_auth, "KEY_PATH", str(tmp_path / "empty-placeholder.pem"))
    github_auth.setup()
    diff = handler.get_diff(job(), base_url=github.url)
    assert diff.sample and github.requests == []


# The job contract

@pytest.mark.parametrize("value", [1, 123456789012])
def test_the_installation_id_is_read_from_the_job(value):
    parsed = parse_job(json.dumps(job_payload(installation_id=value)))
    assert parsed.installation_id == value


def test_the_installation_id_is_optional():
    assert parse_job(json.dumps(job_payload())).installation_id is None
    assert parse_job(json.dumps(job_payload(installation_id=None))).installation_id is None


@pytest.mark.parametrize("value", [0, -1, "5", 1.5, True, [], {}])
def test_a_bad_installation_id_is_refused(value):
    with pytest.raises(InvalidPayload, match="installation_id"):
        parse_job(json.dumps(job_payload(installation_id=value)))


# No secrets in logs, errors or records

def test_no_token_jwt_or_key_reaches_logs_errors_or_records(
        monkeypatch, github, live_app, pem, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    github.reply = Reply(body=DIFF)
    run_job(github, installation_id=321)
    github.revoked = {"ghs_0001" + "x" * 30}
    try:
        run_job(github, installation_id=321, head_sha="b" * 40)
    except Exception:
        pass
    github.exchange_reply = Reply(status=500, body=b"{}", content_type="application/json")
    github.revoked = {"ghs_0001" + "x" * 30, "ghs_0002" + "x" * 30}
    live_app._tokens.clear()
    with pytest.raises(AuthError) as raised:
        run_job(github, installation_id=321, head_sha="c" * 40)

    jwt_value = live_app.make_jwt()
    texts = [caplog.text, logs.error_text(raised.value)]
    handler_ = logs.JsonFormatter()
    for record in caplog.records:
        texts.append(handler_.format(record))
    for text in texts:
        assert "ghs_0001" not in text and "ghs_0002" not in text
        assert "BEGIN" not in text and "PRIVATE KEY" not in text
    assert jwt_value not in "".join(texts)


def test_redaction_removes_a_jwt_a_token_and_a_pem(github, private_key, pem):
    app = make_app(github, private_key)
    token = app.make_jwt()
    text = f"error {token} and {pem} and ghs_" + "q" * 36
    cleaned = logs.redact(text)
    assert token not in cleaned and "BEGIN" not in cleaned and "ghs_qqqq" not in cleaned


def test_a_registered_runtime_secret_is_redacted_in_any_shape():
    logs.register_secret("opaque-installation-token-value")
    assert "opaque-installation" not in logs.redact("x opaque-installation-token-value y")


def test_a_failing_fetch_error_does_not_quote_the_token(github, live_app):
    github.reply = Reply(status=500, body=b"{}")
    with pytest.raises(DiffFetchError) as raised:
        run_job(github, installation_id=321)
    assert "ghs_" not in str(raised.value)


def test_the_fetcher_marks_a_401(github):
    github.reply = Reply(status=401, body=b"{}")
    with pytest.raises(DiffFetchError) as raised:
        fetch_diff("o/n", 1, "t", base_url=github.url)
    assert github_auth.is_unauthorized(raised.value)


# Time

def test_the_authentication_steps_fit_inside_the_review_time():
    # Cold, one job makes three requests (installation lookup, token exchange,
    # bot lookup) sharing BUDGET, the last of which may start just before it ends,
    # and after a 401 one more refresh. All of it runs before the review, inside
    # the job's 40 seconds (the review's own deadline is absolute), next to the
    # duplicate lookup. Writing the comment makes no authentication request.
    request = github_auth.CONNECT_TIMEOUT + github_auth.READ_TIMEOUT
    worst_auth = github_auth.BUDGET + request + request
    worst_lookup = (comment_poster.LOOKUP_BUDGET + comment_poster.LOOKUP_CONNECT_TIMEOUT
                    + comment_poster.LOOKUP_READ_TIMEOUT)
    assert worst_auth + worst_lookup <= handler.JOB_DEADLINE - 10


def test_the_authentication_budget_is_enforced(github, private_key, monkeypatch):
    monkeypatch.setattr(github_auth, "BUDGET", -1)
    with pytest.raises(AuthError, match="out of time"):
        creds(make_app(github, private_key), installation_id=1).token()
    assert github.exchanges == []


def test_a_slow_exchange_is_bounded(monkeypatch, github, private_key):
    import time
    monkeypatch.setattr(github_auth, "READ_TIMEOUT", 0.3)
    github.exchange_reply = Reply(status=201, body=b"{}", delay=2.0)
    started = time.monotonic()
    with pytest.raises(AuthError, match="ReadTimeout"):
        creds(make_app(github, private_key), installation_id=1).token()
    assert time.monotonic() - started < 1.5
