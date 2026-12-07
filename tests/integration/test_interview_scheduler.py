"""The durable interview scheduler with the local fake agent and a controlled clock
(Requirement 5; Properties 5, 6 and 7)."""

import asyncio
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text

from hiring_platform.cv.storage import InMemoryObjectStorage, cv_object_key
from hiring_platform.domain.enums import InterviewState
from hiring_platform.interviews.agent import (
    AgentRejectedError,
    AgentUnavailableError,
    LocalInterviewAgent,
    PreparedSession,
    PrepareRequest,
    SessionStatus,
    StartedSession,
)
from hiring_platform.interviews.contracts import ScheduledHandoffV1
from hiring_platform.interviews.handoff_client import InMemoryOutreachHandoffClient
from hiring_platform.interviews.handoffs import apply_handoff
from hiring_platform.interviews.scheduler import InterviewScheduler, SchedulerTiming
from hiring_platform.persistence.database import Database
from hiring_platform.protection.fields import interview_report
from hiring_platform.protection.session import tenant_cipher
from hiring_platform.persistence.models import Application, AuditEvent, Interview
from tests.integration.conftest import TenantFactory
from tests.integration.interviews_support import (
    Seeded,
    handoff_document,
    interview,
    interviews,
    seed_application,
)

pytestmark = pytest.mark.integration

LEAD = timedelta(minutes=10)
TIMING = SchedulerTiming(
    lead=LEAD,
    grace=timedelta(minutes=15),
    status_poll=timedelta(seconds=30),
    report_poll=timedelta(seconds=30),
    report_timeout=timedelta(minutes=60),
    overrun=timedelta(minutes=60),
    max_attempts=3,
    retry_base_seconds=10,
    retry_cap_seconds=60,
)


class Crash(BaseException):
    """Stands in for the worker process dying mid-step: no handler catches it."""


@dataclass
class Clock:
    now: datetime

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now += delta

    def at(self, moment: datetime) -> None:
        self.now = moment


@dataclass
class ScriptedAgent:
    """Wraps the local fake. Scripted failures are raised before delegating; ``after_start`` runs
    after the inner start (used to simulate a crash once the start reached the agent)."""

    inner: LocalInterviewAgent
    prepare_failures: list[BaseException] = field(default_factory=list)
    start_failures: list[BaseException] = field(default_factory=list)
    report_failures: list[BaseException] = field(default_factory=list)
    after_start: list[BaseException] = field(default_factory=list)
    on_prepare: Callable[[], Awaitable[None]] | None = None
    prepared: list[PrepareRequest] = field(default_factory=list)
    starts: int = 0
    reports: int = 0

    async def prepare(self, request: PrepareRequest) -> PreparedSession:
        self.prepared.append(request)
        if self.on_prepare is not None:
            await self.on_prepare()
        if self.prepare_failures:
            raise self.prepare_failures.pop(0)
        return await self.inner.prepare(request)

    async def start(self, session_id: str) -> StartedSession:
        self.starts += 1
        if self.start_failures:
            raise self.start_failures.pop(0)
        started = await self.inner.start(session_id)
        if self.after_start:
            raise self.after_start.pop(0)
        return started

    async def status(self, session_id: str) -> SessionStatus:
        return await self.inner.status(session_id)

    async def report(self, session_id: str) -> dict[str, Any] | None:
        self.reports += 1
        if self.report_failures:
            raise self.report_failures.pop(0)
        return await self.inner.report(session_id)


