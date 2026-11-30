"""Interview slot normalization.

A slot is given as a local wall-clock time and an IANA timezone, which is what the Outreach_Service
contract carries and what a recruiter thinks in. The UTC instant is derived here for ordering and
"is it in the future" checks. Wall-clock times that do not exist (skipped by a DST jump) or occur
twice (repeated by a DST fall-back) are rejected: either would make the candidate's confirmed time
ambiguous.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class SlotProblem(StrEnum):
    MALFORMED_LOCAL_START = "malformed_local_start"
    LOCAL_START_HAS_OFFSET = "local_start_has_offset"
    UNKNOWN_TIMEZONE = "unknown_timezone"
    NONEXISTENT_LOCAL_TIME = "nonexistent_local_time"
    AMBIGUOUS_LOCAL_TIME = "ambiguous_local_time"


class SlotError(ValueError):
    def __init__(self, problem: SlotProblem) -> None:
        super().__init__(problem.value)
        self.problem = problem


@dataclass(frozen=True, slots=True)
class NormalizedSlot:
    local_start: str
    timezone_name: str
    duration_minutes: int
    starts_at_utc: datetime


def resolve_zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise SlotError(SlotProblem.UNKNOWN_TIMEZONE) from exc


def normalize_slot(local_start: str, timezone_name: str, duration_minutes: int) -> NormalizedSlot:
    try:
        local = datetime.fromisoformat(local_start.strip())
    except ValueError as exc:
        raise SlotError(SlotProblem.MALFORMED_LOCAL_START) from exc
    if local.tzinfo is not None:
        raise SlotError(SlotProblem.LOCAL_START_HAS_OFFSET)
    zone = resolve_zone(timezone_name)
    first = local.replace(tzinfo=zone, fold=0)
    second = local.replace(tzinfo=zone, fold=1)
    if first.utcoffset() != second.utcoffset():
        # In a gap both folds map to instants whose round trip changes the wall clock; in an
        # overlap both round-trip but name different instants.
        if first.astimezone(UTC).astimezone(zone).replace(tzinfo=None) != local:
            raise SlotError(SlotProblem.NONEXISTENT_LOCAL_TIME)
        raise SlotError(SlotProblem.AMBIGUOUS_LOCAL_TIME)
    return NormalizedSlot(
        local_start=local.isoformat(timespec="minutes" if local.second == 0 else "seconds"),
        timezone_name=timezone_name,
        duration_minutes=duration_minutes,
        starts_at_utc=first.astimezone(UTC),
    )
