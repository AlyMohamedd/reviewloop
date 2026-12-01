"""A local HTTP server that stands in for the GitHub API."""

import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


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
    what was asked."""

    def __init__(self):
        self.reply = Reply()
        self.requests = []  # GETs: (path, headers with lower-case names)
        self.post_reply = Reply(status=201, body=b'{"id": 1}', content_type="application/json")
        self.posts = []  # (path, headers with lower-case names, body bytes)
        self._closing = threading.Event()
        mock = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                headers = {name.lower(): value for name, value in self.headers.items()}
                mock.requests.append((self.path, headers))
                self.close_connection = True
                try:
                    mock._send(self, mock.reply)
                except OSError:
                    pass  # the client gave up

            def do_POST(self):
                headers = {name.lower(): value for name, value in self.headers.items()}
                body = self.rfile.read(int(headers.get("content-length", 0)))
                mock.posts.append((self.path, headers, body))
                self.close_connection = True
                try:
                    mock._send(self, mock.post_reply)
                except OSError:
                    pass  # the client gave up

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"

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
