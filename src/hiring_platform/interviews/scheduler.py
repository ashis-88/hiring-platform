"""The durable interview scheduler: prepare, start, follow and collect each interview.

The schedule is the ``interviews`` table. Every worker tick, per tenant, :class:`InterviewScheduler`
claims due rows (non-terminal state, ``next_action_at`` reached, no live lease) with
``FOR UPDATE SKIP LOCKED`` and a fresh ``lease_token``, performs one step per row with no
transaction open during the Interview Agent call, and settles the result with
``UPDATE ... WHERE lease_token = :token``. A settlement that matches no row means another actor
(a worker that took over an expired lease, or a reschedule that superseded the row) owns it now,
and the result is dropped.

Steps by state:

``scheduled``        fail ``start_window_missed`` past start + grace; re-fetch the handoff (a new
                     confirmed slot supersedes this row); build the prepare request from local
                     data; ``prepare``; store ``session_id``; ``prepared`` until slot start.
``prepared``         fail past start + grace; commit ``starting`` (still leased), then ``start``.
``starting``         ``start`` may or may not have reached the agent, so read ``status`` first and
                     call ``start`` again only when the agent still reports ``prepared``.
``in_progress``      poll ``status``; ``completed`` -> ``awaiting_report``; ``failed`` -> failed;
                     past start + duration + overrun -> ``status_timeout``.
``awaiting_report``  poll ``report`` until it is a JSON object (stored, ``completed``) or the report
                     timeout passes (``report_timeout``).

Transient failures before the interview starts (agent unavailable or refusing the key, handoff not
readable) back off exponentially with jitter and fail the interview after
``interview_max_attempts``. While polling a started interview, transient failures back off but
only the deadlines fail it, so a short agent outage does not abandon a running interview.
"""

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from hiring_platform.audit.audit import AuditOutcome
from hiring_platform.config import Settings
from hiring_platform.cv.profile_snapshot import SnapshotFacts, render_snapshot
from hiring_platform.cv.storage import ObjectNotFoundError, ObjectStoragePort
from hiring_platform.domain.enums import TERMINAL_INTERVIEW_STATES, InterviewState, SkillKind
from hiring_platform.interviews.agent import (
    AgentAuthError,
    AgentNotFoundError,
    AgentRejectedError,
    AgentUnavailableError,
    InterviewAgentError,
    InterviewAgentPort,
    PrepareRequest,
    ResumeFile,
    SessionStatus,
    evaluation_dimensions,
    interview_time_limit,
)
from hiring_platform.interviews.contracts import ScheduledHandoffV1
from hiring_platform.interviews.handoff_client import OutreachHandoffPort
from hiring_platform.security.workload_identity import acting_for_tenant
from hiring_platform.interviews.handoffs import (
    ApplyResult,
    HandoffInvalidError,
    HandoffUnavailableError,
    apply_handoff,
    audit_interview,
    fetch_handoff,
)
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import (
    Application,
    Candidate,
    CandidateCV,
    CandidateSourceProfile,
    Interview,
    JobOpening,
    JobSkillRequirement,
)
from hiring_platform.protection.envelope import DecryptionError
from hiring_platform.protection.fields import (
    ProtectedDataUnavailableError,
    protect_interview_values,
)
from hiring_platform.protection.objects import read_cv
from hiring_platform.protection.session import tenant_cipher
from hiring_platform.workers.notifier import queue_operator_notification

logger = logging.getLogger("hiring_platform.interview_scheduler")

# Rows acted on concurrently per tenant. Each action holds at most one pooled connection at a
# time, so this stays well inside the default pool (5 + 5 overflow).
MAX_CONCURRENT_ACTIONS = 4


@dataclass(frozen=True, slots=True)
class SchedulerTiming:
    lead: timedelta
    grace: timedelta
    status_poll: timedelta
    report_poll: timedelta
    report_timeout: timedelta
    overrun: timedelta
    max_attempts: int
    retry_base_seconds: float
    retry_cap_seconds: float
    jitter: float = 0.25

    @classmethod
    def from_settings(cls, settings: Settings) -> "SchedulerTiming":
        return cls(
            lead=timedelta(minutes=settings.interview_prepare_lead_minutes),
            grace=timedelta(minutes=settings.interview_start_grace_minutes),
            status_poll=timedelta(seconds=settings.interview_status_poll_seconds),
            report_poll=timedelta(seconds=settings.interview_report_poll_seconds),
            report_timeout=timedelta(minutes=settings.interview_report_timeout_minutes),
            overrun=timedelta(minutes=settings.interview_overrun_minutes),
            max_attempts=settings.interview_max_attempts,
            retry_base_seconds=settings.interview_retry_base_seconds,
            retry_cap_seconds=settings.interview_retry_cap_seconds,
        )

    def backoff(self, attempts: int, rng: random.Random) -> timedelta:
        raw = min(self.retry_cap_seconds, self.retry_base_seconds * 2 ** max(attempts - 1, 0))
        return timedelta(seconds=max(1.0, raw * (1 + rng.uniform(-self.jitter, self.jitter))))


