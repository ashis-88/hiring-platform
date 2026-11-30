"""Application API contracts."""

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from hiring_platform.domain.enums import ApplicationStatus


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class AttachIn(_Strict):
    candidate_id: UUID


class OverrideIn(_Strict):
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=5, max_length=1000)]


class ApproveIn(_Strict):
    application_ids: tuple[UUID, ...] = Field(min_length=1, max_length=200)


class ApplicationOut(_Strict):
    id: UUID
    job_id: UUID
    candidate_id: UUID
    candidate_name: str
    status: ApplicationStatus
    match_result: dict[str, Any] | None
    match_override: dict[str, Any] | None
    missing_items: tuple[str, ...]
    forward_version: int
    approved_by: str | None
    approved_at: datetime | None
    outreach_record_id: UUID | None
    outreach_intake_id: UUID | None
    last_forward_error: dict[str, Any] | None
    forwarded_at: datetime | None
    version: int
    created_at: datetime
    updated_at: datetime


class ApplicationListOut(_Strict):
    items: tuple[ApplicationOut, ...]


class ApproveResultOut(_Strict):
    approved: tuple[UUID, ...]
    skipped: tuple[dict[str, str], ...]
