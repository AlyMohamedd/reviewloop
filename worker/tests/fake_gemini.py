"""A local server that stands in for Google's Gemini API. No test needs a key or
the network."""

import json
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from fake_claude import review_json


def candidate_reply(text=None, finish="STOP", parts=None, **extra):
    """A 200 body: one candidate holding `text` (or the given `parts`)."""
    if parts is None:
        parts = [] if text is None else [{"text": text}]
    candidate = {"content": {"role": "model", "parts": parts}, "index": 0}
    if finish is not None:
        candidate["finishReason"] = finish
    body = {
        "candidates": [candidate],
        "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5,
                          "thoughtsTokenCount": 7, "totalTokenCount": 22},
        "modelVersion": "gemini-3.8-flash",
        "responseId": "r1",
    }
    body.update(extra)
    return body


def good_reply(**overrides):
    return candidate_reply(review_json(**overrides))


def error_body(status, code, *, reason=None, retry_delay=None, message="a message"):
    details = []
    if reason:
        details.append({"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": reason})
    if retry_delay:
        details.append({"@type": "type.googleapis.com/google.rpc.RetryInfo",
                        "retryDelay": retry_delay})
    return {"error": {"code": code, "message": message, "status": status, "details": details}}


@dataclass
class Reply:
    status: int = 200
    body: object = field(default_factory=good_reply)  # JSON-able, or bytes sent as they are
    headers: dict = field(default_factory=dict)
    delay: float = 0.0  # before the status line


class MockGemini:
    """Serves the queued replies in order, then `default`; or, if `route` is set,
    whatever route(body) returns. Records each request as (path, headers with
    lower-case names, decoded JSON body), and the most requests open at once."""

    def __init__(self, *replies, route=None):
        self.route = route
        self.open = self.most_open = 0
        self._lock = threading.Lock()
        self.replies = list(replies)
        self.default = Reply()
        self.requests = []
        self._closing = threading.Event()
        mock = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):
                headers = {name.lower(): value for name, value in self.headers.items()}
                sent = self.rfile.read(int(headers["content-length"]))
                mock.requests.append((self.path, headers, json.loads(sent)))
                if mock.route:
                    reply = mock.route(json.loads(sent))
                else:
                    reply = mock.replies.pop(0) if mock.replies else mock.default
                self.close_connection = True
                with mock._lock:
                    mock.open += 1
                    mock.most_open = max(mock.most_open, mock.open)
                closing = mock._closing.wait(reply.delay)
                # Counted as closed before the answer, so that the next request
                # of the same client cannot overlap with this one in the count.
                with mock._lock:
                    mock.open -= 1
                if closing:
                    return
                body = reply.body if isinstance(reply.body, bytes) \
                    else json.dumps(reply.body).encode()
                try:
                    self.send_response(reply.status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    for name, value in reply.headers.items():
                        self.send_header(name, value)
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass  # the client gave up

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"

    def __enter__(self):
        threading.Thread(target=self._server.serve_forever, args=(0.05,), daemon=True).start()
        return self

    def __exit__(self, *exc):
        self._closing.set()
        self._server.shutdown()
        self._server.server_close()
