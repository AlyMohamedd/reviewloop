"""M2-GA-2: dashboard login with GitHub, against a fake GitHub on loopback.

No real GitHub call: the OAuth endpoints of the Login object point at a local
server. /api answers 503 here (no database): that is proof that authentication
passed, since a refused request is a 401.
"""

import http.client
import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlsplit

import pytest

import api
import login as logins
from test_api import NO_DATABASE, TOKEN, Served

CLIENT_ID = "Iv1.test-client-id-0001"
CLIENT_SECRET = "test-client-secret-aaaaaaaaaaaaaaaa"
SESSION_SECRET = "test-session-secret-bbbbbbbbbbbbbbbb"
USER_TOKEN = "gho_FAKEUSERTOKEN0123456789abcdef"
CODE = "fake-code-0123456789"


class FakeGitHub:
    """The token endpoint and /user, with behaviours to switch."""

    def __init__(self):
        self.login = "Octo-Dev"
        self.token_answer = {"access_token": USER_TOKEN, "token_type": "bearer"}
        self.hang = 0.0
        self.redirect_user = False
        self.calls = []  # (path, headers, body)
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                fake.calls.append((self.path, dict(self.headers), self.rfile.read(length).decode()))
                time.sleep(fake.hang)
                self._answer(200, fake.token_answer)

            def do_GET(self):
                fake.calls.append((self.path, dict(self.headers), ""))
                if fake.redirect_user:
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1:1/elsewhere")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.headers.get("Authorization") != f"Bearer {USER_TOKEN}":
                    return self._answer(401, {"message": "Bad credentials"})
                self._answer(200, {"login": fake.login, "id": 7})

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02},
                         daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def github():
    fake = FakeGitHub()
    yield fake
    fake.close()


def make_login(github, allowed=("octo-dev",), **kwargs):
    settings = dict(client_id=CLIENT_ID, client_secret=CLIENT_SECRET,
                    session_secret=SESSION_SECRET, allowed=allowed,
                    token_url=github.base + "/login/oauth/access_token",
                    user_url=github.base + "/user", timeout=2.0)
    settings.update(kwargs)
    return logins.Login(**settings)


@pytest.fixture
def login(github):
    return make_login(github)


@pytest.fixture
def served(login):
    with Served(NO_DATABASE, login=login) as server:
        yield server


