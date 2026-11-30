"""Recursive redaction and JSON logging.

Candidate data is personal data. Logs never carry email addresses, phone numbers, CV content, raw
partner payloads or credentials. Redaction works on two levels: values under sensitive keys are
replaced outright, and every remaining string is scanned for email, phone and long base64 shapes,
so a value that slips into a free-text message is still masked.
"""

import json
import logging
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

REDACTED = "[REDACTED]"

_SENSITIVE_KEY = re.compile(
    r"(authorization|cookie|password|passwd|secret|token|api[_-]?key|credential|signature|"
    r"email|phone|mobile|payload|content|resume|cv|raw|body|name)",
    re.IGNORECASE,
)
# Keys that look sensitive to the pattern above but carry only identifiers or labels.
_SAFE_KEYS = frozenset(
    {
        "app_name",
        "command_type",
        "content_type",
        "logger",
        "provider",
        "role",
        "subject_type",
        "table_name",
    }
)
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE = re.compile(r"(?<![\w-])\+?\d[\d ()-]{7,}\d(?![\w-])")
_BASE64_BLOB = re.compile(r"[A-Za-z0-9+/_-]{120,}={0,2}")


def redact_text(value: str) -> str:
    value = _EMAIL.sub(REDACTED, value)
    value = _BASE64_BLOB.sub(REDACTED, value)
    return _PHONE.sub(REDACTED, value)


def redact(value: Any, *, key: str | None = None) -> Any:
    """Return a copy of ``value`` with sensitive keys and value shapes masked."""

    if key is not None and key not in _SAFE_KEYS and _SENSITIVE_KEY.search(key):
        return REDACTED
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, bytes | bytearray | memoryview):
        return REDACTED
    if isinstance(value, Mapping):
        return {str(k): redact(v, key=str(k)) for k, v in value.items()}
    if isinstance(value, Sequence):
        return [redact(item) for item in value]
    return value


_STANDARD_RECORD_FIELDS = frozenset(
    vars(logging.LogRecord("", 0, "", 0, "", None, None)).keys() | {"message", "asctime"}
)


class RedactingJsonFormatter(logging.Formatter):
    """One JSON object per line, with every field passed through :func:`redact`."""

    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        extras = {k: v for k, v in vars(record).items() if k not in _STANDARD_RECORD_FIELDS}
        entry.update(extras)
        if record.exc_info and record.exc_info[0] is not None:
            # The exception type is safe; its message and traceback may carry candidate data.
            entry["exception_type"] = record.exc_info[0].__name__
        return json.dumps(redact(entry), default=str, sort_keys=True)


def configure_json_logging(level: str) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(RedactingJsonFormatter())
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        logger.handlers = []
        logger.propagate = True