@dataclass(frozen=True, slots=True)
class ClaimedInterview:
    id: UUID
    tenant_id: UUID
    state: InterviewState
    lease_token: UUID
    attempts: int
    application_id: UUID
    job_id: UUID
    candidate_id: UUID
    outreach_record_id: UUID
    confirmed_slot_id: UUID
    starts_at: datetime
    duration_minutes: int
    meet_url: str
    agent_session_id: str | None
    agent_completed_at: datetime | None
    correlation_id: UUID


class _LeaseLost(Exception):  # noqa: N818 - control flow
    pass


@dataclass(frozen=True, slots=True)
class _Notice:
    category: str
    subject: str
    details: dict[str, Any]


@dataclass
class InterviewScheduler:
    database: Database
    agent: InterviewAgentPort
    handoffs: OutreachHandoffPort
    storage: ObjectStoragePort
    timing: SchedulerTiming
    tenants: Callable[[], Awaitable[list[UUID]]]
    owner: str = field(default_factory=lambda: f"scheduler:{uuid4().hex[:8]}")
    lease_seconds: int = 120
    batch_size: int = 20
    rng: random.Random = field(default_factory=random.Random)
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))

    async def run_due(self, only_tenants: Iterable[UUID] | None = None) -> int:
        """Run one pass over every tenant. Returns how many interviews were acted on."""

        allowed = frozenset(only_tenants) if only_tenants is not None else None
        acted = 0
        semaphore = asyncio.Semaphore(MAX_CONCURRENT_ACTIONS)

        async def guarded(claim: ClaimedInterview) -> None:
            async with semaphore:
                await self._act_safely(claim)

        for tenant_id in await self.tenants():
            if allowed is not None and tenant_id not in allowed:
                continue
            claims = await self._claim(tenant_id)
            if claims:
                await asyncio.gather(*(guarded(claim) for claim in claims))
                acted += len(claims)
        return acted

    # ----- claiming and settling -----

    async def _claim(self, tenant_id: UUID) -> list[ClaimedInterview]:
        now = self.clock()
        async with self.database.tenant_transaction(tenant_id) as session:
            rows = (
                await session.scalars(
                    select(Interview)
                    .where(
                        Interview.state.not_in([s.value for s in TERMINAL_INTERVIEW_STATES]),
                        Interview.next_action_at <= now,
                        or_(Interview.lease_token.is_(None), Interview.lease_expires_at < now),
                    )
                    .order_by(Interview.next_action_at)
                    .limit(self.batch_size)
                    .with_for_update(skip_locked=True)
                )
            ).all()
            claims: list[ClaimedInterview] = []
            for row in rows:
                token = uuid4()
                await session.execute(
                    update(Interview)
                    .where(Interview.id == row.id)
                    .values(
                        lease_owner=self.owner,
                        lease_token=token,
                        lease_expires_at=now + timedelta(seconds=self.lease_seconds),
                    )
                )
                claims.append(
                    ClaimedInterview(
                        id=row.id,
                        tenant_id=tenant_id,
                        state=InterviewState(row.state),
                        lease_token=token,
                        attempts=row.attempts,
                        application_id=row.application_id,
                        job_id=row.job_id,
                        candidate_id=row.candidate_id,
                        outreach_record_id=row.outreach_record_id,
                        confirmed_slot_id=row.confirmed_slot_id,
                        starts_at=row.starts_at,
                        duration_minutes=row.duration_minutes,
                        meet_url=row.meet_url,
                        agent_session_id=row.agent_session_id,
                        agent_completed_at=row.agent_completed_at,
                        correlation_id=row.correlation_id,
                    )
                )
            return claims

    async def _update(
        self, session: AsyncSession, claim: ClaimedInterview, values: dict[str, Any], *, keep: bool
    ) -> None:
        lease: dict[str, Any] = (
            {} if keep else {"lease_owner": None, "lease_token": None, "lease_expires_at": None}
        )
        if "handoff" in values or "report" in values:
            # The handoff and the report are stored sealed only (V2 task 12).
            values = protect_interview_values(await tenant_cipher(session), claim.id, values)
        updated = await session.scalar(
            update(Interview)
            .where(Interview.id == claim.id, Interview.lease_token == claim.lease_token)
            .values(
                **values,
                **lease,
                version=Interview.version + 1,
                updated_at=self.clock(),
            )
            .returning(Interview.id)
        )
        if updated is None:
            raise _LeaseLost()

    async def _settle(
        self,
        claim: ClaimedInterview,
        values: dict[str, Any],
        *,
        audit: tuple[str, AuditOutcome, dict[str, Any]] | None = None,
        notice: _Notice | None = None,
        keep_lease: bool = False,
    ) -> None:
        async with self.database.tenant_transaction(claim.tenant_id) as session:
            await self._update(session, claim, values, keep=keep_lease)
            if audit is not None:
                action, outcome, details = audit
                await audit_interview(
                    session,
                    claim.tenant_id,
                    interview_id=claim.id,
                    action=action,
                    outcome=outcome,
                    correlation_id=claim.correlation_id,
                    details=details,
                )
            if notice is not None:
                await queue_operator_notification(
                    session,
                    tenant_id=claim.tenant_id,
                    category=notice.category,
                    subject=notice.subject,
                    details=notice.details,
                    correlation_id=claim.correlation_id,
                )

    async def _fail(
        self, claim: ClaimedInterview, code: str, detail: dict[str, Any] | None = None
    ) -> None:
        now = self.clock()
        await self._settle(
            claim,
            {
                "state": InterviewState.FAILED.value,
                "failure_code": code,
                "failure_detail": detail,
                "failed_at": now,
                "next_action_at": None,
                "last_error_code": code,
            },
            audit=("interview.failed", AuditOutcome.FAILED, {"failure_code": code}),
            notice=_Notice(
                "interview_failed",
                str(claim.id),
                {"interview_id": str(claim.id), "failure_code": code},
            ),
        )
        logger.warning(
            "interview_failed",
            extra={
                "interview_id": str(claim.id),
                "failure_code": code,
                "correlation_id": str(claim.correlation_id),
            },
        )

    async def _retry(
        self, claim: ClaimedInterview, code: str, *, bounded: bool = True, auth: bool = False
    ) -> None:
        """Back off after a transient failure; fail when ``bounded`` and attempts run out."""

        attempts = claim.attempts + 1
        if bounded and attempts >= self.timing.max_attempts:
            await self._fail(claim, code, {"attempts": attempts})
            return
        notice = None
        if auth:
            notice = _Notice(
                "interview_agent_auth_failed",
                f"{code}:{self.clock().date()}",
                {"reason_code": code},
            )
        await self._settle(
            claim,
            {
                "attempts": attempts,
                "last_error_code": code,
                "next_action_at": self.clock() + self.timing.backoff(attempts, self.rng),
            },
            notice=notice,
        )
        logger.info(
            "interview_step_retry",
            extra={"interview_id": str(claim.id), "reason_code": code, "attempts": attempts},
        )

    async def _agent_failure(
        self, claim: ClaimedInterview, exc: InterviewAgentError, *, bounded: bool = True
    ) -> None:
        if isinstance(exc, AgentRejectedError):
            await self._fail(
                claim,
                "agent_validation_failed" if exc.status_code == 400 else exc.code,
                {"status_code": exc.status_code, "field": exc.field, "message": exc.message},
            )
        elif isinstance(exc, AgentAuthError):
            await self._retry(claim, exc.code, bounded=bounded, auth=True)
        else:
            await self._retry(claim, exc.code, bounded=bounded)

    # ----- dispatch -----

    async def _act_safely(self, claim: ClaimedInterview) -> None:
        try:
            # Outbound workload calls for this interview name its tenant (V2 task 4.1).
            with acting_for_tenant(claim.tenant_id):
                await self._act(claim)
        except _LeaseLost:
            logger.warning("interview_lease_lost", extra={"interview_id": str(claim.id)})
        except Exception as exc:  # noqa: BLE001 - one bad row must not stop the loop
            logger.error(
                "interview_step_failed",
                extra={"interview_id": str(claim.id), "exception_type": type(exc).__name__},
            )
            try:
                await self._retry(claim, f"unexpected_{type(exc).__name__}"[:64])
            except _LeaseLost:
                pass
            except Exception as again:  # noqa: BLE001 - the lease expires and the row is retried
                logger.error(
                    "interview_retry_failed",
                    extra={"interview_id": str(claim.id), "exception_type": type(again).__name__},
                )

    async def _act(self, claim: ClaimedInterview) -> None:
        match claim.state:
            case InterviewState.SCHEDULED:
                await self._prepare(claim)
            case InterviewState.PREPARED:
                await self._start(claim)
            case InterviewState.STARTING:
                await self._reconcile(claim)
            case InterviewState.IN_PROGRESS:
                await self._poll(claim)
            case InterviewState.AWAITING_REPORT:
                await self._collect(claim)
            case _:
                await self._settle(claim, {})

    def _start_window_closed(self, claim: ClaimedInterview) -> bool:
        return self.clock() > claim.starts_at + self.timing.grace

    # ----- scheduled: refresh the handoff, then prepare -----

    async def _prepare(self, claim: ClaimedInterview) -> None:
        if self._start_window_closed(claim):
            await self._fail(claim, "start_window_missed")
            return
        try:
            handoff = await fetch_handoff(
                self.handoffs, claim.outreach_record_id, correlation_id=claim.correlation_id
            )
        except HandoffUnavailableError as exc:
            await self._retry(claim, exc.code)
            return
        except HandoffInvalidError as exc:
            await self._fail(claim, exc.code)
            return
        if handoff.slot.confirmed_slot_id != claim.confirmed_slot_id:
            await self._reschedule(claim, handoff)
            return

        request = await self._prepare_request(claim, handoff)
        try:
            prepared = await self.agent.prepare(request)
        except InterviewAgentError as exc:
            await self._agent_failure(claim, exc)
            return
        now = self.clock()
        await self._settle(
            claim,
            {
                "state": InterviewState.PREPARED.value,
                "agent_session_id": prepared.session_id,
                "agent_state": "prepared",
                "prepared_at": now,
                "meet_url": handoff.meet_url,
                "calendar_event_id": handoff.calendar_event_id,
                "handoff": handoff.model_dump(mode="json"),
                "attempts": 0,
                "last_error_code": None,
                "next_action_at": max(claim.starts_at, now),
            },
            audit=(
                "interview.prepared",
                AuditOutcome.SUCCEEDED,
                {"agent_session_id": prepared.session_id, "questions": len(prepared.questions)},
            ),
        )

    async def _reschedule(self, claim: ClaimedInterview, handoff: ScheduledHandoffV1) -> None:
        """The confirmed slot changed without a new event: replace this interview."""

        async with self.database.tenant_transaction(claim.tenant_id) as session:
            held = await session.scalar(
                select(Interview.id)
                .where(Interview.id == claim.id, Interview.lease_token == claim.lease_token)
                .with_for_update()
            )
            if held is None:
                raise _LeaseLost()
            application = await session.scalar(
                select(Application).where(Application.id == claim.application_id)
            )
            assert application is not None  # foreign key
            outcome = await apply_handoff(
                session,
                tenant_id=claim.tenant_id,
                application=application,
                handoff=handoff,
                lead=self.timing.lead,
                correlation_id=claim.correlation_id,
                source_event_id=None,
            )
        if outcome.result is not ApplyResult.SUPERSEDED:
            # The new slot is already held by another (terminal) interview: this row cannot run
            # on a slot the Outreach_Service no longer confirms.
            await self._fail(
                claim,
                "handoff_slot_changed",
                {"confirmed_slot_id": str(handoff.slot.confirmed_slot_id)},
            )
            return
        logger.info("interview_rescheduled", extra={"interview_id": str(claim.id)})

    async def _prepare_request(
        self, claim: ClaimedInterview, handoff: ScheduledHandoffV1
    ) -> PrepareRequest:
        """Local job and candidate data; the handoff contributes only the meeting link."""

        async with self.database.tenant_transaction(claim.tenant_id) as session:
            job = await session.scalar(select(JobOpening).where(JobOpening.id == claim.job_id))
            candidate = await session.scalar(
                select(Candidate).where(Candidate.id == claim.candidate_id)
            )
            assert job is not None and candidate is not None  # foreign keys
            providers = (
                await session.scalars(
                    select(CandidateSourceProfile.provider).where(
                        CandidateSourceProfile.candidate_id == candidate.id
                    )
                )
            ).all()
            cv = await session.scalar(
                select(CandidateCV).where(
                    CandidateCV.candidate_id == candidate.id, CandidateCV.is_current
                )
            )
            cv_row = cv if cv is not None and cv.object_key and cv.media_type else None
            cipher = await tenant_cipher(session)
            required_skills = (
                await session.scalars(
                    select(JobSkillRequirement.name)
                    .where(
                        JobSkillRequirement.job_id == job.id,
                        JobSkillRequirement.kind == SkillKind.REQUIRED.value,
                    )
                    .order_by(JobSkillRequirement.requirement_id)
                )
            ).all()
        profile_text = render_snapshot(
            SnapshotFacts(
                full_name=candidate.full_name,
                providers=providers,
                location=candidate.location,
                preferred_locations=candidate.preferred_locations,
                total_experience_years=candidate.total_experience_years,
                current_title=candidate.current_title,
                current_employer=candidate.current_employer,
                notice_period_days=candidate.notice_period_days,
                skills=candidate.skills,
                education=candidate.education or [],
            )
        ).decode("utf-8")
        resume: ResumeFile | None = None
        if cv_row is not None and cv_row.media_type is not None:
            try:
                content = await read_cv(self.storage, cipher, cv_row)
            except (ObjectNotFoundError, ProtectedDataUnavailableError, DecryptionError) as exc:
                logger.warning(
                    "interview_cv_unavailable",
                    extra={"interview_id": str(claim.id), "exception_type": type(exc).__name__},
                )
            else:
                resume = ResumeFile(
                    filename=cv_row.filename, content_type=cv_row.media_type, data=content
                )
        return PrepareRequest(
            candidate_id=str(candidate.id),
            job_description=job.jd_full_text,
            candidate_profile_text=profile_text,
            resume_file=resume,
            meeting_link=handoff.meet_url,
            time_limit_minutes=interview_time_limit(claim.duration_minutes),
            dimensions=evaluation_dimensions(required_skills),
        )

    # ----- prepared: record the start request, then start -----

    async def _start(self, claim: ClaimedInterview) -> None:
        if self._start_window_closed(claim):
            await self._fail(claim, "start_window_missed")
            return
        now = self.clock()
        if now < claim.starts_at:
            await self._settle(claim, {"next_action_at": claim.starts_at})
            return
        # Committed before the call and still leased: after a crash the row is ``starting`` and
        # is reconciled through ``status`` rather than started blindly a second time.
        await self._settle(
            claim,
            {
                "state": InterviewState.STARTING.value,
                "start_requested_at": now,
                "next_action_at": now + self.timing.status_poll,
            },
            keep_lease=True,
        )
        await self._call_start(claim)

    async def _call_start(self, claim: ClaimedInterview) -> None:
        assert claim.agent_session_id is not None  # enforced by a CHECK for prepared rows
        try:
            started = await self.agent.start(claim.agent_session_id)
        except AgentNotFoundError:
            # The agent does not know the session as prepared: prepare a new one.
            attempts = claim.attempts + 1
            if attempts >= self.timing.max_attempts:
                await self._fail(claim, "agent_session_not_prepared", {"attempts": attempts})
                return
            await self._settle(
                claim,
                {
                    "state": InterviewState.SCHEDULED.value,
                    "attempts": attempts,
                    "last_error_code": "agent_session_not_prepared",
                    "next_action_at": self.clock(),
                },
                audit=("interview.reprepare", AuditOutcome.FAILED, {"reason": "start_404"}),
            )
            return
        except InterviewAgentError as exc:
            # Ambiguous: the start may have reached the agent. The row stays ``starting`` and the
            # next step reads the status before deciding anything.
            await self._agent_failure(claim, exc)
            return
        await self._mark_started(claim, bot_id=started.bot_id, agent_state="starting")

    async def _mark_started(
        self, claim: ClaimedInterview, *, bot_id: str | None, agent_state: str
    ) -> None:
        now = self.clock()
        await self._settle(
            claim,
            {
                "state": InterviewState.IN_PROGRESS.value,
                "agent_bot_id": func.coalesce(bot_id, Interview.agent_bot_id),
                "agent_state": agent_state,
                "started_at": func.coalesce(Interview.started_at, now),
                "attempts": 0,
                "last_error_code": None,
                "next_action_at": now + self.timing.status_poll,
            },
            audit=("interview.started", AuditOutcome.SUCCEEDED, {"bot_id": bot_id}),
        )

    # ----- starting: reconcile through status -----

    async def _reconcile(self, claim: ClaimedInterview) -> None:
        status = await self._status(claim, bounded=True)
        if status is None:
            return
        if status.state == "prepared":
            if self._start_window_closed(claim):
                await self._fail(claim, "start_window_missed")
                return
            await self._call_start(claim)
        elif status.state in ("starting", "in_progress"):
            await self._mark_started(claim, bot_id=status.bot_id, agent_state=status.state)
        elif status.state == "completed":
            await self._to_awaiting_report(claim, status)
        else:
            await self._agent_session_failed(claim, status)

    # ----- in_progress: poll status -----

    async def _poll(self, claim: ClaimedInterview) -> None:
        deadline = claim.starts_at + timedelta(minutes=claim.duration_minutes) + self.timing.overrun
        status = await self._status(claim, bounded=False, deadline=deadline)
        if status is None:
            return
        if status.state == "completed":
            await self._to_awaiting_report(claim, status)
        elif status.state == "failed":
            await self._agent_session_failed(claim, status)
        elif status.state == "prepared":
            # The agent reports the session was never started: reconcile as after a crash.
            await self._settle(
                claim,
                {"state": InterviewState.STARTING.value, "next_action_at": self.clock()},
            )
        elif self.clock() > deadline:
            await self._fail(claim, "status_timeout", {"agent_state": status.state})
        else:
            await self._settle(
                claim,
                {
                    "agent_state": status.state,
                    "agent_bot_id": func.coalesce(status.bot_id, Interview.agent_bot_id),
                    "attempts": 0,
                    "last_error_code": None,
                    "next_action_at": self.clock() + self.timing.status_poll,
                },
            )

    async def _status(
        self, claim: ClaimedInterview, *, bounded: bool, deadline: datetime | None = None
    ) -> SessionStatus | None:
        """Read the session status, settling the row itself on failure (then ``None``)."""

        assert claim.agent_session_id is not None
        try:
            return await self.agent.status(claim.agent_session_id)
        except AgentNotFoundError:
            await self._fail(claim, "agent_session_lost")
        except (AgentUnavailableError, AgentAuthError) as exc:
            if deadline is not None and self.clock() > deadline:
                await self._fail(claim, "status_timeout", {"last_error": exc.code})
            else:
                await self._agent_failure(claim, exc, bounded=bounded)
        except InterviewAgentError as exc:
            await self._agent_failure(claim, exc, bounded=bounded)
        return None

    async def _to_awaiting_report(self, claim: ClaimedInterview, status: SessionStatus) -> None:
        now = self.clock()
        await self._settle(
            claim,
            {
                "state": InterviewState.AWAITING_REPORT.value,
                "agent_state": status.state,
                "agent_bot_id": func.coalesce(status.bot_id, Interview.agent_bot_id),
                "started_at": func.coalesce(Interview.started_at, now),
                "agent_completed_at": now,
                "attempts": 0,
                "last_error_code": None,
                "next_action_at": now,
            },
        )

    async def _agent_session_failed(self, claim: ClaimedInterview, status: SessionStatus) -> None:
        await self._fail(
            claim,
            "agent_session_failed",
            {"failure_reason": (status.failure_reason or "")[:1000] or None},
        )

    # ----- awaiting_report: fetch and store the report -----

    async def _collect(self, claim: ClaimedInterview) -> None:
        assert claim.agent_session_id is not None
        deadline = (claim.agent_completed_at or self.clock()) + self.timing.report_timeout
        try:
            report = await self.agent.report(claim.agent_session_id)
        except AgentRejectedError as exc:
            await self._agent_failure(claim, exc)
            return
        except InterviewAgentError as exc:
            if self.clock() > deadline:
                await self._fail(claim, "report_timeout", {"last_error": exc.code})
            else:
                await self._agent_failure(claim, exc, bounded=False)
            return
        now = self.clock()
        if report is None:
            if now > deadline:
                await self._fail(claim, "report_timeout")
            else:
                await self._settle(claim, {"next_action_at": now + self.timing.report_poll})
            return
        await self._settle(
            claim,
            {
                "state": InterviewState.COMPLETED.value,
                "report": report,
                "completed_at": now,
                "next_action_at": None,
                "attempts": 0,
                "last_error_code": None,
            },
            audit=("interview.completed", AuditOutcome.SUCCEEDED, {}),
        )
        logger.info(
            "interview_completed",
            extra={"interview_id": str(claim.id), "correlation_id": str(claim.correlation_id)},
        )
