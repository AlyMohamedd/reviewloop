"""Stand-ins for Claude: a mocked SDK client, and a local server for the real one."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace


def review_json(**overrides):
    review = {
        "summary": "Adds a greeting helper.",
        "findings": [
            {"file": "a.py", "line": 3, "severity": "warning", "comment": "name may be None."},
        ],
    }
    review.update(overrides)
    return json.dumps(review)


def text_block(text):
    return SimpleNamespace(type="text", text=text)


def message(*blocks, stop_reason="end_turn", stop_details=None):
    """What get_final_message returns. A string stands for a text block."""
    content = [text_block(b) if isinstance(b, str) else b for b in blocks]
    return SimpleNamespace(
        content=content, stop_reason=stop_reason, stop_details=stop_details,
        model="claude-opus-5-5",
        usage=SimpleNamespace(input_tokens=10, output_tokens=5))


class Hang:
    """A reply that never comes, until released. With `events`, the stream keeps
    sending events meanwhile."""

    def __init__(self, events=False):
        self.events = events
        self.release = threading.Event()
        self.closed = threading.Event()


class _FakeStream:
    def __init__(self, reply):
        self.reply = reply

    def __enter__(self):
        if isinstance(self.reply, BaseException):
            raise self.reply
        return self

    def __exit__(self, *exc):
        if isinstance(self.reply, Hang):
            self.reply.closed.set()

    def __iter__(self):
        if isinstance(self.reply, Hang):
            while not self.reply.release.wait(0.01):
                if self.reply.events:
                    yield SimpleNamespace(type="ping")
        else:
            yield SimpleNamespace(type="message_stop")

    def get_final_message(self):
        if isinstance(self.reply, Hang):
            return message(review_json())
        return self.reply


class FakeClaude:
    """The parts of anthropic.Anthropic that the reviewer uses. Each call takes
    the next reply: a message, an exception to raise or a Hang."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []  # the arguments of each stream() call
        self.options = []  # the arguments of each with_options() call
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self._stream))

    def with_options(self, **options):
        self.options.append(options)
        return self

    def _stream(self, **params):
        self.calls.append(params)
        assert self.replies, "unexpected extra call to Claude"
        return _FakeStream(self.replies.pop(0))


def sse_reply(text, stop_reason="end_turn"):
    """The body of a successful streamed Messages API response."""
    events = [
        {"type": "message_start", "message": {
            "id": "msg_test", "type": "message", "role": "assistant",
            "model": "claude-opus-5-5", "content": [], "stop_reason": None,
            "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 1}}},
        {"type": "content_block_start", "index": 0,
         "content_block": {"type": "thinking", "thinking": "", "signature": ""}},
        {"type": "content_block_delta", "index": 0,
         "delta": {"type": "signature_delta", "signature": "c2ln"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1,
         "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 1,
         "delta": {"type": "text_delta", "text": text}},
        {"type": "content_block_stop", "index": 1},
        {"type": "message_delta",
         "delta": {"stop_reason": stop_reason, "stop_sequence": None},
         "usage": {"output_tokens": 20}},
        {"type": "message_stop"},
    ]
    return "".join(
        f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


class MockAnthropic:
    """A local server for the real SDK client. Serves `status` and `body`."""

    def __init__(self):
        self.status = 200
        self.body = sse_reply(review_json())
        self.delay = 0.0
        self.requests = []  # (path, headers with lower-case names, decoded body)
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
                self.close_connection = True
                if mock._closing.wait(mock.delay):
                    return
                try:
                    self.send_response(mock.status)
                    self.send_header(
                        "Content-Type",
                        "text/event-stream" if mock.status == 200 else "application/json")
                    self.send_header("Content-Length", str(len(mock.body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(mock.body)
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
