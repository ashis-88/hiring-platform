"""Typed field readers for partner payloads.

Partner JSON is untrusted. These helpers read one field and raise :class:`MappingError` naming the
field (never its value) when the type is wrong, so a quarantine reason says what broke without
copying personal data into it.
"""

import json
from collections.abc import Callable
from typing import Any

from pydantic import ValidationError

from hiring_platform.sourcing.errors import MappingError, WebhookPayloadError


def text(raw: dict[str, Any], key: str, *, required: bool = False) -> str | None:
    value = raw.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise MappingError(f"missing_field:{key}")
        return None
    if not isinstance(value, str):
        raise MappingError(f"invalid_type:{key}")
    return value


def integer(raw: dict[str, Any], key: str) -> int | None:
    value = raw.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise MappingError(f"invalid_type:{key}")
    result: int = value
    return result


def number(raw: dict[str, Any], key: str) -> int | float | None:
    value = raw.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise MappingError(f"invalid_type:{key}")
    result: int | float = value
    return result


def obj(raw: dict[str, Any], key: str) -> dict[str, Any] | None:
    value = raw.get(key)
    if value is None:
        return None
    if not isinstance(value, dict):
        raise MappingError(f"invalid_type:{key}")
    return value


def items(raw: dict[str, Any], key: str) -> list[Any]:
    value = raw.get(key)
    if value is None:
        return []
    if not isinstance(value, list):
        raise MappingError(f"invalid_type:{key}")
    return value


def objects(raw: dict[str, Any], key: str) -> list[dict[str, Any]]:
    values = items(raw, key)
    if not all(isinstance(value, dict) for value in values):
        raise MappingError(f"invalid_type:{key}")
    return values


def strings(raw: dict[str, Any], key: str) -> list[str]:
    values = items(raw, key)
    if not all(isinstance(value, str) for value in values):
        raise MappingError(f"invalid_type:{key}")
    return [value for value in values if value.strip()]


def build[T](factory: Callable[[], T]) -> T:
    """Construct a contract model, turning validation failures into a field-level reason."""

    try:
        return factory()
    except ValidationError as exc:
        first = exc.errors()[0]
        location = ".".join(str(part) for part in first["loc"]) or "candidate"
        raise MappingError(f"contract_violation:{location}:{first['type']}") from exc


def load_json_object(body: bytes) -> dict[str, Any]:
    try:
        value = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WebhookPayloadError("body is not JSON") from exc
    if not isinstance(value, dict):
        raise WebhookPayloadError("body is not a JSON object")
    return value
