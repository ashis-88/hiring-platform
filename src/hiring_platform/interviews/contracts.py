"""Contracts exchanged with the Outreach_Service, and the recruiter interview API models.

``StatusEventV1`` mirrors ``StatusEvent.document()`` in the Outreach_Service
(``candidate_outreach/handoff/status_events.py``). It is an inbound document we accept, so it
forbids unknown fields like ``sourced-candidate-v1`` does. ``event_type`` is not a closed set here:
an event type added later is stored and ignored rather than refused.

``ScheduledHandoffV1`` mirrors ``ScheduledHandoffResponse``
(``candidate_outreach/api/routes/handoff.py``). It is a response from another service, so it
ignores fields it does not know; an added field must not stop interviews.
"""

from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints

from hiring_platform.domain.enums import InterviewState

STATUS_EVENT_SCHEMA_VERSION = "downstream-status-v1"

EVENT_SCHEDULED = "interview.scheduled"
EVENT_UNSCHEDULED = "interview.unscheduled"
EVENT_SCHEDULING_FAILED = "interview.scheduling_failed"
EVENT_AWAITING_HUMAN_REVIEW = "interview.awaiting_human_review"
KNOWN_EVENT_TYPES = frozenset(
    {EVENT_SCHEDULED, EVENT_UNSCHEDULED, EVENT_SCHEDULING_FAILED, EVENT_AWAITING_HUMAN_REVIEW}
)

EventType = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_.]{0,127}$")]
ShortCode = Annotated[str, StringConstraints(min_length=1, max_length=64)]


class StatusEventV1(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["downstream-status-v1"]
    event_id: UUID
    event_type: EventType
    outreach_record_id: UUID
    interview_status: ShortCode
    occurred_at: AwareDatetime
    correlation_id: UUID


class _Response(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)


class HandoffSlotV1(_Response):
    confirmed_slot_id: UUID
    starts_at: AwareDatetime
    local_datetime: Annotated[str, StringConstraints(min_length=10, max_length=64)]
    timezone_name: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    duration_minutes: int = Field(ge=1, le=1440)


class HandoffCandidateV1(_Response):
    candidate_id: UUID
    full_name: str
    email: str
    phone: str | None = None
    location: str | None = None


class ScheduledHandoffV1(_Response):
    outreach_record_id: UUID
    interview_status: str
    candidate: HandoffCandidateV1
    role_title: str
    role_summary: str
    job_description_reference: str
    slot: HandoffSlotV1
    skill_match: dict[str, Any]
    calendar_event_id: Annotated[str, StringConstraints(min_length=1, max_length=1024)]
    meet_url: Annotated[str, StringConstraints(min_length=1, max_length=2048)]
    downstream_owns_execution: bool
    downstream_owns_results: bool


# ----- recruiter API -----


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class InterviewSlotOut(_Out):
    confirmed_slot_id: UUID
    starts_at: datetime
    local_datetime: str
    timezone_name: str
    duration_minutes: int


class InterviewSummaryOut(_Out):
    id: UUID
    application_id: UUID
    job_id: UUID
    candidate_id: UUID
    candidate_name: str
    outreach_record_id: UUID
    state: InterviewState
    slot: InterviewSlotOut
    agent_session_id: str | None
    agent_bot_id: str | None
    agent_state: str | None
    failure_code: str | None
    has_report: bool
    superseded_by: UUID | None
    created_at: datetime
    updated_at: datetime


class InterviewOut(InterviewSummaryOut):
    meet_url: str
    calendar_event_id: str
    role_title: str | None
    attempts: int
    last_error_code: str | None
    next_action_at: datetime | None
    failure_detail: dict[str, Any] | None
    prepared_at: datetime | None
    start_requested_at: datetime | None
    started_at: datetime | None
    agent_completed_at: datetime | None
    completed_at: datetime | None
    failed_at: datetime | None
    cancelled_at: datetime | None
    report: dict[str, Any] | None


class InterviewListOut(_Out):
    items: tuple[InterviewSummaryOut, ...]