@dataclass
class Rig:
    db: Database
    seeded: Seeded
    clock: Clock
    agent: ScriptedAgent
    handoffs: InMemoryOutreachHandoffClient
    storage: InMemoryObjectStorage
    starts_at: datetime
    slot_id: UUID

    def scheduler(self, owner: str = "sched-a") -> InterviewScheduler:
        async def tenants() -> list[UUID]:
            return [self.seeded.tenant_id]

        return InterviewScheduler(
            self.db,
            self.agent,
            self.handoffs,
            self.storage,
            TIMING,
            tenants,
            owner=owner,
            lease_seconds=120,
            rng=random.Random(7),
            clock=self.clock,
        )

    async def run(self, owner: str = "sched-a") -> int:
        return await self.scheduler(owner).run_due()

    async def schedule(self, *, slot_id: UUID | None = None, starts_at: datetime | None = None,
                       store: bool = True) -> UUID:  # fmt: skip
        document = handoff_document(
            self.seeded.outreach_record_id,
            slot_id=slot_id or self.slot_id,
            starts_at=starts_at or self.starts_at,
        )
        if store:
            self.handoffs.handoffs[self.seeded.outreach_record_id] = document
        async with self.db.tenant_transaction(self.seeded.tenant_id) as session:
            application = await session.scalar(
                select(Application).where(Application.id == self.seeded.application_id)
            )
            assert application is not None
            outcome = await apply_handoff(
                session,
                tenant_id=self.seeded.tenant_id,
                application=application,
                handoff=ScheduledHandoffV1.model_validate(document),
                lead=LEAD,
                correlation_id=uuid4(),
                source_event_id=None,
            )
        assert outcome.interview_id is not None
        return outcome.interview_id

    async def row(self, interview_id: UUID) -> Interview:
        return await interview(self.db, self.seeded.tenant_id, interview_id)

    async def audit_actions(self, interview_id: UUID) -> list[str]:
        async with self.db.tenant_transaction(self.seeded.tenant_id) as session:
            return list(
                (
                    await session.scalars(
                        select(AuditEvent.action)
                        .where(AuditEvent.subject_id == str(interview_id))
                        .order_by(AuditEvent.sequence_number)
                    )
                ).all()
            )


@pytest.fixture
async def rig(app_db: Database, make_tenant: TenantFactory) -> Rig:
    tenant = await make_tenant()
    seeded = await seed_application(app_db, tenant)
    starts_at = (datetime.now(UTC) + timedelta(days=1)).replace(second=0, microsecond=0)
    clock = Clock(starts_at - timedelta(hours=1))
    inner = LocalInterviewAgent(environment="test", complete_after_seconds=600, clock=clock)
    return Rig(
        app_db, seeded, clock, ScriptedAgent(inner), InMemoryOutreachHandoffClient(),
        InMemoryObjectStorage(), starts_at, uuid4(),
    )  # fmt: skip


async def test_full_lifecycle_respects_timing_and_stores_the_report(rig: Rig) -> None:
    interview_id = await rig.schedule()

    assert await rig.run() == 0  # an hour before: nothing is due
    rig.clock.at(rig.starts_at - LEAD - timedelta(seconds=1))
    assert await rig.run() == 0

    rig.clock.at(rig.starts_at - LEAD)
    assert await rig.run() == 1
    row = await rig.row(interview_id)
    assert row.state == InterviewState.PREPARED.value and row.agent_session_id
    assert row.next_action_at == rig.starts_at and row.lease_token is None
    assert rig.agent.starts == 0
    [request] = rig.agent.prepared
    assert request.meeting_link == "https://meet.example/abc-defg-hij"
    assert request.job_description == "Build payment services in Java."
    assert "Skill: Java\nSkill: Spring Boot" in request.candidate_profile_text
    assert request.resume_file is None
    # Agent behaviour from the slot; the seeded job has no skill requirements.
    assert request.time_limit_minutes == 45 and request.dimensions == ("Overall",)

    rig.clock.advance(timedelta(minutes=5))
    assert await rig.run() == 0  # prepared rows wait for the slot start

    rig.clock.at(rig.starts_at)
    assert await rig.run() == 1
    row = await rig.row(interview_id)
    assert row.state == InterviewState.IN_PROGRESS.value and row.agent_bot_id
    assert row.start_requested_at == rig.starts_at and row.started_at == rig.starts_at
    assert rig.agent.starts == 1

    for _ in range(3):  # polls while the session runs
        rig.clock.advance(TIMING.status_poll)
        assert await rig.run() == 1
        assert (await rig.row(interview_id)).state == InterviewState.IN_PROGRESS.value

    rig.clock.at(rig.starts_at + timedelta(minutes=10, seconds=1))
    await rig.run()
    row = await rig.row(interview_id)
    assert row.state == InterviewState.AWAITING_REPORT.value and row.agent_completed_at

    await rig.run()  # awaiting_report is due at once
    row = await rig.row(interview_id)
    assert row.state == InterviewState.COMPLETED.value
    # Stored sealed only (V2 task 12).
    assert row.report is None and row.report_ciphertext is not None
    async with rig.db.tenant_transaction(rig.seeded.tenant_id) as session:
        report = interview_report(await tenant_cipher(session), row)
    assert report is not None and report["generated_by"] == "local-interview-agent"
    assert row.next_action_at is None and row.completed_at is not None
    assert rig.agent.starts == 1

    rig.clock.advance(timedelta(hours=5))
    assert await rig.run() == 0  # terminal rows are never claimed again
    assert await rig.audit_actions(interview_id) == [
        "interview.created", "interview.prepared", "interview.started", "interview.completed",
    ]  # fmt: skip


