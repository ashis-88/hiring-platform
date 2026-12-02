"""Dotted field paths used by partner contract files.

A path names a field in partner JSON without code: ``resume.resumeId``, ``elements.0.id``, and
``phoneNumbers[].number`` (project ``number`` from every element of the list ``phoneNumbers``).
Paths are configuration, never user input; :func:`validate_path` checks their grammar when a
contract loads.
"""

import re
from typing import Any

_SEGMENT = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$\-]*(\[\])?$|^[0-9]+$")


def validate_path(path: str) -> str:
    if not path or len(path) > 255:
        raise ValueError("a field path must be 1-255 characters")
    for segment in path.split("."):
        if not _SEGMENT.fullmatch(segment):
            raise ValueError(f"invalid field path segment {segment!r} in {path!r}")
    if path.count("[]") > 1:
        raise ValueError(f"at most one list projection per path: {path!r}")
    return path


def get_path(document: Any, path: str) -> Any:
    """The value at ``path``, or ``None`` when any step is missing. A ``[]`` step returns a list."""

    current: Any = document
    segments = path.split(".")
    for index, segment in enumerate(segments):
        if current is None:
            return None
        if segment.endswith("[]"):
            items = current.get(segment[:-2]) if isinstance(current, dict) else None
            if items is None:
                return []
            if not isinstance(items, list):
                return _WrongType(segment[:-2])
            rest = ".".join(segments[index + 1 :])
            return [get_path(item, rest) if rest else item for item in items]
        if segment.isdigit():
            if not isinstance(current, list):
                return None
            position = int(segment)
            current = current[position] if position < len(current) else None
            continue
        if not isinstance(current, dict):
            return None
        current = current.get(segment)
    return current


class _WrongType:
    """Marker for a projected step that is not a list, so readers can report the field."""

    __slots__ = ("field",)

    def __init__(self, field: str) -> None:
        self.field = field


def is_wrong_type(value: object) -> bool:
    return isinstance(value, _WrongType)


def set_path(document: dict[str, Any], path: str, value: Any) -> None:
    """Assign ``value`` at a dotted path, creating objects (and one-element lists for ``.0.``)."""

    segments = path.split(".")
    current: Any = document
    for index, segment in enumerate(segments[:-1]):
        following = segments[index + 1]
        if segment.isdigit():
            position = int(segment)
            while len(current) <= position:
                current.append([] if following.isdigit() else {})
            current = current[position]
            continue
        if segment not in current or current[segment] is None:
            current[segment] = [] if following.isdigit() else {}
        current = current[segment]
    last = segments[-1]
    if last.isdigit():
        position = int(last)
        while len(current) <= position:
            current.append(None)
        current[position] = value
    else:
        current[last] = value