def call(served, path, method="GET", cookie=None, bearer=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", served.port, timeout=20)
    sent = dict(headers or {})
    if cookie:
        sent["Cookie"] = cookie
    if bearer:
        sent["Authorization"] = f"Bearer {bearer}"
    try:
        conn.request(method, path, headers=sent)
        response = conn.getresponse()
        body = response.read().decode()
        cookies = response.msg.get_all("Set-Cookie") or []
        return response.status, dict(response.getheaders()), body, cookies
    finally:
        conn.close()


def cookie_of(cookies, name):
    for text in cookies:
        if text.startswith(name + "="):
            return text
    return None


def start(served):
    """GET /auth/login: the state and the cookie header to send back."""
    status, headers, _, cookies = call(served, "/auth/login")
    assert status == 302
    state = parse_qs(urlsplit(headers["Location"]).query)["state"][0]
    return state, f"{logins.STATE_COOKIE}={state}", headers, cookies


def sign_in(served):
    state, cookie, _, _ = start(served)
    status, _, _, cookies = call(served, f"/auth/callback?code={CODE}&state={state}", cookie=cookie)
    assert status == 302
    return cookie_of(cookies, logins.SESSION_COOKIE).split(";")[0]


# /auth/login


def test_login_redirects_to_github_with_a_state_cookie(served, github):
    state, _, headers, cookies = start(served)
    location = urlsplit(headers["Location"])
    query = parse_qs(location.query)
    assert query["client_id"] == [CLIENT_ID]
    assert query["redirect_uri"] == ["http://127.0.0.1:3000/auth/callback"]
    assert len(state) >= 40 and CLIENT_SECRET not in headers["Location"]
    cookie = cookie_of(cookies, logins.STATE_COOKIE)
    assert cookie.startswith(f"{logins.STATE_COOKIE}={state};")
    assert {"HttpOnly", "SameSite=Lax", "Max-Age=600", "Path=/auth"} <= set(
        part.strip() for part in cookie.split(";"))
    assert "Secure" not in cookie
    assert headers["Cache-Control"] == "no-store"
    assert github.calls == []


def test_every_login_gets_a_fresh_state(served):
    assert start(served)[0] != start(served)[0]


def test_the_real_authorize_url_is_the_default():
    plain = logins.Login(CLIENT_ID, CLIENT_SECRET, SESSION_SECRET, ["a"])
    url, _ = plain.authorization()
    assert url.startswith("https://github.com/login/oauth/authorize?")
    assert plain.token_url == "https://github.com/login/oauth/access_token"
    assert plain.user_url == "https://api.github.com/user"


# /auth/callback


def test_a_good_callback_signs_in(served, github):
    state, cookie, _, _ = start(served)
    status, headers, body, cookies = call(
        served, f"/auth/callback?code={CODE}&state={state}", cookie=cookie)
    assert status == 302 and headers["Location"] == "/" and body == ""
    session = cookie_of(cookies, logins.SESSION_COOKIE)
    attributes = set(part.strip() for part in session.split(";"))
    assert {"HttpOnly", "SameSite=Lax", "Path=/", f"Max-Age={logins.SESSION_SECONDS}"} <= attributes
    assert "Secure" not in session
    # The login keeps its case from GitHub; the state cookie is cleared.
    assert session.startswith(f"{logins.SESSION_COOKIE}=Octo-Dev.")
    cleared = cookie_of(cookies, logins.STATE_COOKIE)
    assert "Max-Age=0" in cleared and "Path=/auth" in cleared
    # What was sent to GitHub: client ID and secret with the code, then the user token.
    (path, headers_, form), (user_path, user_headers, _) = github.calls
    assert path == "/login/oauth/access_token" and headers_["Accept"] == "application/json"
    sent = parse_qs(form)
    assert sent["client_id"] == [CLIENT_ID] and sent["client_secret"] == [CLIENT_SECRET]
    assert sent["code"] == [CODE]
    assert user_path == "/user" and user_headers["Authorization"] == f"Bearer {USER_TOKEN}"


def test_the_user_token_is_never_given_to_the_browser_or_logged(served, caplog):
    caplog.set_level(logging.DEBUG)
    state, cookie, _, _ = start(served)
    status, headers, body, cookies = call(
        served, f"/auth/callback?code={CODE}&state={state}", cookie=cookie)
    everything = json.dumps([headers, body, cookies]) + caplog.text
    for secret in (USER_TOKEN, CLIENT_SECRET, SESSION_SECRET, CODE):
        assert secret not in everything


def test_a_wrong_state_exchanges_nothing(served, github):
    state, cookie, _, _ = start(served)
    status, _, body, cookies = call(
        served, f"/auth/callback?code={CODE}&state={'x' * len(state)}", cookie=cookie)
    assert status == 400 and github.calls == []
    assert cookie_of(cookies, logins.SESSION_COOKIE) is None
    assert "Max-Age=0" in cookie_of(cookies, logins.STATE_COOKIE)
    assert CODE not in body


@pytest.mark.parametrize("path, cookie", [
    ("/auth/callback?code={code}", "{cookie}"),                       # no state parameter
    ("/auth/callback?code={code}&state={state}", None),               # no cookie
    ("/auth/callback?code={code}&state=", "{cookie}"),                # empty state
    ("/auth/callback?code={code}&state={state}", "rl_state="),        # empty cookie
    ("/auth/callback?code={code}&state={state}", "other=1"),          # another cookie
    ("/auth/callback?state={state}&error=access_denied", "{cookie}"),  # the user said no
])
def test_a_missing_state_or_cookie_exchanges_nothing(served, github, path, cookie):
    state, own_cookie, _, _ = start(served)
    status, _, _, cookies = call(
        served, path.format(code=CODE, state=state),
        cookie=None if cookie is None else cookie.format(cookie=own_cookie))
    assert status == 400 and github.calls == []
    assert cookie_of(cookies, logins.SESSION_COOKIE) is None


def test_a_state_is_not_accepted_twice(served, github):
    state, cookie, _, _ = start(served)
    assert call(served, f"/auth/callback?code={CODE}&state={state}", cookie=cookie)[0] == 302
    # The browser dropped the cleared cookie, so a replay has none.
    assert call(served, f"/auth/callback?code={CODE}&state={state}")[0] == 400
    assert len(github.calls) == 2  # one exchange and one /user, not more


def test_a_login_not_on_the_allowlist_gets_a_plain_403(github):
    with Served(NO_DATABASE, login=make_login(github, allowed=("someone-else",))) as served:
        state, cookie, _, _ = start(served)
        status, headers, body, cookies = call(
            served, f"/auth/callback?code={CODE}&state={state}", cookie=cookie)
    assert status == 403 and headers["Content-Type"].startswith("text/plain")
    assert "Octo-Dev" not in body and cookie_of(cookies, logins.SESSION_COOKIE) is None


@pytest.mark.parametrize("allowed", [(), ("",), (" ",)])
def test_an_empty_allowlist_means_nobody(github, allowed):
    with Served(NO_DATABASE, login=make_login(github, allowed=allowed)) as served:
        state, cookie, _, _ = start(served)
        status, _, _, cookies = call(
            served, f"/auth/callback?code={CODE}&state={state}", cookie=cookie)
    assert status == 403 and cookie_of(cookies, logins.SESSION_COOKIE) is None


def test_the_allowlist_ignores_case_and_spaces():
    assert logins.parse_logins(" Octo-Dev , OTHER,,") == {"octo-dev", "other"}
    assert logins.parse_logins("") == frozenset() and logins.parse_logins(None) == frozenset()


def test_the_allowlist_is_case_insensitive_end_to_end(github):
    github.login = "OCTO-dev"
    with Served(NO_DATABASE, login=make_login(github, allowed=("Octo-Dev",))) as served:
        assert sign_in(served).startswith(f"{logins.SESSION_COOKIE}=OCTO-dev.")


@pytest.mark.parametrize("answer", [
    {"error": "bad_verification_code"}, {"access_token": ""}, {"access_token": 5}, [], "text",
])
def test_a_refused_code_is_a_generic_502(served, github, answer):
    github.token_answer = answer
    state, cookie, _, _ = start(served)
    status, _, body, cookies = call(
        served, f"/auth/callback?code={CODE}&state={state}", cookie=cookie)
    assert status == 502 and "bad_verification" not in body
    assert cookie_of(cookies, logins.SESSION_COOKIE) is None


@pytest.mark.parametrize("bad", ["", "a b", "x" * 300, "bad\x7f"])
def test_a_malformed_code_goes_nowhere(served, github, bad):
    state, cookie, _, _ = start(served)
    status, *_ = call(served, f"/auth/callback?code={quote(bad)}&state={state}",
                      cookie=cookie)
    assert status in (400, 502) and github.calls == []


@pytest.mark.parametrize("login_name", ["../x", "a;b", "", "a" * 60, 5, None, "x y"])
def test_an_odd_login_from_github_is_refused(served, github, login_name):
    github.login = login_name
    state, cookie, _, _ = start(served)
    status, _, _, cookies = call(
        served, f"/auth/callback?code={CODE}&state={state}", cookie=cookie)
    assert status == 502 and cookie_of(cookies, logins.SESSION_COOKIE) is None


def test_outbound_calls_time_out(github):
    github.hang = 3.0
    with Served(NO_DATABASE, login=make_login(github, timeout=0.3)) as served:
        state, cookie, _, _ = start(served)
        began = time.monotonic()
        status, *_ = call(served, f"/auth/callback?code={CODE}&state={state}", cookie=cookie)
    assert status == 502 and time.monotonic() - began < 2.5


def test_a_redirect_from_github_is_not_followed(served, github):
    github.redirect_user = True
    state, cookie, _, _ = start(served)
    status, *_ = call(served, f"/auth/callback?code={CODE}&state={state}", cookie=cookie)
    assert status == 502


def test_an_unreachable_github_is_a_generic_502(github):
    login = make_login(github, token_url="http://127.0.0.1:1/token", timeout=1.0)
    with Served(NO_DATABASE, login=login) as served:
        state, cookie, _, _ = start(served)
        status, _, body, _ = call(served, f"/auth/callback?code={CODE}&state={state}",
                                  cookie=cookie)
    assert status == 502 and "127.0.0.1" not in body


# The session cookie


def test_a_session_opens_the_api_and_me(served):
    session = sign_in(served)
    assert call(served, "/api/stats", cookie=session)[0] == 503  # past authentication
    status, _, body, _ = call(served, "/auth/me", cookie=session)
    assert (status, json.loads(body)) == (200, {"login": "Octo-Dev"})


def test_without_credentials_the_api_is_401(served):
    assert call(served, "/api/stats")[0] == 401
    assert call(served, "/api/reviews")[0] == 401
    assert call(served, "/auth/me")[0] == 401


def test_the_bearer_token_still_works(served):
    assert call(served, "/api/stats", bearer=TOKEN)[0] == 503
    assert call(served, "/api/stats", bearer="wrong")[0] == 401
    status, _, body, _ = call(served, "/auth/me", bearer=TOKEN)
    assert (status, json.loads(body)) == (200, {"login": None})


def test_the_token_works_with_login_off():
    with Served(NO_DATABASE) as served:
        assert call(served, "/api/stats", bearer=TOKEN)[0] == 503
        assert call(served, "/api/stats")[0] == 401


def sessions(login_object, name="Octo-Dev"):
    return f"{logins.SESSION_COOKIE}={login_object.new_session(name)}"


def test_tampering_is_refused(served, login):
    value = login.new_session("Octo-Dev").split(".")
    name, expires, signature = value
    other = login.new_session("Someone")
    forged = [
        f"someone.{expires}.{signature}",                       # another login, same signature
        f"{name}.{int(expires) + 1}.{signature}",               # a later expiry
        f"{name}.{expires}.{signature[:-1]}",                   # truncated signature
        f"{name}.{expires}.",                                   # no signature
        f"{name}.{expires}",                                    # truncated
        f"{name}",                                              # only the login
        f"{name}.{expires}.{signature}.extra",                  # extra part
        f"{name}.{expires}.{'0' * len(signature)}",             # wrong signature
        f"{name}.{expires}.{signature.upper()}",                # case changed
        other.rsplit(".", 1)[0] + "." + signature,              # signature from another session
        "." + ".".join(value[1:]), "", "...",
    ]
    for text in forged:
        assert call(served, "/api/stats", cookie=f"{logins.SESSION_COOKIE}={text}")[0] == 401, text
        assert call(served, "/auth/me", cookie=f"{logins.SESSION_COOKIE}={text}")[0] == 401, text
    assert call(served, "/api/stats", cookie=sessions(login))[0] == 503


def test_a_session_signed_with_another_secret_is_refused(served, github):
    other = make_login(github, session_secret="another-secret-cccccccccccccccc")
    assert call(served, "/api/stats", cookie=sessions(other))[0] == 401


def test_an_expired_session_is_refused(github):
    now = [1_000_000]
    login = make_login(github, clock=lambda: now[0])
    with Served(NO_DATABASE, login=login) as served:
        cookie = sessions(login)
        assert call(served, "/api/stats", cookie=cookie)[0] == 503
        now[0] += logins.SESSION_SECONDS - 1
        assert call(served, "/api/stats", cookie=cookie)[0] == 503
        now[0] += 1
        assert call(served, "/api/stats", cookie=cookie)[0] == 401


def test_removing_a_login_from_the_allowlist_revokes_its_session(served, login):
    cookie = sessions(login)
    assert call(served, "/api/stats", cookie=cookie)[0] == 503
    login.allowed = frozenset({"someone-else"})
    assert call(served, "/api/stats", cookie=cookie)[0] == 401
    assert call(served, "/auth/me", cookie=cookie)[0] == 401


def test_the_session_is_not_valid_without_the_secret(github):
    maker = make_login(github)
    with Served(NO_DATABASE, login=make_login(github, session_secret="")) as served:
        assert call(served, "/api/stats", cookie=sessions(maker))[0] == 401


def test_a_session_does_not_allow_other_methods(served, login):
    cookie = sessions(login)
    for method in ("POST", "PUT", "DELETE"):
        assert call(served, "/api/stats", method=method, cookie=cookie)[0] == 405
    assert call(served, "/api/stats", method="POST")[0] == 401


def test_no_cors_headers(served, login):
    for path in ("/api/stats", "/auth/me", "/auth/login"):
        _, headers, _, _ = call(served, path, cookie=sessions(login),
                                headers={"Origin": "http://evil.test"})
        assert not [name for name in headers if name.lower().startswith("access-control")]


# Logout


def test_logout_clears_the_cookie(served, login):
    status, _, _, cookies = call(served, "/auth/logout", method="POST", cookie=sessions(login),
                                 headers={"X-Requested-With": "reviewloop"})
    assert status == 200
    cleared = cookie_of(cookies, logins.SESSION_COOKIE)
    assert cleared.startswith(f"{logins.SESSION_COOKIE}=;") and "Max-Age=0" in cleared
    assert "HttpOnly" in cleared and "Path=/" in cleared


def test_logout_cannot_be_triggered_cross_site(served, login):
    cookie = sessions(login)
    # A link or image is a GET; a cross-site form cannot set the header.
    assert call(served, "/auth/logout", cookie=cookie)[0] == 405
    status, _, _, cookies = call(served, "/auth/logout", method="POST", cookie=cookie)
    assert status == 403 and cookies == []
    assert call(served, "/auth/logout", method="POST", cookie=cookie,
                headers={"X-Requested-With": "other"})[0] == 403


def test_other_methods_on_the_login_paths(served):
    assert call(served, "/auth/login", method="POST")[0] == 405
    assert call(served, "/auth/callback", method="POST")[0] == 405
    assert call(served, "/auth/me", method="POST")[0] == 405
    assert call(served, "/auth/nothing")[0] == 404


# Disabled login


@pytest.mark.parametrize("secret", ["", "   ", "change-me", "change-me-session-secret", "short"])
def test_login_is_disabled_without_a_usable_session_secret(github, secret):
    login = make_login(github, session_secret=secret)
    assert not login.enabled
    with Served(NO_DATABASE, login=login) as served:
        assert call(served, "/auth/login")[0] == 503
        assert call(served, "/auth/callback?code=a&state=b")[0] == 503
        assert call(served, "/api/stats")[0] == 401
        assert call(served, "/api/stats", bearer=TOKEN)[0] == 503  # the token still works
    assert github.calls == []


@pytest.mark.parametrize("missing", ["client_id", "client_secret"])
def test_login_is_disabled_without_the_client_settings(github, missing):
    assert not make_login(github, **{missing: ""}).enabled


def test_from_environ_reads_the_four_variables():
    env = {"GITHUB_APP_CLIENT_ID": " id ", "GITHUB_APP_CLIENT_SECRET": "secret",
           "SESSION_SECRET": "s" * 32, "DASHBOARD_ALLOWED_LOGINS": "A, b"}
    login = logins.Login.from_environ(env)
    assert login.enabled and login.client_id == "id" and login.allowed == {"a", "b"}
    assert not logins.Login.from_environ({}).enabled


def test_the_api_starts_with_every_login_variable_unset(monkeypatch):
    for name in ("GITHUB_APP_CLIENT_ID", "GITHUB_APP_CLIENT_SECRET", "SESSION_SECRET",
                 "DASHBOARD_ALLOWED_LOGINS"):
        monkeypatch.delenv(name, raising=False)
    server = api.make_server(NO_DATABASE, "", host="127.0.0.1", port=0)
    try:
        assert not server.login.enabled
    finally:
        server.server_close()


# Logs

def test_requests_are_logged_without_cookies_codes_or_secrets(served, login, caplog):
    caplog.set_level(logging.DEBUG)
    session = sign_in(served)
    call(served, "/api/stats", cookie=session)
    call(served, f"/auth/callback?code={CODE}&state=nope", cookie="rl_state=" + "n" * 30)
    call(served, "/auth/nothing?code=" + CODE)
    text = caplog.text + "".join(json.dumps(r.__dict__, default=str) for r in caplog.records)
    for secret in (USER_TOKEN, CLIENT_SECRET, SESSION_SECRET, CODE, session.split("=", 1)[1]):
        assert secret not in text


def test_the_state_comparison_is_constant_time():
    import inspect
    assert "compare_digest" in inspect.getsource(logins.Login.state_matches)
    assert "compare_digest" in inspect.getsource(logins.Login.session_login)