async def test_current_cv_is_sent_base64_ready(rig: Rig) -> None:
    data = b"%PDF-1.4 synthetic resume"
    sha = "a" * 64
    key = cv_object_key(rig.seeded.tenant_id, rig.seeded.candidate_id, sha)
    await rig.storage.put(key, data, "application/pdf")
    async with rig.db.tenant_transaction(rig.seeded.tenant_id) as session:
        await session.execute(
            text(
                "INSERT INTO candidate_cvs (id, tenant_id, candidate_id, provider, object_key,"
                " filename, media_type, size_bytes, sha256, status, is_current) VALUES (:id, :t,"
                " :c, 'naukri', :k, 'asha.pdf', 'application/pdf', :n, :s, 'accepted', true)"
            ),
            {"id": uuid4(), "t": rig.seeded.tenant_id, "c": rig.seeded.candidate_id, "k": key,
             "n": len(data), "s": sha},
        )  # fmt: skip
    await rig.schedule()
    rig.clock.at(rig.starts_at - LEAD)
    await rig.run()
    [request] = rig.agent.prepared
    assert request.resume_file is not None
    assert (request.resume_file.filename, request.resume_file.data) == ("asha.pdf", data)


async def test_transient_prepare_errors_back_off_then_fail(rig: Rig) -> None:
    interview_id = await rig.schedule()
    rig.agent.prepare_failures = [AgentUnavailableError("http_503") for _ in range(3)]
    rig.clock.at(rig.starts_at - LEAD)

    await rig.run()
    row = await rig.row(interview_id)
    assert (row.state, row.attempts, row.last_error_code) == ("scheduled", 1, "http_503")
    first_delay = row.next_action_at - rig.clock.now  # type: ignore[operator]
    assert timedelta(seconds=7.5) <= first_delay <= timedelta(seconds=12.5)
    assert await rig.run() == 0  # not due during the backoff

    rig.clock.now = row.next_action_at  # type: ignore[assignment]
    await rig.run()
    row = await rig.row(interview_id)
    assert row.attempts == 2
    second_delay = row.next_action_at - rig.clock.now  # type: ignore[operator]
    assert timedelta(seconds=15) <= second_delay <= timedelta(seconds=25)

    rig.clock.now = row.next_action_at  # type: ignore[assignment]
    await rig.run()  # third failure reaches max_attempts
    row = await rig.row(interview_id)
    assert (row.state, row.failure_code) == ("failed", "http_503")
    assert row.next_action_at is None and row.failed_at is not None


