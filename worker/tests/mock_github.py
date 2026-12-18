"""A local HTTP server that stands in for the GitHub API."""

import json
import re
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

_COMMENTS_PATH = re.compile(r"/repos/[^/]+/[^/]+/issues/\d+/comments")
_COMMENT_PATH = re.compile(r"/repos/[^/]+/[^/]+/issues/comments/(\d+)")
_PULL_PATH = re.compile(r"/repos/[^/]+/[^/]+/pulls/\d+")
_REPO_INSTALLATION_PATH = re.compile(r"/repos/[^/]+/[^/]+/installation")
_EXCHANGE_PATH = re.compile(r"/app/installations/(\d+)/access_tokens")


@dataclass
class Reply:
    status: int = 200
    body: bytes = b""
    headers: dict = field(default_factory=dict)
    content_type: str = "application/vnd.github.diff; charset=utf-8"
    declared_length: int = None  # set larger than the body to cut a response short
    chunked: bool = False
    delay: float = 0.0  # before the status line
    trickle: float = 0.0  # pause between small pieces of the body


class MockGitHub:
    """Serves `reply` to every GET and `post_reply` to every POST, and records
    what was asked.

    A GET of a pull request that asks for JSON reports `head_sha` as its head (or
    `pull_reply`). A PATCH of a stored comment replaces its body and is answered
    200, of any other 404; `patch_reply` overrides the answer (only a 200 stores
    the body) and `drop_patch_reply` closes the connection after storing.

    Two GET paths are modelled: `/user` (the token's owner, `user`, or
    `user_reply`) and an issue's comments (the stored `comments`, paginated by
    per_page and page with a Link header, or `list_reply`). A POST answered 201
    stores a comment authored by `user`; with `drop_post_reply` the connection
    is closed after storing it, as with a lost reply.

    GitHub App endpoints (M2-GA-1), recorded apart from the above, in
    `app_requests` (GET /app, GET /repos/o/n/installation) and `exchanges`
    (POST /app/installations/N/access_tokens, with the body-less request's
    headers): they answer `app_slug`, `repo_installation` and a new token
    "ghs_..." each time (`issued` counts them, `token_expires` is their expiry),
    or `app_reply`, `installation_reply`, `exchange_reply`. A request carrying a
    token in `revoked` is answered 401, whatever the path."""

    def __init__(self):
        self.reply = Reply()
        self.requests = []  # GETs: (path, headers with lower-case names)
        self.post_reply = Reply(status=201, body=b'{"id": 1}', content_type="application/json")
        self.posts = []  # (path, headers with lower-case names, body bytes)
        self.user = {"id": 1000, "login": "reviewloop-bot"}
        self.user_reply = None
        self.comments = []  # dicts as GitHub returns them
        self.list_reply = None
        self.max_per_page = 100
        self.drop_post_reply = False
        self.head_sha = "a" * 40
        self.pull_reply = None
        self.patches = []  # (path, headers with lower-case names, body bytes)
        self.patch_reply = None
        self.drop_patch_reply = False
        self.app_slug = "reviewloop-app"
        self.repo_installation = 777
        self.app_requests = []  # (path, headers with lower-case names)
        self.exchanges = []  # (installation id, headers with lower-case names)
        self.app_reply = None
        self.installation_reply = None
        self.exchange_reply = None
        self.issued = 0
        self.token_expires = "2099-01-01T00:00:00Z"
        self.revoked = set()
        self._closing = threading.Event()
        mock = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                headers = {name.lower(): value for name, value in self.headers.items()}
                app_path = (self.path == "/app"
                            or _REPO_INSTALLATION_PATH.fullmatch(self.path.split("?")[0]))
                (mock.app_requests if app_path else mock.requests).append((self.path, headers))
                self.close_connection = True
                try:
                    mock._send(self, mock._unauthorized(headers) or mock._route(self.path, headers))
                except OSError:
                    pass  # the client gave up

            def do_POST(self):
                headers = {name.lower(): value for name, value in self.headers.items()}
                body = self.rfile.read(int(headers.get("content-length", 0)))
                self.close_connection = True
                exchange = _EXCHANGE_PATH.fullmatch(self.path)
                if exchange:
                    mock.exchanges.append((int(exchange[1]), headers))
                    try:
                        mock._send(self, mock._exchange())
                    except OSError:
                        pass
                    return
                mock.posts.append((self.path, headers, body))
                denied = mock._unauthorized(headers)
                if denied:
                    try:
                        mock._send(self, denied)
                    except OSError:
                        pass
                    return
                if mock.post_reply.status == 201:
                    # Like GitHub's, a new ID is higher than every earlier one.
                    ids = [c["id"] for c in mock.comments if isinstance(c, dict) and "id" in c]
                    mock.comments.append({"id": max(ids, default=5000) + 1, "user": mock.user,
                                          "body": json.loads(body)["body"]})
                if mock.drop_post_reply:
                    return  # nothing is sent: the connection is closed
                try:
                    mock._send(self, mock.post_reply)
                except OSError:
                    pass  # the client gave up

        def do_patch(handler):
            headers = {name.lower(): value for name, value in handler.headers.items()}
            body = handler.rfile.read(int(headers.get("content-length", 0)))
            mock.patches.append((handler.path, headers, body))
            handler.close_connection = True
            denied = mock._unauthorized(headers)
            if denied:
                try:
                    mock._send(handler, denied)
                except OSError:
                    pass
                return
            found = _COMMENT_PATH.fullmatch(handler.path)
            stored = next((c for c in mock.comments if isinstance(c, dict)
                           and found and c.get("id") == int(found[1])), None)
            reply = mock.patch_reply or Reply(
                status=200 if stored else 404, body=b"{}", content_type="application/json")
            if stored and reply.status == 200:
                stored["body"] = json.loads(body)["body"]
            if mock.drop_patch_reply:
                return
            try:
                mock._send(handler, reply)
            except OSError:
                pass  # the client gave up

        Handler.do_PATCH = do_patch

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"

    def _unauthorized(self, headers):
        token = headers.get("authorization", "").removeprefix("Bearer ")
        if token in self.revoked:
            return Reply(status=401, body=b'{"message": "Bad credentials"}',
                         content_type="application/json")
        return None

    def _exchange(self):
        if self.exchange_reply:
            return self.exchange_reply
        self.issued += 1
        token = f"ghs_{self.issued:04d}" + "x" * 30
        return Reply(status=201, content_type="application/json", body=json.dumps(
            {"token": token, "expires_at": self.token_expires}).encode())

    def _route(self, target, headers):
        url = urlsplit(target)
        if url.path == "/app":
            return self.app_reply or Reply(
                body=json.dumps({"slug": self.app_slug, "id": 1}).encode(),
                content_type="application/json")
        if _REPO_INSTALLATION_PATH.fullmatch(url.path):
            return self.installation_reply or Reply(
                body=json.dumps({"id": self.repo_installation}).encode(),
                content_type="application/json")
        if _PULL_PATH.fullmatch(url.path) and headers.get("accept", "").endswith("+json"):
            return self.pull_reply or Reply(
                body=json.dumps({"head": {"sha": self.head_sha}}).encode(),
                content_type="application/json")
        if url.path == "/user":
            return self.user_reply or Reply(
                body=json.dumps(self.user).encode(), content_type="application/json")
        if _COMMENTS_PATH.fullmatch(url.path):
            return self.list_reply or self._comments_page(url)
        return self.reply

    def _comments_page(self, url):
        query = parse_qs(url.query)
        size = min(int(query.get("per_page", ["30"])[0]), self.max_per_page)
        page = int(query.get("page", ["1"])[0])
        shown = self.comments[(page - 1) * size:page * size]
        headers = {}
        if page * size < len(self.comments):
            headers["Link"] = (f'<{self.url}{url.path}?per_page={size}&page={page + 1}>; '
                               'rel="next"')
        return Reply(body=json.dumps(shown).encode(), headers=headers,
                     content_type="application/json")

    def _send(self, handler, reply):
        if self._closing.wait(reply.delay):
            return
        handler.send_response(reply.status)
        handler.send_header("Content-Type", reply.content_type)
        handler.send_header("Connection", "close")
        for name, value in reply.headers.items():
            handler.send_header(name, value)
        if reply.chunked:
            handler.send_header("Transfer-Encoding", "chunked")
        else:
            length = reply.declared_length
            handler.send_header(
                "Content-Length", str(len(reply.body) if length is None else length))
        handler.end_headers()

        size = 8 if reply.trickle else 7001  # odd, to split file headers apart
        for start in range(0, len(reply.body), size):
            piece = reply.body[start:start + size]
            if reply.chunked:
                piece = b"%x\r\n%s\r\n" % (len(piece), piece)
            handler.wfile.write(piece)
            handler.wfile.flush()
            if self._closing.wait(reply.trickle):
                return
        # A chunked response with declared_length set is left unterminated.
        if reply.chunked and reply.declared_length is None:
            handler.wfile.write(b"0\r\n\r\n")

    def __enter__(self):
        threading.Thread(target=self._server.serve_forever, args=(0.05,), daemon=True).start()
        return self

    def __exit__(self, *exc):
        self._closing.set()
        self._server.shutdown()
        self._server.server_close()
