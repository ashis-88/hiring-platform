"""Applications: creation, evaluation, overrides and listing (Requirements 8, 9, 13.3).

Evaluation runs the match filter, then readiness, and sets the status:

- match fails and no override: ``excluded``;
- something is missing: ``incomplete``;
- otherwise ``ready`` (an ``approved`` application that is still ready stays ``approved``).

Applications that have reached outreach (``forwarding``, ``forwarded``) or failed forwarding
(``forward_rejected``, ``forward_failed``, which wait for a recruiter) are never re-evaluated
automatically. Every evaluation that changes anything bumps the application's version.

``after_evaluation`` lets forwarding (Wave 7) react inside the same transaction, for example by
queueing an automatic forward when an application in an ``auto`` job becomes ready.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import any_, exists, literal, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from hiring_platform.applications.contracts import ApplicationListOut, ApplicationOut
from hiring_platform.applications.match_filter import CandidateFacts, MatchSettings, evaluate
from hiring_platform.applications.readiness import ReadinessFacts, missing_items
from hiring_platform.audit.audit import AuditEntry, AuditOutcome, AuditRecorder
from hiring_platform.domain.actor import Actor
from hiring_platform.domain.enums import ApplicationStatus, ContactKind, JobStatus, SkillKind
from hiring_platform.errors import conflict, not_found
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import (
    Application,
    Candidate,
    CandidateContact,
    CandidateCV,
    JobOpening,
    JobSkillRequirement,
    JobSlot,
)

REEVALUATED = frozenset(
    {
        ApplicationStatus.EXCLUDED.value,
        ApplicationStatus.INCOMPLETE.value,
        ApplicationStatus.READY.value,
        ApplicationStatus.APPROVED.value,
    }
)

type AfterEvaluation = Callable[[AsyncSession, Application, JobOpening], Awaitable[None]]


@dataclass
class ApplicationService:
    database: Database | None = None
    after_evaluation: list[AfterEvaluation] = field(default_factory=list)

    # ----- creation -----

    async def ensure(
        self,
        session: AsyncSession,
        *,
        tenant_id: UUID,
        job_id: UUID,
        candidate_id: UUID,
        correlation_id: UUID,
    ) -> UUID | None:
        """Return the application ID (evaluated), or ``None`` when the job is not open."""

        existing = await session.scalar(
            select(Application.id).where(
                Application.job_id == job_id, Application.candidate_id == candidate_id
            )
        )
        if existing is not None:
            return existing
        status = await session.scalar(select(JobOpening.status).where(JobOpening.id == job_id))
        if status != JobStatus.OPEN.value:
            return None
        result = await session.execute(
            pg_insert(Application)
            .values(
                id=uuid4(),
                tenant_id=tenant_id,
                job_id=job_id,
                candidate_id=candidate_id,
                status=ApplicationStatus.INCOMPLETE.value,
                correlation_id=correlation_id,
            )
            .on_conflict_do_nothing(index_elements=["tenant_id", "job_id", "candidate_id"])
            .returning(Application.id)
        )
        created = result.scalar_one_or_none()
        if created is None:
            return await session.scalar(
                select(Application.id).where(
                    Application.job_id == job_id, Application.candidate_id == candidate_id
                )
            )
        await self.evaluate(session, created, force=True)
        return created

    # ----- evaluation -----

    async def candidate_changed(
        self, session: AsyncSession, tenant_id: UUID, candidate_id: UUID
    ) -> None:
        ids = (
            await session.scalars(
                select(Application.id).where(
                    Application.candidate_id == candidate_id, Application.status.in_(REEVALUATED)
                )
            )
        ).all()
        for application_id in ids:
            await self.evaluate(session, application_id)

    async def job_changed(self, session: AsyncSession, tenant_id: UUID, job_id: UUID) -> None:
        ids = (
            await session.scalars(
                select(Application.id).where(
                    Application.job_id == job_id, Application.status.in_(REEVALUATED)
                )
            )
        ).all()
        for application_id in ids:
            await self.evaluate(session, application_id)

    async def expire_slots(self, tenant_id: UUID) -> int:
        """Re-evaluate applications whose job has run out of future slots (periodic job)."""

        assert self.database is not None
        now = datetime.now(UTC)
        async with self.database.tenant_transaction(tenant_id) as session:
            future = exists().where(
                JobSlot.job_id == Application.job_id, JobSlot.starts_at_utc > now
            )
            ids = (
                await session.scalars(
                    select(Application.id).where(
                        Application.status.in_(REEVALUATED),
                        ~(literal("future_slot") == any_(Application.missing_items)),
                        ~future,
                    )
                )
            ).all()
            for application_id in ids:
                await self.evaluate(session, application_id)
        return len(ids)

    async def evaluate(
        self, session: AsyncSession, application_id: UUID, *, force: bool = False
    ) -> Application:
        application = await session.scalar(
            select(Application).where(Application.id == application_id).with_for_update()
        )
        if application is None:
            raise not_found("application")
        if application.status not in REEVALUATED and not force:
            return application
        job = await session.scalar(select(JobOpening).where(JobOpening.id == application.job_id))
        candidate = await session.scalar(
            select(Candidate).where(Candidate.id == application.candidate_id)
        )
        assert job is not None and candidate is not None

        required_names = (
            await session.scalars(
                select(JobSkillRequirement.name).where(
                    JobSkillRequirement.job_id == job.id,
                    JobSkillRequirement.kind == SkillKind.REQUIRED.value,
                )
            )
        ).all()
        match = evaluate(
            CandidateFacts(
                total_experience_years=candidate.total_experience_years,
                location=candidate.location,
                preferred_locations=candidate.preferred_locations,
                skills=candidate.skills,
            ),
            MatchSettings(
                min_years=job.match_min_years,
                max_years=job.match_max_years,
                locations=job.match_locations,
                min_required_skills=job.match_min_required_skills,
                required_skill_names=required_names,
            ),
        )
        kinds = set(
            (
                await session.scalars(
                    select(CandidateContact.kind).where(
                        CandidateContact.candidate_id == candidate.id
                    )
                )
            ).all()
        )
        has_cv = (
            await session.scalar(
                select(CandidateCV.id).where(
                    CandidateCV.candidate_id == candidate.id, CandidateCV.is_current
                )
            )
        ) is not None
        future_slots = len(
            (
                await session.scalars(
                    select(JobSlot.id).where(
                        JobSlot.job_id == job.id, JobSlot.starts_at_utc > datetime.now(UTC)
                    )
                )
            ).all()
        )
        missing = [
            item.value
            for item in missing_items(
                ReadinessFacts(
                    has_email=ContactKind.EMAIL.value in kinds,
                    has_phone=ContactKind.PHONE.value in kinds,
                    total_experience_years=candidate.total_experience_years,
                    location=candidate.location,
                    has_current_cv=has_cv,
                    snapshot_cv_allowed=job.allow_profile_snapshot_cv,
                    job_status=JobStatus(job.status),
                    future_slots=future_slots,
                    required_skills=len(required_names),
                )
            )
        ]

        if not match.passed and application.match_override is None:
            status = ApplicationStatus.EXCLUDED
        elif missing:
            status = ApplicationStatus.INCOMPLETE
        elif application.status == ApplicationStatus.APPROVED.value:
            status = ApplicationStatus.APPROVED
        else:
            status = ApplicationStatus.READY

        values: dict[str, Any] = {
            "status": status.value,
            "match_result": match.to_json(),
            "missing_items": missing,
        }
        if status is not ApplicationStatus.APPROVED:
            values.update(approved_by=None, approved_at=None)
        current: dict[str, Any] = {
            "status": application.status,
            "match_result": application.match_result,
            "missing_items": list(application.missing_items),
        }
        if status is not ApplicationStatus.APPROVED:
            current.update(approved_by=application.approved_by, approved_at=application.approved_at)
        if current != values:
            await session.execute(
                update(Application)
                .where(Application.id == application_id)
                .values(**values, version=Application.version + 1, updated_at=datetime.now(UTC))
            )
            refreshed = await session.scalar(
                select(Application)
                .where(Application.id == application_id)
                .execution_options(populate_existing=True)
            )
            assert refreshed is not None
            application = refreshed
        for hook in self.after_evaluation:
            await hook(session, application, job)
        return application

    # ----- recruiter actions -----

    async def attach(self, actor: Actor, job_id: UUID, candidate_id: UUID) -> ApplicationOut:
        assert self.database is not None
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            job = await session.scalar(select(JobOpening).where(JobOpening.id == job_id))
            if job is None:
                raise not_found("job opening")
            if job.status != JobStatus.OPEN.value:
                raise conflict("job_not_open", "Candidates can be attached only to open jobs.")
            candidate = await session.scalar(select(Candidate).where(Candidate.id == candidate_id))
            if candidate is None:
                raise not_found("candidate")
            if candidate.merged_into is not None:
                raise conflict("candidate_merged", "The candidate was merged into another one.")
            application_id = await self.ensure(
                session,
                tenant_id=actor.tenant_id,
                job_id=job_id,
                candidate_id=candidate_id,
                correlation_id=actor.correlation_id,
            )
            assert application_id is not None
            await self._audit(session, actor, application_id, "application.attached", {})
            return await self._load(session, application_id)

    async def override_match(
        self, actor: Actor, application_id: UUID, reason: str
    ) -> ApplicationOut:
        assert self.database is not None
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            application = await session.scalar(
                select(Application).where(Application.id == application_id).with_for_update()
            )
            if application is None:
                raise not_found("application")
            if application.status != ApplicationStatus.EXCLUDED.value:
                raise conflict(
                    "not_excluded", "Only an excluded application's match can be overridden."
                )
            override = {"reason": reason, "by": actor.label, "at": datetime.now(UTC).isoformat()}
            await session.execute(
                update(Application)
                .where(Application.id == application_id)
                .values(match_override=override)
            )
            await self.evaluate(session, application_id)
            await self._audit(
                session, actor, application_id, "application.match_overridden", {"reason": reason}
            )
            return await self._load(session, application_id)

    # ----- reads -----

    async def list(
        self, actor: Actor, job_id: UUID, *, status: ApplicationStatus | None
    ) -> ApplicationListOut:
        assert self.database is not None
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            if await session.scalar(select(JobOpening.id).where(JobOpening.id == job_id)) is None:
                raise not_found("job opening")
            query = (
                select(Application, Candidate.full_name)
                .join(Candidate, Candidate.id == Application.candidate_id)
                .where(Application.job_id == job_id)
                .order_by(Application.created_at, Application.id)
            )
            if status is not None:
                query = query.where(Application.status == status.value)
            rows = (await session.execute(query.limit(1000))).all()
        return ApplicationListOut(items=tuple(_out(app, name) for app, name in rows))

    async def get(self, actor: Actor, application_id: UUID) -> ApplicationOut:
        assert self.database is not None
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            return await self._load(session, application_id)

    async def _load(self, session: AsyncSession, application_id: UUID) -> ApplicationOut:
        row = (
            await session.execute(
                select(Application, Candidate.full_name)
                .join(Candidate, Candidate.id == Application.candidate_id)
                .where(Application.id == application_id)
                .execution_options(populate_existing=True)
            )
        ).one_or_none()
        if row is None:
            raise not_found("application")
        return _out(row[0], row[1])

    @staticmethod
    async def _audit(
        session: AsyncSession,
        actor: Actor,
        application_id: UUID,
        action: str,
        details: dict[str, Any],
    ) -> None:
        await AuditRecorder(session, actor.tenant_id).record(
            AuditEntry(
                actor=actor.label,
                action=action,
                subject_type="application",
                subject_id=str(application_id),
                outcome=AuditOutcome.SUCCEEDED,
                correlation_id=actor.correlation_id,
                details=details,
            )
        )


def _out(app: Application, candidate_name: str) -> ApplicationOut:
    return ApplicationOut(
        id=app.id,
        job_id=app.job_id,
        candidate_id=app.candidate_id,
        candidate_name=candidate_name,
        status=ApplicationStatus(app.status),
        match_result=app.match_result,
        match_override=app.match_override,
        missing_items=tuple(app.missing_items),
        forward_version=app.forward_version,
        approved_by=app.approved_by,
        approved_at=app.approved_at,
        outreach_record_id=app.outreach_record_id,
        outreach_intake_id=app.outreach_intake_id,
        last_forward_error=app.last_forward_error,
        forwarded_at=app.forwarded_at,
        version=app.version,
        created_at=app.created_at,
        updated_at=app.updated_at,
    )
