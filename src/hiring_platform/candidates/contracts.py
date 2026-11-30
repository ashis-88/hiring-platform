"""Candidate API contracts. Contact values are masked to their last four characters."""

from datetime import datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class Out(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def mask(value: str) -> str:
    visible = value[-4:]
    return "*" * min(max(len(value) - 4, 0), 8) + visible


class ContactOut(Out):
    kind: str
    masked_value: str


class SourceProfileOut(Out):
    provider: str
    source_profile_id: str
    profile_url: str | None
    last_modified: datetime | None


class CVOut(Out):
    id: UUID
    provider: str
    filename: str
    media_type: str | None
    size_bytes: int | None
    status: str
    rejection_reason: str | None
    is_current: bool
    fetched_at: datetime


class CandidateSummaryOut(Out):
    id: UUID
    full_name: str
    location: str | None
    total_experience_years: Decimal | None
    current_title: str | None
    skills: tuple[str, ...]
    updated_at: datetime


class CandidateOut(CandidateSummaryOut):
    preferred_locations: tuple[str, ...]
    current_employer: str | None
    notice_period_days: int | None
    education: tuple[dict[str, Any], ...]
    expected_compensation: dict[str, Any] | None
    contacts: tuple[ContactOut, ...]
    source_profiles: tuple[SourceProfileOut, ...]
    cvs: tuple[CVOut, ...]
    field_provenance: dict[str, str]
    open_duplicate_flags: tuple[UUID, ...]
    version: int


class CandidateListOut(Out):
    items: tuple[CandidateSummaryOut, ...]


class DuplicateFlagOut(Out):
    id: UUID
    candidate_a: UUID
    candidate_b: UUID
    reason: str
    details: dict[str, Any]
    status: str
    resolved_by: str | None
    resolved_at: datetime | None
    created_at: datetime


class DuplicateFlagListOut(Out):
    items: tuple[DuplicateFlagOut, ...]


class ResolveDuplicateIn(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    resolution: Literal["merge", "distinct"]
    surviving_candidate_id: UUID | None = Field(
        default=None, description="Required for merge; one of the flag's two candidates."
    )
