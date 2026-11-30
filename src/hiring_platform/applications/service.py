"""Application creation and (re-)evaluation.

``ensure`` creates the single application for a candidate and job if it does not exist; the
unique constraint on (tenant, job, candidate) backs this up. Evaluation (match filter and
readiness) is added in Wave 6; until then a new application waits as ``incomplete`` with the
missing item ``evaluation_pending``.
"""

from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from hiring_platform.domain.enums import ApplicationStatus, JobStatus
from hiring_platform.persistence.models import Application, JobOpening


class ApplicationService:
    async def ensure(
        self,
        session: AsyncSession,
        *,
        tenant_id: UUID,
        job_id: UUID,
        candidate_id: UUID,
        correlation_id: UUID,
    ) -> UUID | None:
        """Return the application ID, or ``None`` when the job is not open."""

        status = await session.scalar(select(JobOpening.status).where(JobOpening.id == job_id))
        existing = await session.scalar(
            select(Application.id).where(
                Application.job_id == job_id, Application.candidate_id == candidate_id
            )
        )
        if existing is not None:
            return existing
        if status != JobStatus.OPEN.value:
            return None
        application_id = uuid4()
        result = await session.execute(
            pg_insert(Application)
            .values(
                id=application_id,
                tenant_id=tenant_id,
                job_id=job_id,
                candidate_id=candidate_id,
                status=ApplicationStatus.INCOMPLETE.value,
                missing_items=["evaluation_pending"],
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
        return created

    async def candidate_changed(
        self, session: AsyncSession, tenant_id: UUID, candidate_id: UUID
    ) -> None:
        """Hook for re-evaluating a candidate's unforwarded applications (Wave 6)."""