async def test_transient_error_then_success_resets_attempts(rig: Rig) -> None:
    interview_id = await rig.schedule()
    rig.agent.prepare_failures = [AgentUnavailableError("transport_ConnectError")]
    rig.clock.at(rig.starts_at - LEAD)
    await rig.run()
    rig.clock.advance(timedelta(minutes=1))
    await rig.run()
    row = await rig.row(interview_id)
    assert (row.state, row.attempts, row.last_error_code) == ("prepared", 0, None)


async def test_agent_400_fails_terminally(rig: Rig) -> None:
    interview_id = await rig.schedule()
    rig.agent.prepare_failures = [
        AgentRejectedError(400, field="meeting_link", message="not a meet link")
    ]
    rig.clock.at(rig.starts_at - LEAD)
    await rig.run()
    row = await rig.row(interview_id)
    assert (row.state, row.failure_code) == ("failed", "agent_validation_failed")
    assert row.failure_detail == {
        "status_code": 400, "field": "meeting_link", "message": "not a meet link"
    }  # fmt: skip
    rig.clock.advance(timedelta(hours=2))
    assert await rig.run() == 0
    assert len(rig.agent.prepared) == 1


async def test_crash_after_start_reached_agent_is_reconciled_without_second_start(
    rig: Rig,
) -> None:
    interview_id = await rig.schedule()
    rig.clock.at(rig.starts_at - LEAD)
    await rig.run()
    rig.clock.at(rig.starts_at)
    rig.agent.after_start = [Crash()]
    with pytest.raises(Crash):
        await rig.run("sched-a")
    row = await rig.row(interview_id)
    assert row.state == InterviewState.STARTING.value and row.lease_owner == "sched-a"
    assert rig.agent.starts == 1

    rig.clock.advance(timedelta(seconds=60))
    assert await rig.run("sched-b") == 0  # the crashed worker's lease is still live
    rig.clock.advance(timedelta(seconds=61))
    assert await rig.run("sched-b") == 1
    row = await rig.row(interview_id)
    assert row.state == InterviewState.IN_PROGRESS.value
    assert rig.agent.starts == 1  # status said in_progress: start was not repeated


async def test_crash_before_start_reached_agent_starts_once(rig: Rig) -> None:
    interview_id = await rig.schedule()
    rig.clock.at(rig.starts_at - LEAD)
    await rig.run()
    rig.clock.at(rig.starts_at)
    rig.agent.start_failures = [Crash()]
    with pytest.raises(Crash):
        await rig.run("sched-a")
    assert (await rig.row(interview_id)).state == InterviewState.STARTING.value

    rig.clock.advance(timedelta(seconds=121))
    await rig.run("sched-b")  # status says prepared: start now
    row = await rig.row(interview_id)
    assert row.state == InterviewState.IN_PROGRESS.value
    assert rig.agent.starts == 2  # the crashed call plus the one real start
    assert rig.agent.inner.sessions[row.agent_session_id or ""].state == "in_progress"


async def test_ambiguous_start_failure_reads_status_before_retrying(rig: Rig) -> None:
    interview_id = await rig.schedule()
    rig.clock.at(rig.starts_at - LEAD)
    await rig.run()
    rig.clock.at(rig.starts_at)
    rig.agent.after_start = [AgentUnavailableError("transport_ReadTimeout")]
    await rig.run()
    row = await rig.row(interview_id)
    assert (row.state, row.attempts) == (InterviewState.STARTING.value, 1)
    rig.clock.now = row.next_action_at  # type: ignore[assignment]
    await rig.run()
    assert (await rig.row(interview_id)).state == InterviewState.IN_PROGRESS.value
    assert rig.agent.starts == 1


async def test_missed_start_window_fails_without_starting(rig: Rig) -> None:
    interview_id = await rig.schedule()
    rig.clock.at(rig.starts_at + TIMING.grace + timedelta(seconds=1))
    await rig.run()
    row = await rig.row(interview_id)
    assert (row.state, row.failure_code) == ("failed", "start_window_missed")
    assert rig.agent.prepared == [] and rig.agent.starts == 0


