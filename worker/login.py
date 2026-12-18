"""Dashboard login with GitHub (ticket M2-GA-2): the OAuth web flow and the
signed session cookie. Standard library only; used by api.py.

The user's GitHub token is used for one request (who is this?) and then dropped:
it is never stored, logged or sent to the browser. Every failure toward the
caller is generic; nothing from GitHub's answers is repeated.
"""

import hashlib
import hmac
import json
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request

# Registered with the GitHub App (docs/07-github-app-todo.md). A constant: the
# page must be opened at exactly this address for the state cookie to come back.
REDIRECT_URI = "http://127.0.0.1:3000/auth/callback"
AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
TOKEN_URL = "https://github.com/login/oauth/access_token"
USER_URL = "https://api.github.com/user"

STATE_COOKIE = "rl_state"
SESSION_COOKIE = "rl_session"
STATE_SECONDS = 600
SESSION_SECONDS = 8 * 3600
TIMEOUT_SECONDS = 5.0
MAX_ANSWER_BYTES = 65536
MIN_SECRET_LENGTH = 16
_PLACEHOLDER = "change-me"

# What GitHub allows in a login, so that nothing else ever enters a cookie.
_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
_CODE = re.compile(r"[\x21-\x7e]{1,256}")
_STATE = re.compile(r"[A-Za-z0-9_-]{16,128}")


class LoginFailed(Exception):
    """Something went wrong talking to GitHub. Carries no text of its own."""


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # never send a token or the client secret anywhere else


def usable_secret(value):
    """The session secret, or "" (login disabled) for none, the public
    placeholder or a value too short to sign with."""
    value = (value or "").strip()
    if value.startswith(_PLACEHOLDER) or len(value) < MIN_SECRET_LENGTH:
        return ""
    return value


def parse_logins(value):
    """Comma separated logins, lower case. Empty means nobody."""
    return frozenset(part.strip().lower() for part in (value or "").split(",") if part.strip())


def cookie_value(header, name):
    """One cookie out of a Cookie header, or None."""
    for part in (header or "").split(";"):
        key, sep, value = part.strip().partition("=")
        if sep and key == name:
            return value
    return None


def set_cookie(name, value, path, max_age):
    # HttpOnly and SameSite=Lax; no Secure, because the dashboard is served over
    # plain http on 127.0.0.1 (a Secure cookie would never come back).
    expires = "; Expires=Thu, 01 Jan 1970 00:00:00 GMT" if max_age == 0 else ""
    return f"{name}={value}; Path={path}; Max-Age={max_age}{expires}; HttpOnly; SameSite=Lax"


class Login:
    def __init__(self, client_id="", client_secret="", session_secret="", allowed=(), *,
                 redirect_uri=REDIRECT_URI, authorize_url=AUTHORIZE_URL, token_url=TOKEN_URL,
                 user_url=USER_URL, timeout=TIMEOUT_SECONDS, clock=time.time):
        self.client_id = client_id.strip()
        self.client_secret = client_secret.strip()
        self.session_secret = usable_secret(session_secret)
        self.allowed = frozenset(name.lower() for name in allowed)  # may be replaced at runtime
        self.redirect_uri, self.timeout, self.clock = redirect_uri, timeout, clock
        self.authorize_url, self.token_url, self.user_url = authorize_url, token_url, user_url

    @classmethod
    def from_environ(cls, env):
        return cls(env.get("GITHUB_APP_CLIENT_ID", ""), env.get("GITHUB_APP_CLIENT_SECRET", ""),
                   env.get("SESSION_SECRET", ""), parse_logins(env.get("DASHBOARD_ALLOWED_LOGINS")))

    @property
    def enabled(self):
        """Sessions need the secret; signing in also needs the client ID and secret."""
        return bool(self.session_secret and self.client_id and self.client_secret)

    # The session cookie: login.expiry.signature

    def _sign(self, login, expires):
        message = f"v1|{login}|{expires}".encode()
        return hmac.new(self.session_secret.encode(), message, hashlib.sha256).hexdigest()

    def new_session(self, login):
        expires = int(self.clock()) + SESSION_SECONDS
        return f"{login}.{expires}.{self._sign(login, expires)}"

    def session_login(self, value):
        """The login of a valid, unexpired session cookie that is still on the
        allowlist, else None. Checked on every request."""
        if not self.session_secret or not value or len(value) > 200:
            return None
        parts = value.split(".")
        if len(parts) != 3:
            return None
        login, expires, signature = parts
        if not _LOGIN.fullmatch(login) or not expires.isdigit() or len(expires) > 12:
            return None
        if not hmac.compare_digest(signature.encode("latin-1", "replace"),
                                   self._sign(login, int(expires)).encode()):
            return None
        if int(expires) <= self.clock() or login.lower() not in self.allowed:
            return None
        return login

    # The OAuth web flow

    def authorization(self):
        """(url to send the browser to, state to keep in a cookie)."""
        state = secrets.token_urlsafe(32)
        query = urllib.parse.urlencode({"client_id": self.client_id,
                                        "redirect_uri": self.redirect_uri, "state": state})
        return f"{self.authorize_url}?{query}", state

    @staticmethod
    def state_matches(cookie, presented):
        if not cookie or not presented or not _STATE.fullmatch(cookie):
            return False
        return hmac.compare_digest(cookie.encode(), presented.encode("utf-8", "replace"))

    def login_of(self, code):
        """Trades the code for the user's login. The user token lives in this
        function only."""
        if not _CODE.fullmatch(code or ""):
            raise LoginFailed
        body = urllib.parse.urlencode({
            "client_id": self.client_id, "client_secret": self.client_secret, "code": code,
            "redirect_uri": self.redirect_uri}).encode()
        answer = self._call(urllib.request.Request(
            self.token_url, data=body, method="POST",
            headers={"Accept": "application/json", "User-Agent": "reviewloop",
                     "Content-Type": "application/x-www-form-urlencoded"}))
        token = answer.get("access_token") if isinstance(answer, dict) else None
        if not isinstance(token, str) or not token or not _CODE.fullmatch(token):
            raise LoginFailed
        user = self._call(urllib.request.Request(
            self.user_url, method="GET",
            headers={"Accept": "application/json", "User-Agent": "reviewloop",
                     "Authorization": f"Bearer {token}"}))
        del token
        name = user.get("login") if isinstance(user, dict) else None
        if not isinstance(name, str) or not _LOGIN.fullmatch(name):
            raise LoginFailed
        return name

    def _call(self, request):
        opener = urllib.request.build_opener(_NoRedirects)
        try:
            with opener.open(request, timeout=self.timeout) as response:
                data = response.read(MAX_ANSWER_BYTES + 1)
        except (OSError, urllib.error.URLError, ValueError):
            raise LoginFailed from None
        if len(data) > MAX_ANSWER_BYTES:
            raise LoginFailed
        try:
            return json.loads(data)
        except ValueError:
            raise LoginFailed from None
