"""How the worker authenticates to GitHub (ticket M2-GA-1).

Two modes. With GITHUB_APP_ID and a private key the worker is a GitHub App: it
signs a short-lived JWT, exchanges it for an installation token, caches that
until shortly before it expires, and uses it for every GitHub call. With only
GITHUB_TOKEN it uses that token, as before. The app wins when both are set.

A half-configured app is a startup error (AppConfigError), never a silent
fallback. Nothing here logs or puts into an error message a key, a JWT or a
token: only statuses and exception type names.

The key file is mounted read-only at KEY_PATH, in the worker's container only.
An empty file there (the placeholder that compose mounts when no key is
configured) means "no key".
"""

import collections
import json
import logging
import os
import re
import threading
import time
from datetime import datetime

import jwt
import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from urllib3.exceptions import HTTPError

import logs
from diff_fetcher import API_URL, API_VERSION, rate_limit_headers

KEY_PATH = "/run/secrets/github-app.pem"

JWT_BACKDATE = 60  # seconds: iat is this far in the past, for clock drift
JWT_LIFETIME = 8 * 60  # seconds from now to exp; GitHub allows 10 minutes, we use less
REFRESH_MARGIN = 5 * 60  # a token with less left than this is replaced

# Seconds. Each request has its own timeouts; together, the requests one job
# makes to authenticate (installation lookup, token exchange, bot lookup) share
# BUDGET, checked before each request, so the last may start just before it ends.
# A refresh after a 401 gets one more request's worth. All of this happens before
# the review, inside the job's 40 seconds, and a warm worker makes none.
CONNECT_TIMEOUT = 2
READ_TIMEOUT = 3
BUDGET = 8
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_CACHED_REPOS = 1000

_ID = re.compile(r"[1-9][0-9]{0,18}")
_TOKEN = re.compile(r"[\x21-\x7e]{1,4096}")

log = logging.getLogger("worker")


class AppConfigError(RuntimeError):
    """The app's settings are incomplete or unusable. The worker must not start."""


class AuthError(RuntimeError):
    """GitHub would not give the worker a token. The job should be retried."""


# Bearer auth, as diff_fetcher does it: passed as `auth` so that requests never
# takes credentials from a netrc file.
def _bearer(token):
    def authorize(request):
        request.headers["Authorization"] = f"Bearer {token}"
        return request

    return authorize


def _load_key(pem):
    """The private key from the text of a PEM file. Errors name no content."""
    try:
        key = serialization.load_pem_private_key(pem.encode(), password=None)
    except Exception as exc:  # the library's messages are not guaranteed key-free
        raise AppConfigError(
            f"the GitHub App private key cannot be read as a PEM key ({type(exc).__name__})"
        ) from None
    if not isinstance(key, rsa.RSAPrivateKey):
        raise AppConfigError("the GitHub App private key is not an RSA key")
    return key