async def test_report_poll_waits_then_times_out(rig: Rig) -> None:
    interview_id = await rig.schedule()
    rig.clock.at(rig.starts_at - LEAD)
    await rig.run()
    rig.clock.at(rig.starts_at)
    await rig.run()
    rig.clock.at(rig.starts_at + timedelta(minutes=11))
    await rig.run()
    assert (await rig.row(interview_id)).state == InterviewState.AWAITING_REPORT.value

    rig.agent.inner.report = _never_ready  # type: ignore[method-assign]
    await rig.run()
    row = await rig.row(interview_id)
    assert row.state == InterviewState.AWAITING_REPORT.value
    assert row.next_action_at == rig.clock.now + TIMING.report_poll
    rig.clock.advance(TIMING.report_timeout + timedelta(seconds=1))
    await rig.run()
    row = await rig.row(interview_id)
    assert (row.state, row.failure_code, row.report) == ("failed", "report_timeout", None)


async def _never_ready(session_id: str) -> dict[str, Any] | None:
    return None


async def test_lost_agent_session_fails(rig: Rig) -> None:
    interview_id = await rig.schedule()
    rig.clock.at(rig.starts_at - LEAD)
    await rig.run()
    rig.clock.at(rig.starts_at)
    await rig.run()
    rig.agent.inner.sessions.clear()  # e.g. the local fake restarted
    rig.clock.advance(TIMING.status_poll)
    await rig.run()
    row = await rig.row(interview_id)
    assert (row.state, row.failure_code) == ("failed", "agent_session_lost")


async def test_handoff_refresh_with_new_slot_supersedes_before_prepare(rig: Rig) -> None:
    interview_id = await rig.schedule()
    new_slot, later = uuid4(), rig.starts_at + timedelta(days=1)
    rig.handoffs.handoffs[rig.seeded.outreach_record_id] = handoff_document(
        rig.seeded.outreach_record_id, slot_id=new_slot, starts_at=later
    )
    rig.clock.at(rig.starts_at - LEAD)
    await rig.run()
    old, new = await interviews(rig.db, rig.seeded.tenant_id)
    assert old.id == interview_id
    assert (old.state, old.superseded_by) == ("superseded", new.id)
    assert (new.state, new.confirmed_slot_id, new.starts_at) == ("scheduled", new_slot, later)
    assert rig.agent.prepared == []


async def test_reschedule_during_prepare_drops_the_stale_settlement(rig: Rig) -> None:
    """Lease fencing: a reschedule supersedes the row while the scheduler is mid-prepare, so the
    scheduler's settlement matches no row and the superseded state stands."""

    interview_id = await rig.schedule()

    async def reschedule() -> None:
        rig.agent.on_prepare = None
        await rig.schedule(slot_id=uuid4(), starts_at=rig.starts_at + timedelta(hours=3),
                           store=False)  # fmt: skip

    rig.agent.on_prepare = reschedule
    rig.clock.at(rig.starts_at - LEAD)
    await rig.run()
    old = await rig.row(interview_id)
    assert old.state == InterviewState.SUPERSEDED.value
    assert old.agent_session_id is None and old.lease_token is None
    rows = await interviews(rig.db, rig.seeded.tenant_id)
    assert [r.state for r in rows] == ["superseded", "scheduled"]


async def test_two_schedulers_never_claim_the_same_row(rig: Rig) -> None:
    interview_id = await rig.schedule()
    rig.clock.at(rig.starts_at - LEAD)
    acted = await asyncio.gather(rig.run("sched-a"), rig.run("sched-b"))
    assert sorted(acted) == [0, 1]
    assert len(rig.agent.prepared) == 1
    assert (await rig.row(interview_id)).state == InterviewState.PREPARED.value
