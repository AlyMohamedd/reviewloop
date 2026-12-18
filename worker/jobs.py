"""The job contract of docs/02-spec.md, as written by the gateway."""

import json
import re
from dataclasses import MISSING, dataclass, fields

MAX_LOGGED_ID_LENGTH = 200

_NAME_PART = r"(?!\.\.?(?:/|\Z))[A-Za-z0-9_.\-]+"
_REPO = re.compile(rf"{_NAME_PART}/{_NAME_PART}")
_SHA = re.compile(r"[0-9a-fA-F]{40}")


class InvalidPayload(ValueError):
    """The stream entry does not hold a valid job."""


@dataclass(frozen=True)
class Job:
    delivery_id: str
    repo: str
    pr_number: int
    head_sha: str
    action: str
    enqueued_at: str
    # The GitHub App installation the webhook came from. Absent for repository
    # webhooks; the worker then asks GitHub for the repository's installation.
    installation_id: int | None = None
    # Not part of the payload: the consumer sets these for each delivery.
    attempt: int = 1
    last_attempt: bool = True  # if this one fails, there is no other


def is_valid_sha(value):
    """Whether value is a full 40 digit commit SHA."""
    return _SHA.fullmatch(value) is not None


def is_valid_repo(name):
    """Whether name is an "owner/name" that is safe to put in a URL path."""
    return _REPO.fullmatch(name) is not None


def _decode(raw):
    if raw is None:
        raise InvalidPayload("entry has no payload field")
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise InvalidPayload(f"payload is not valid JSON ({type(exc).__name__})") from None
    if not isinstance(data, dict):
        raise InvalidPayload("payload is not a JSON object")
    return data


def parse_job(raw):
    """Turn the raw bytes of the payload field into a Job."""
    data = _decode(raw)
    values = {field.name: data.get(field.name) for field in fields(Job)
              if field.default is MISSING}
    for name, value in values.items():
        if name == "pr_number":
            valid = type(value) is int and value > 0
        else:
            valid = isinstance(value, str) and value != ""
            if valid and name == "repo":
                valid = is_valid_repo(value)
            if valid and name == "head_sha":
                valid = _SHA.fullmatch(value) is not None
        if not valid:
            # The value is left out: it is untrusted and ends up in logs.
            raise InvalidPayload(f"missing or invalid field: {name}")
    installation = data.get("installation_id")
    if installation is not None and not (type(installation) is int and installation > 0):
        raise InvalidPayload("invalid field: installation_id")
    return Job(**values, installation_id=installation)


def delivery_id_of(raw):
    """Best-effort delivery ID for log lines, even if the payload is invalid."""
    try:
        value = _decode(raw).get("delivery_id")
    except InvalidPayload:
        value = None
    if isinstance(value, str) and value:
        return value[:MAX_LOGGED_ID_LENGTH]
    return "unknown"
