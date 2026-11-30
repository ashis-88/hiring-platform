from datetime import UTC, datetime

import pytest

from hiring_platform.jobs.slots import SlotError, SlotProblem, normalize_slot


def test_india_slot_converts_to_utc() -> None:
    slot = normalize_slot("2030-01-15T10:00", "Asia/Kolkata", 45)
    assert slot.starts_at_utc == datetime(2030, 1, 15, 4, 30, tzinfo=UTC)
    assert slot.local_start == "2030-01-15T10:00"


def test_seconds_are_kept_when_present() -> None:
    assert normalize_slot("2030-01-15T10:00:30", "UTC", 30).local_start == "2030-01-15T10:00:30"


@pytest.mark.parametrize(
    ("local", "zone", "problem"),
    [
        ("next tuesday", "Asia/Kolkata", SlotProblem.MALFORMED_LOCAL_START),
        ("2030-01-15T10:00+05:30", "Asia/Kolkata", SlotProblem.LOCAL_START_HAS_OFFSET),
        ("2030-01-15T10:00", "Mars/Olympus", SlotProblem.UNKNOWN_TIMEZONE),
        ("2030-03-10T02:30", "America/New_York", SlotProblem.NONEXISTENT_LOCAL_TIME),
        ("2030-11-03T01:30", "America/New_York", SlotProblem.AMBIGUOUS_LOCAL_TIME),
    ],
)
def test_rejections(local: str, zone: str, problem: SlotProblem) -> None:
    with pytest.raises(SlotError) as info:
        normalize_slot(local, zone, 30)
    assert info.value.problem is problem
