"""The readiness check (Requirement 9): does this application have everything the
``outreach-request-v1`` contract needs? Pure; the result lists every missing item."""

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from hiring_platform.domain.enums import JobStatus


class Missing(StrEnum):
    EMAIL = "email"
    PHONE = "phone"
    EXPERIENCE = "experience"
    LOCATION = "location"
    CV = "cv"
    FUTURE_SLOT = "future_slot"
    JOB_NOT_OPEN = "job_not_open"
    JOB_REQUIRED_SKILLS = "job_required_skills"


@dataclass(frozen=True, slots=True)
class ReadinessFacts:
    has_email: bool
    has_phone: bool
    total_experience_years: Decimal | None
    location: str | None
    has_current_cv: bool
    snapshot_cv_allowed: bool
    job_status: JobStatus
    future_slots: int
    required_skills: int = 1


def missing_items(facts: ReadinessFacts) -> list[Missing]:
    missing: list[Missing] = []
    if not facts.has_email:
        missing.append(Missing.EMAIL)
    if not facts.has_phone:
        missing.append(Missing.PHONE)
    if facts.total_experience_years is None:
        missing.append(Missing.EXPERIENCE)
    if not facts.location:
        missing.append(Missing.LOCATION)
    if not facts.has_current_cv and not facts.snapshot_cv_allowed:
        missing.append(Missing.CV)
    if facts.job_status is not JobStatus.OPEN:
        missing.append(Missing.JOB_NOT_OPEN)
    if facts.future_slots == 0:
        missing.append(Missing.FUTURE_SLOT)
    if facts.required_skills == 0:
        missing.append(Missing.JOB_REQUIRED_SKILLS)
    return missing
