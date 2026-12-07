"""Fetching a scheduled handoff and applying it to the interview schedule.

Shared by the ``process_outreach_event`` handler (on ``interview.scheduled``) and the scheduler
(which re-fetches the handoff before preparing, because the Outreach_Service derives event ids
per status and may not send a second ``interview.scheduled`` for a reschedule).

:func:`apply_handoff` rules, for the outreach record named by the handoff:

=====================================================  ============================================
an Interview already holds this ``confirmed_slot_id``  unchanged
the active Interview is ``scheduled`` or ``prepared``  it becomes ``superseded``; a new one is
                                                       created on the new slot
the active Interview is already starting or running    unchanged; an operator is notified
no active Interview                                    a new one is created
=====================================================  ============================================

The partial unique index ``uq_interviews_one_active_per_record`` backs the "one active Interview"
rule against concurrent writers.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from hiring_platform.audit.audit import AuditEntry, AuditOutcome, AuditRecorder
from hiring_platform.domain.enums import (
    TERMINAL_INTERVIEW_STATES,
    UNSTARTED_INTERVIEW_STATES,
    InterviewState,
)
from hiring_platform.forwarding.client import OutreachTransportError
from hiring_platform.interviews.contracts import ScheduledHandoffV1
from hiring_platform.interviews.handoff_client import OutreachHandoffPort
from hiring_platform.persistence.models import Application, Interview
from hiring_platform.protection.fields import handoff_columns
from hiring_platform.protection.session import tenant_cipher
from hiring_platform.workers.notifier import queue_operator_notification

SYSTEM_ACTOR = "system:worker"


class HandoffUnavailableError(Exception):
    """The handoff could not be read now (403 not yet scheduled, 401, 429, 5xx, no response)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class HandoffInvalidError(Exception):
    """The Outreach_Service answered, but with something we must not act on."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


async def fetch_handoff(
    client: OutreachHandoffPort, outreach_record_id: UUID, *, correlation_id: UUID
) -> ScheduledHandoffV1:
    try:
        response = await client.fetch(outreach_record_id, correlation_id=correlation_id)
    except OutreachTransportError as exc:
        raise HandoffUnavailableError(f"handoff_transport_{exc}") from exc
    status = response.status_code
    if status == 200:
        if response.body is None:
            raise HandoffInvalidError("handoff_not_json")
        try:
            handoff = ScheduledHandoffV1.model_validate(response.body)
        except ValidationError as exc:
            raise HandoffInvalidError("handoff_schema_invalid") from exc
        if handoff.outreach_record_id != outreach_record_id:
            raise HandoffInvalidError("handoff_record_mismatch")
        if not handoff.downstream_owns_execution:
            raise HandoffInvalidError("handoff_execution_not_downstream")
        return handoff
    if status == 403:
        # The generic refusal: not scheduled yet, or not allowed. Indistinguishable by design.
        raise HandoffUnavailableError("handoff_refused_403")
    if status in (401, 429) or status >= 500:
        raise HandoffUnavailableError(f"handoff_http_{status}")
    raise HandoffInvalidError(f"handoff_http_{status}")


class ApplyResult(StrEnum):
    CREATED = "created"
    UNCHANGED = "unchanged"
    SUPERSEDED = "superseded"
    RUNNING_CONFLICT = "running_conflict"


@dataclass(frozen=True, slots=True)
class ApplyOutcome:
    result: ApplyResult
    interview_id: UUID | None
    previous_id: UUID | None = None


async def audit_interview(
    session: AsyncSession,
    tenant_id: UUID,
    *,
    interview_id: UUID,
    action: str,
    outcome: AuditOutcome,
    correlation_id: UUID,
    details: dict[str, Any] | None = None,
    actor: str = SYSTEM_ACTOR,
) -> None:
    await AuditRecorder(session, tenant_id).record(
        AuditEntry(
            actor=actor,
            action=action,
            subject_type="interview",
            subject_id=str(interview_id),
            outcome=outcome,
            correlation_id=correlation_id,
            details=details or {},
        )
    )


async def active_interview(session: AsyncSession, outreach_record_id: UUID) -> Interview | None:
    return await session.scalar(
        select(Interview)
        .where(
            Interview.outreach_record_id == outreach_record_id,
            Interview.state.not_in([s.value for s in TERMINAL_INTERVIEW_STATES]),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )


async def apply_handoff(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    application: Application,
    handoff: ScheduledHandoffV1,
    lead: timedelta,
    correlation_id: UUID,
    source_event_id: UUID | None,
) -> ApplyOutcome:
    slot = handoff.slot
    same_slot = await session.scalar(
        select(Interview.id).where(
            Interview.outreach_record_id == handoff.outreach_record_id,
            Interview.confirmed_slot_id == slot.confirmed_slot_id,
        )
    )
    if same_slot is not None:
        return ApplyOutcome(ApplyResult.UNCHANGED, same_slot)

    now = datetime.now(UTC)
    new_id = uuid4()
    current = await active_interview(session, handoff.outreach_record_id)
    previous_id: UUID | None = None
    if current is not None:
        if InterviewState(current.state) not in UNSTARTED_INTERVIEW_STATES:
            await queue_operator_notification(
                session,
                tenant_id=tenant_id,
                category="interview_reschedule_while_running",
                subject=f"{current.id}:{slot.confirmed_slot_id}",
                details={
                    "interview_id": str(current.id),
                    "state": current.state,
                    "new_confirmed_slot_id": str(slot.confirmed_slot_id),
                },
                correlation_id=correlation_id,
            )
            await audit_interview(
                session,
                tenant_id,
                interview_id=current.id,
                action="interview.reschedule_ignored",
                outcome=AuditOutcome.REJECTED,
                correlation_id=correlation_id,
                details={"state": current.state, "new_slot": str(slot.confirmed_slot_id)},
            )
            return ApplyOutcome(ApplyResult.RUNNING_CONFLICT, current.id)
        # Superseding clears the lease, so a scheduler mid-action on the old row loses its fence
        # and cannot move it to ``starting``.
        await session.execute(
            update(Interview)
            .where(Interview.id == current.id)
            .values(
                state=InterviewState.SUPERSEDED.value,
                superseded_by=new_id,
                next_action_at=None,
                lease_owner=None,
                lease_token=None,
                lease_expires_at=None,
                version=Interview.version + 1,
                updated_at=now,
            )
        )
        await audit_interview(
            session,
            tenant_id,
            interview_id=current.id,
            action="interview.superseded",
            outcome=AuditOutcome.SUCCEEDED,
            correlation_id=correlation_id,
            details={"superseded_by": str(new_id)},
        )
        previous_id = current.id

    await session.execute(
        insert(Interview).values(
            id=new_id,
            tenant_id=tenant_id,
            application_id=application.id,
            job_id=application.job_id,
            candidate_id=application.candidate_id,
            outreach_record_id=handoff.outreach_record_id,
            confirmed_slot_id=slot.confirmed_slot_id,
            starts_at=slot.starts_at.astimezone(UTC),
            local_datetime=slot.local_datetime,
            timezone_name=slot.timezone_name,
            duration_minutes=slot.duration_minutes,
            meet_url=handoff.meet_url,
            calendar_event_id=handoff.calendar_event_id,
            # Sealed: the handoff carries the candidate's contact details (V2 task 12).
            **handoff_columns(
                await tenant_cipher(session), new_id, handoff.model_dump(mode="json")
            ),
            state=InterviewState.SCHEDULED.value,
            next_action_at=slot.starts_at.astimezone(UTC) - lead,
            attempts=0,
            source_event_id=source_event_id,
            correlation_id=application.correlation_id,
        )
    )
    await audit_interview(
        session,
        tenant_id,
        interview_id=new_id,
        action="interview.created",
        outcome=AuditOutcome.SUCCEEDED,
        correlation_id=correlation_id,
        details={
            "application_id": str(application.id),
            "confirmed_slot_id": str(slot.confirmed_slot_id),
            "starts_at": slot.starts_at.astimezone(UTC).isoformat(),
            "replaces": str(previous_id) if previous_id else None,
        },
    )
    return ApplyOutcome(
        ApplyResult.SUPERSEDED if previous_id else ApplyResult.CREATED, new_id, previous_id
    )


async def cancel_unstarted(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    outreach_record_id: UUID,
    correlation_id: UUID,
    reason: str,
) -> tuple[list[UUID], list[UUID]]:
    """Cancel the record's unstarted Interviews. Returns (cancelled, left running)."""

    current = await active_interview(session, outreach_record_id)
    if current is None:
        return [], []
    if InterviewState(current.state) not in UNSTARTED_INTERVIEW_STATES:
        await audit_interview(
            session,
            tenant_id,
            interview_id=current.id,
            action="interview.cancel_ignored",
            outcome=AuditOutcome.REJECTED,
            correlation_id=correlation_id,
            details={"state": current.state, "reason": reason},
        )
        return [], [current.id]
    now = datetime.now(UTC)
    await session.execute(
        update(Interview)
        .where(Interview.id == current.id)
        .values(
            state=InterviewState.CANCELLED.value,
            cancelled_at=now,
            next_action_at=None,
            lease_owner=None,
            lease_token=None,
            lease_expires_at=None,
            version=Interview.version + 1,
            updated_at=now,
        )
    )
    await audit_interview(
        session,
        tenant_id,
        interview_id=current.id,
        action="interview.cancelled",
        outcome=AuditOutcome.SUCCEEDED,
        correlation_id=correlation_id,
        details={"reason": reason},
    )
    return [current.id], []