class GitHubApp:
    """The app's identity: signs JWTs and keeps installation tokens."""

    def __init__(self, app_id, key, *, base_url=API_URL, clock=time.time):
        self.app_id = app_id
        self.base_url = base_url
        self._key = key
        self._clock = clock  # epoch seconds
        self._lock = threading.RLock()
        self._tokens = {}  # installation id -> (token, epoch second it expires)
        self._installations = {}  # lower-case "owner/name" -> installation id
        self._slug = None
        self._recent_jwts = collections.deque(maxlen=16)

    # JWT

    def make_jwt(self):
        now = int(self._clock())
        token = jwt.encode({"iat": now - JWT_BACKDATE, "exp": now + JWT_LIFETIME,
                            "iss": str(self.app_id)}, self._key, algorithm="RS256")
        logs.register_secret(token)
        return token

    # Requests

    def _call(self, method, path, bearer, expected, what, give_up_at):
        """The decoded JSON answer of one request. Raises AuthError."""
        if time.monotonic() > give_up_at:
            raise AuthError(f"out of time before the request for the {what}")
        send = requests.post if method == "POST" else requests.get
        try:
            with send(
                f"{self.base_url}{path}",
                headers={"Accept": "application/vnd.github+json",
                         "X-GitHub-Api-Version": API_VERSION,
                         "User-Agent": "reviewloop-worker"},
                auth=_bearer(bearer),
                timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
                # Credentials go to the API URL and nowhere else.
                allow_redirects=False,
                stream=True,
            ) as response:
                status = response.status_code
                if status != expected:
                    limits = rate_limit_headers(response)
                    if limits is not None:
                        raise AuthError(f"GitHub rate limit reached: HTTP {status}")
                    hint = ""
                    if status in (401, 403):
                        hint = " (check GITHUB_APP_ID and the private key)"
                    elif status == 404:
                        hint = " (is the app installed on this repository?)"
                    raise AuthError(f"GitHub returned HTTP {status} to the {what}{hint}")
                data = response.raw.read(MAX_RESPONSE_BYTES + 1, decode_content=True)
        except (requests.RequestException, HTTPError, OSError) as exc:
            raise AuthError(f"GitHub request failed: {type(exc).__name__}") from None
        if len(data) > MAX_RESPONSE_BYTES:
            raise AuthError(f"GitHub's answer to the {what} is too large")
        try:
            decoded = json.loads(data)
        except (ValueError, RecursionError):
            raise AuthError(f"GitHub's answer to the {what} is not JSON") from None
        if not isinstance(decoded, dict):
            raise AuthError(f"GitHub's answer to the {what} is not usable")
        return decoded

    # Installation

    def installation_id(self, repo, known, give_up_at):
        """The installation to act as: the one the webhook named (known), or the
        one the app has on the repository, found once and remembered."""
        if known is not None:
            return known
        key = repo.lower()
        with self._lock:
            if key in self._installations:
                return self._installations[key]
            answer = self._call("GET", f"/repos/{repo}/installation", self.make_jwt(), 200,
                                "app's installation on the repository", give_up_at)
            found = answer.get("id")
            if type(found) is not int or found <= 0:
                raise AuthError("GitHub's answer about the installation is not usable")
            if len(self._installations) >= MAX_CACHED_REPOS:
                self._installations.clear()
            self._installations[key] = found
            return found

    def installation_token(self, installation, give_up_at):
        """A token for the installation, from the cache unless it is within
        REFRESH_MARGIN of expiring."""
        with self._lock:
            cached = self._tokens.get(installation)
            if cached and cached[1] - self._clock() > REFRESH_MARGIN:
                return cached[0]
            answer = self._call("POST", f"/app/installations/{installation}/access_tokens",
                                self.make_jwt(), 201, "installation token", give_up_at)
            token, expires = answer.get("token"), answer.get("expires_at")
            if not (isinstance(token, str) and _TOKEN.fullmatch(token)):
                raise AuthError("GitHub's answer about the installation token is not usable")
            logs.register_secret(token)
            try:
                expires_at = datetime.fromisoformat(expires).timestamp()
            except (TypeError, ValueError):
                raise AuthError("GitHub's answer about the token's expiry is not usable") from None
            self._tokens[installation] = (token, expires_at)
            return token

    def invalidate(self, installation, token):
        """Forget a token GitHub refused, unless it was replaced already."""
        with self._lock:
            cached = self._tokens.get(installation)
            if cached and cached[0] == token:
                del self._tokens[installation]

    def bot_login(self, give_up_at):
        """The login the app's comments have: "<slug>[bot]"."""
        with self._lock:
            if self._slug is None:
                answer = self._call("GET", "/app", self.make_jwt(), 200, "app's identity",
                                    give_up_at)
                slug = answer.get("slug")
                if not (isinstance(slug, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9\-_]*", slug)):
                    raise AuthError("GitHub's answer about the app's identity is not usable")
                self._slug = slug
            return f"{self._slug}[bot]"


def is_unauthorized(exc):
    """Whether the fetcher or the poster raised exc for an HTTP 401."""
    return getattr(exc, "unauthorized", False)


class TokenCredentials:
    """GITHUB_TOKEN mode."""

    is_app = False

    def __init__(self, token):
        self._token = token.strip()

    @property
    def available(self):
        return bool(self._token)

    def token(self):
        return self._token

    def refresh(self, rejected):
        return False  # nothing to fetch: the token is the owner's to replace

    def reject(self, rejected):
        pass


class AppCredentials:
    """What one job uses in app mode: the installation token, pinned for the job
    so that writing the comment makes no request of its own."""

    is_app = True
    available = True

    def __init__(self, app, job):
        self._app = app
        self._repo = job.repo
        self._known = getattr(job, "installation_id", None)
        self._give_up_at = time.monotonic() + BUDGET
        self._installation = None
        self._token = None
        self._refreshed = False

    def token(self):
        if self._token is None:
            if self._installation is None:
                self._installation = self._app.installation_id(
                    self._repo, self._known, self._give_up_at)
            self._token = self._app.installation_token(self._installation, self._give_up_at)
        return self._token

    def refresh(self, rejected):
        """After a 401: drop the token and get another, once per job. Reports
        whether there is a new token to try."""
        if self._refreshed:
            return False
        self._refreshed = True
        self.reject(rejected)
        self._give_up_at = max(self._give_up_at, time.monotonic()) + CONNECT_TIMEOUT + READ_TIMEOUT
        return True

    def reject(self, rejected):
        """Forget a token that GitHub refused, so that the next job gets a new one."""
        if self._installation is not None:
            self._app.invalidate(self._installation, rejected)
        self._token = None

    def bot_login(self):
        return self._app.bot_login(self._give_up_at)


def with_refresh(credentials, call):
    """call(token); after a 401 in app mode, once, with a fresh token."""
    token = credentials.token()
    try:
        return call(token)
    except Exception as exc:
        if not is_unauthorized(exc) or not credentials.refresh(token):
            raise
    log.warning("GitHub refused the installation token (401), so a new one is fetched")
    return call(credentials.token())


# The app of this process

_app = None


def set_app(app):
    global _app
    _app = app


def current_app():
    return _app


def credentials(job):
    """The credentials for a job: the app's if configured, else GITHUB_TOKEN."""
    if _app is not None:
        return AppCredentials(_app, job)
    return TokenCredentials(os.environ.get("GITHUB_TOKEN", ""))


def _read_key_file(path):
    """The text of the key file, "" for an empty one, or None if missing."""
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read(64 * 1024).strip()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        raise AppConfigError(
            f"the GitHub App private key file at {path} cannot be read ({type(exc).__name__}); "
            "check that GITHUB_APP_PRIVATE_KEY_PATH points to a readable file") from None


def load_from_environment(key_path=None, *, base_url=API_URL, clock=time.time):
    """The configured GitHubApp, or None when the app is not configured at all.
    Raises AppConfigError for anything in between."""
    key_path = key_path or KEY_PATH
    app_id = os.environ.get("GITHUB_APP_ID", "").strip()
    pem = _read_key_file(key_path) if app_id else _peek_key_file(key_path)
    if not app_id:
        if pem:
            raise AppConfigError(
                "a GitHub App private key is mounted but GITHUB_APP_ID is not set")
        return None
    if not _ID.fullmatch(app_id):
        raise AppConfigError("GITHUB_APP_ID must be a number")
    if pem is None:
        raise AppConfigError(
            "GITHUB_APP_ID is set but the private key file is missing; "
            "set GITHUB_APP_PRIVATE_KEY_PATH in .env")
    if not pem:
        raise AppConfigError(
            "GITHUB_APP_ID is set but the private key file is empty; "
            "set GITHUB_APP_PRIVATE_KEY_PATH in .env")
    app = GitHubApp(int(app_id), _load_key(pem), base_url=base_url, clock=clock)
    try:
        app.make_jwt()  # fails here, not in the first job, if the key cannot sign
    except Exception as exc:
        raise AppConfigError(
            f"the GitHub App private key cannot sign ({type(exc).__name__})") from None
    return app


def _peek_key_file(path):
    # Without an app ID an unreadable or absent file is simply "no key".
    try:
        return _read_key_file(path)
    except AppConfigError:
        return None


def setup(key_path=None):
    """Called once at startup. Returns the app or None; raises AppConfigError."""
    app = load_from_environment(key_path)
    set_app(app)
    if app is not None:
        has_token = bool(os.environ.get("GITHUB_TOKEN", "").strip())
        log.info("GitHub App authentication is on" +
                 ("; GITHUB_TOKEN is set too and is not used" if has_token else ""),
                 extra={"app_id": app.app_id})
    return app
