"""Structured JSON logs, per-job log context and secret redaction."""

import collections
import contextlib
import contextvars
import json
import logging
import os
import re
import sys
import time
from urllib.parse import unquote, urlsplit

REDACTED = "[REDACTED]"
MAX_ERROR_LENGTH = 1000
SECRET_VARIABLES = ("GITHUB_TOKEN", "ANTHROPIC_API_KEY", "GEMINI_API_KEY",
                    "WEBHOOK_SECRET", "REDIS_PASSWORD",
                    "POSTGRES_PASSWORD", "DASHBOARD_TOKEN", "GITHUB_APP_CLIENT_SECRET",
                    "SESSION_SECRET")

_PATTERNS = [
    (re.compile(r"gh[pousr]_[A-Za-z0-9]{10,}"), REDACTED),
    (re.compile(r"github_pat_[A-Za-z0-9_]{20,}"), REDACTED),
    # A JWT (the app's, as signed for GitHub) and a PEM private key.
    (re.compile(r"eyJ[A-Za-z0-9_\-]{5,}\.[A-Za-z0-9_\-]{5,}\.[A-Za-z0-9_\-]*"), REDACTED),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
                re.DOTALL), REDACTED),
    (re.compile(r"sk-ant-[A-Za-z0-9_\-]+"), REDACTED),
    # Google API keys, such as a Gemini key.
    (re.compile(r"AIza[A-Za-z0-9_\-]{20,}"), REDACTED),
    # Header values, as text or inside a printed dict.
    (re.compile(
        r"""((?:authorization|x-api-key|x-goog-api-key)['"]?\s*[:=]\s*(?:b(?=['"]))?['"]?)"""
        r"""(?:(?:bearer|token|basic)\s+)?[^\s'",}]+""", re.IGNORECASE), r"\1" + REDACTED),
    (re.compile(r"\b(bearer\s+)[A-Za-z0-9._~+/=\-]+", re.IGNORECASE), r"\1" + REDACTED),
    # Credentials in URLs.
    (re.compile(r"""\b([a-z][a-z0-9+.\-]{0,20}://)[^\s/'"]*@""", re.IGNORECASE),
     r"\1" + REDACTED + "@"),
    (re.compile(r"""([?&](?:password|token|key)=)[^&\s'"]+""", re.IGNORECASE), r"\1" + REDACTED),
]


# Secrets made while running (installation tokens, JWTs), most recent last. A
# bounded list: only what a log line or error could still quote.
_runtime_secrets = collections.deque(maxlen=64)


def register_secret(value):
    """Have redact() remove value too, wherever it appears."""
    if isinstance(value, str) and len(value) >= 4 and value not in _runtime_secrets:
        _runtime_secrets.append(value)


def _configured_secrets():
    secrets = [os.environ.get(name, "") for name in SECRET_VARIABLES] + list(_runtime_secrets)
    try:
        password = urlsplit(os.environ.get("REDIS_URL", "")).password or ""
        secrets += [password, unquote(password)]
    except ValueError:
        pass
    # Very short values would mangle ordinary text. Longest first, so that a
    # secret containing another one is removed whole.
    return sorted((s for s in secrets if len(s) >= 4), key=len, reverse=True)


def redact(text):
    for secret in _configured_secrets():
        text = text.replace(secret, REDACTED)
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def error_text(exc):
    """A bounded, redacted description of an exception, without the traceback."""
    name = type(exc).__name__
    try:
        message = str(exc)
    except Exception:
        message = ""
    text = f"{name}: {message}" if message else name
    # Redact first: truncating could cut a secret into an unrecognisable piece.
    return redact(text)[:MAX_ERROR_LENGTH]


_job_fields = contextvars.ContextVar("job_fields", default=None)


@contextlib.contextmanager
def job_context(**fields):
    """Add fields to every log record made inside the block, by any logger."""
    token = _job_fields.set(fields)
    try:
        yield
    finally:
        _job_fields.reset(token)


_default_factory = logging.getLogRecordFactory()


def _record_factory(*args, **kwargs):
    record = _default_factory(*args, **kwargs)
    record.__dict__.update(_job_fields.get() or {})
    return record


logging.setLogRecordFactory(_record_factory)

_STANDARD_ATTRIBUTES = frozenset(vars(logging.makeLogRecord({}))) | {"message", "asctime", "taskName"}


class JsonFormatter(logging.Formatter):
    """One JSON object per line, with the same core keys as the gateway."""

    def format(self, record):
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created))
        line = {
            "time": f"{stamp}.{int(record.msecs):03d}Z",
            "level": record.levelname,
            "msg": redact(record.getMessage()),
            "logger": record.name,
        }
        for key, value in vars(record).items():
            if key in _STANDARD_ATTRIBUTES or key in line:
                continue
            if not isinstance(value, (bool, int, float, type(None))):
                value = redact(str(value))
            line[key] = value
        if record.exc_info:
            line["exception"] = redact(self.formatException(record.exc_info))
        return json.dumps(line)


def setup_logging(level=logging.INFO):
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=level, handlers=[handler], force=True)
    logging.captureWarnings(True)
