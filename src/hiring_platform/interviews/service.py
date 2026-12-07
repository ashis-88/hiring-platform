"""Recruiter reads of interviews (Requirement 6).

Lists omit the report and the handoff document; the detail view includes the stored report. The
handoff's candidate contact details are never returned: the local Candidate is the record of
truth for those, and is served (masked) by the candidate routes.

Reports and handoffs are stored sealed (V2 task 12). They are opened only for the detail view, and
every detail read that returns a report is recorded as a ``data.accessed`` audit event in the same
transaction, so the access log cannot miss a read that succeeded.
"""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, select
from sqlalchemy.ext.asyncio import AsyncSession

from hiring_platform.domain.actor import Actor
from hiring_platform.domain.enums import InterviewState
from hiring_platform.errors import not_found
from hiring_platform.interviews.contracts import (
    InterviewListOut,
    InterviewOut,
    InterviewSlotOut,
    InterviewSummaryOut,
)
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import Candidate, Interview, JobOpening
from hiring_platform.privacy.access import record_access
from hiring_platform.protection.cipher import TenantCipher
from hiring_platform.protection.fields import has_report, interview_handoff, interview_report
from hiring_platform.protection.session import tenant_cipher

LIST_LIMIT = 1000


def _summary_fields(interview: Interview, candidate_name: str) -> dict[str, Any]:
    return {
        "id": interview.id,
        "application_id": interview.application_id,
        "job_id": interview.job_id,
        "candidate_id": interview.candidate_id,
        "candidate_name": candidate_name,
        "outreach_record_id": interview.outreach_record_id,
        "state": InterviewState(interview.state),
        "slot": InterviewSlotOut(
            confirmed_slot_id=interview.confirmed_slot_id,
            starts_at=interview.starts_at,
            local_datetime=interview.local_datetime,
            timezone_name=interview.timezone_name,
            duration_minutes=interview.duration_minutes,
        ),
        "agent_session_id": interview.agent_session_id,
        "agent_bot_id": interview.agent_bot_id,
        "agent_state": interview.agent_state,
        "failure_code": interview.failure_code,
        "has_report": has_report(interview),
        "superseded_by": interview.superseded_by,
        "created_at": interview.created_at,
        "updated_at": interview.updated_at,
    }


def _summary(interview: Interview, candidate_name: str) -> InterviewSummaryOut:
    return InterviewSummaryOut(**_summary_fields(interview, candidate_name))


def _detail(
    interview: Interview,
    candidate_name: str,
    *,
    handoff: dict[str, Any] | None,
    report: dict[str, Any] | None,
) -> InterviewOut:
    role_title = handoff.get("role_title") if handoff else None
    return InterviewOut(
        **_summary_fields(interview, candidate_name),
        meet_url=interview.meet_url,
        calendar_event_id=interview.calendar_event_id,
        role_title=str(role_title) if role_title is not None else None,
        attempts=interview.attempts,
        last_error_code=interview.last_error_code,
        next_action_at=interview.next_action_at,
        failure_detail=interview.failure_detail,
        prepared_at=interview.prepared_at,
        start_requested_at=interview.start_requested_at,
        started_at=interview.started_at,
        agent_completed_at=interview.agent_completed_at,
        completed_at=interview.completed_at,
        failed_at=interview.failed_at,
        cancelled_at=interview.cancelled_at,
        report=report,
    )


@dataclass
class InterviewService:
    database: Database

    async def list_for_job(
        self, actor: Actor, job_id: UUID, *, state: InterviewState | None
    ) -> InterviewListOut:
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            if await session.scalar(select(JobOpening.id).where(JobOpening.id == job_id)) is None:
                raise not_found("job opening")
            conditions: list[ColumnElement[bool]] = [Interview.job_id == job_id]
            if state is not None:
                conditions.append(Interview.state == state.value)
            return await self._list(session, conditions)

    async def list_for_candidate(self, actor: Actor, candidate_id: UUID) -> InterviewListOut:
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            exists = await session.scalar(select(Candidate.id).where(Candidate.id == candidate_id))
            if exists is None:
                raise not_found("candidate")
            return await self._list(session, [Interview.candidate_id == candidate_id])

    async def get(self, actor: Actor, interview_id: UUID) -> InterviewOut:
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            row = (
                await session.execute(
                    select(Interview, Candidate.full_name)
                    .join(Candidate, Candidate.id == Interview.candidate_id)
                    .where(Interview.id == interview_id)
                )
            ).one_or_none()
            if row is None:
                raise not_found("interview")
            interview, name = row
            cipher: TenantCipher = await tenant_cipher(session)
            report = interview_report(cipher, interview)
            handoff = interview_handoff(cipher, interview)
            if report is not None:
                await record_access(
                    session,
                    actor,
                    subject_type="interview",
                    subject_id=str(interview.id),
                    candidate_id=interview.candidate_id,
                    data_classes=("interview_transcript",),
                    purpose="recruiter_review",
                )
        return _detail(interview, name, handoff=handoff, report=report)

    @staticmethod
    async def _list(
        session: AsyncSession, conditions: list[ColumnElement[bool]]
    ) -> InterviewListOut:
        rows = (
            await session.execute(
                select(Interview, Candidate.full_name)
                .join(Candidate, Candidate.id == Interview.candidate_id)
                .where(*conditions)
                .order_by(Interview.starts_at, Interview.created_at, Interview.id)
                .limit(LIST_LIMIT)
            )
        ).all()
        return InterviewListOut(items=tuple(_summary(interview, name) for interview, name in rows))
