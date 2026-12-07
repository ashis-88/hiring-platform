"""Candidate reads and duplicate-flag resolution (Requirement 6.6).

Merging moves the absorbed candidate's partner profiles, contacts, CVs and applications to the
survivor, marks the absorbed candidate ``merged_into`` the survivor and recomputes the survivor's
fields. If both candidates already have an application for the same job, the absorbed one is
dropped, unless it has reached outreach, in which case the merge is refused: an outreach record
already exists for it and silently discarding that link would lose track of a contacted person.
"""

from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from hiring_platform.audit.audit import AuditEntry, AuditOutcome, AuditRecorder
from hiring_platform.candidates.contracts import (
    CandidateListOut,
    CandidateOut,
    CandidateSummaryOut,
    ContactOut,
    CVOut,
    DuplicateFlagListOut,
    DuplicateFlagOut,
    ResolveDuplicateIn,
    SourceProfileOut,
)
from hiring_platform.domain.actor import Actor
from hiring_platform.domain.enums import ApplicationStatus, DuplicateFlagStatus
from hiring_platform.errors import FieldError, conflict, invalid, not_found
from hiring_platform.ingestion.dedupe import lock_tenant_ingestion, recompute_candidate
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import (
    Application,
    Candidate,
    CandidateContact,
    CandidateCV,
    CandidateDuplicateFlag,
    CandidateFieldProvenance,
    CandidateSourceProfile,
)
from hiring_platform.protection.fields import contact_masked

REACHED_OUTREACH = frozenset(
    {ApplicationStatus.FORWARDING.value, ApplicationStatus.FORWARDED.value}
)

type CandidateChanged = Callable[[AsyncSession, UUID, UUID], Coroutine[Any, Any, None]]


async def _ignore(_session: AsyncSession, _tenant: UUID, _candidate: UUID) -> None:
    return None


@dataclass
class CandidateService:
    database: Database
    on_candidate_changed: CandidateChanged = field(default=_ignore)

    async def list(
        self, actor: Actor, *, q: str | None, limit: int, offset: int
    ) -> CandidateListOut:
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            query = select(Candidate).where(Candidate.merged_into.is_(None))
            if q:
                pattern = f"%{q.strip()}%"
                query = query.where(
                    or_(Candidate.full_name.ilike(pattern), Candidate.current_title.ilike(pattern))
                )
            rows = (
                await session.scalars(
                    query.order_by(Candidate.updated_at.desc(), Candidate.id)
                    .limit(limit)
                    .offset(offset)
                )
            ).all()
        return CandidateListOut(items=tuple(_summary(row) for row in rows))

    async def get(self, actor: Actor, candidate_id: UUID) -> CandidateOut:
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            return await self.load(session, candidate_id)

    async def load(self, session: AsyncSession, candidate_id: UUID) -> CandidateOut:
        candidate = await session.scalar(select(Candidate).where(Candidate.id == candidate_id))
        if candidate is None:
            raise not_found("candidate")
        contacts = (
            await session.scalars(
                select(CandidateContact)
                .where(CandidateContact.candidate_id == candidate_id)
                .order_by(CandidateContact.kind, CandidateContact.id)
            )
        ).all()
        profiles = (
            await session.scalars(
                select(CandidateSourceProfile)
                .where(CandidateSourceProfile.candidate_id == candidate_id)
                .order_by(CandidateSourceProfile.provider, CandidateSourceProfile.source_profile_id)
            )
        ).all()
        cvs = (
            await session.scalars(
                select(CandidateCV)
                .where(CandidateCV.candidate_id == candidate_id)
                .order_by(CandidateCV.fetched_at.desc())
            )
        ).all()
        provenance = (
            await session.execute(
                select(CandidateFieldProvenance.field, CandidateSourceProfile.provider)
                .join(
                    CandidateSourceProfile,
                    CandidateSourceProfile.id == CandidateFieldProvenance.source_profile_id,
                )
                .where(CandidateFieldProvenance.candidate_id == candidate_id)
            )
        ).all()
        flags = (
            await session.scalars(
                select(CandidateDuplicateFlag.id).where(
                    CandidateDuplicateFlag.status == DuplicateFlagStatus.OPEN.value,
                    or_(
                        CandidateDuplicateFlag.candidate_a == candidate_id,
                        CandidateDuplicateFlag.candidate_b == candidate_id,
                    ),
                )
            )
        ).all()
        summary = _summary(candidate)
        return CandidateOut(
            **summary.model_dump(),
            preferred_locations=tuple(candidate.preferred_locations),
            current_employer=candidate.current_employer,
            notice_period_days=candidate.notice_period_days,
            education=tuple(candidate.education or ()),
            expected_compensation=candidate.expected_compensation,
            contacts=tuple(
                ContactOut(kind=c.kind, masked_value=contact_masked(c)) for c in contacts
            ),
            source_profiles=tuple(
                SourceProfileOut(
                    provider=p.provider,
                    source_profile_id=p.source_profile_id,
                    profile_url=p.profile_url,
                    last_modified=p.last_modified,
                )
                for p in profiles
            ),
            cvs=tuple(
                CVOut(
                    id=cv.id,
                    provider=cv.provider,
                    filename=cv.filename,
                    media_type=cv.media_type,
                    size_bytes=cv.size_bytes,
                    status=cv.status,
                    rejection_reason=cv.rejection_reason,
                    is_current=cv.is_current,
                    fetched_at=cv.fetched_at,
                )
                for cv in cvs
            ),
            field_provenance={name: provider for name, provider in sorted(provenance)},
            open_duplicate_flags=tuple(sorted(flags)),
            version=candidate.version,
        )

    async def list_flags(self, actor: Actor, *, status: str | None) -> DuplicateFlagListOut:
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            query = select(CandidateDuplicateFlag).order_by(CandidateDuplicateFlag.created_at)
            if status is not None:
                query = query.where(CandidateDuplicateFlag.status == status)
            rows = (await session.scalars(query.limit(500))).all()
        return DuplicateFlagListOut(items=tuple(_flag_out(row) for row in rows))

    async def resolve_flag(
        self, actor: Actor, flag_id: UUID, body: ResolveDuplicateIn
    ) -> DuplicateFlagOut:
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            await lock_tenant_ingestion(session, actor.tenant_id)
            flag = await session.scalar(
                select(CandidateDuplicateFlag)
                .where(CandidateDuplicateFlag.id == flag_id)
                .with_for_update()
            )
            if flag is None:
                raise not_found("duplicate flag")
            if flag.status != DuplicateFlagStatus.OPEN.value:
                raise conflict("flag_resolved", "The duplicate flag is already resolved.")
            pair = {flag.candidate_a, flag.candidate_b}
            details: dict[str, Any] = {"resolution": body.resolution}
            if body.resolution == "merge":
                survivor = body.surviving_candidate_id
                if survivor is None or survivor not in pair:
                    raise invalid(
                        [
                            FieldError(
                                ("body", "surviving_candidate_id"),
                                "invalid_survivor",
                                "Name one of the flag's two candidates as the survivor.",
                            )
                        ]
                    )
                absorbed = (pair - {survivor}).pop()
                await self._merge(session, actor.tenant_id, survivor, absorbed)
                details.update(survivor=str(survivor), absorbed=str(absorbed))
                status = DuplicateFlagStatus.MERGED
            else:
                status = DuplicateFlagStatus.DISTINCT
            now = datetime.now(UTC)
            await session.execute(
                update(CandidateDuplicateFlag)
                .where(CandidateDuplicateFlag.id == flag_id)
                .values(status=status.value, resolved_by=actor.label, resolved_at=now)
            )
            if status is DuplicateFlagStatus.MERGED:
                absorbed_id = UUID(details["absorbed"])
                # Other open flags naming the absorbed candidate are moot now.
                await session.execute(
                    update(CandidateDuplicateFlag)
                    .where(
                        CandidateDuplicateFlag.status == DuplicateFlagStatus.OPEN.value,
                        or_(
                            CandidateDuplicateFlag.candidate_a == absorbed_id,
                            CandidateDuplicateFlag.candidate_b == absorbed_id,
                        ),
                    )
                    .values(
                        status=DuplicateFlagStatus.MERGED.value,
                        resolved_by=actor.label,
                        resolved_at=now,
                    )
                )
            await AuditRecorder(session, actor.tenant_id).record(
                AuditEntry(
                    actor=actor.label,
                    action="candidate.duplicate_resolved",
                    subject_type="duplicate_flag",
                    subject_id=str(flag_id),
                    outcome=AuditOutcome.SUCCEEDED,
                    correlation_id=actor.correlation_id,
                    details=details,
                )
            )
            refreshed = await session.scalar(
                select(CandidateDuplicateFlag).where(CandidateDuplicateFlag.id == flag_id)
            )
            assert refreshed is not None
            return _flag_out(refreshed)

    async def _merge(
        self, session: AsyncSession, tenant_id: UUID, survivor: UUID, absorbed: UUID
    ) -> None:
        survivor_jobs = {
            row.job_id: row.status
            for row in (
                await session.execute(
                    select(Application.job_id, Application.status).where(
                        Application.candidate_id == survivor
                    )
                )
            ).all()
        }
        absorbed_apps = (
            await session.execute(
                select(Application.id, Application.job_id, Application.status).where(
                    Application.candidate_id == absorbed
                )
            )
        ).all()
        for app_id, job_id, app_status in absorbed_apps:
            if job_id in survivor_jobs:
                if app_status in REACHED_OUTREACH:
                    raise conflict(
                        "merge_would_drop_forwarded_application",
                        "Both candidates have an application for the same job and the one to be "
                        "absorbed has already reached outreach. Keep it as the survivor instead.",
                    )
                await session.execute(delete(Application).where(Application.id == app_id))
            else:
                await session.execute(
                    update(Application)
                    .where(Application.id == app_id)
                    .values(candidate_id=survivor, version=Application.version + 1)
                )

        await session.execute(
            delete(CandidateFieldProvenance).where(
                CandidateFieldProvenance.candidate_id == absorbed
            )
        )
        for model in (CandidateSourceProfile, CandidateContact):
            await session.execute(
                update(model).where(model.candidate_id == absorbed).values(candidate_id=survivor)
            )
        survivor_has_current = await session.scalar(
            select(func.count())
            .select_from(CandidateCV)
            .where(CandidateCV.candidate_id == survivor, CandidateCV.is_current)
        )
        if survivor_has_current:
            await session.execute(
                update(CandidateCV)
                .where(CandidateCV.candidate_id == absorbed)
                .values(is_current=False)
            )
        await session.execute(
            update(CandidateCV)
            .where(CandidateCV.candidate_id == absorbed)
            .values(candidate_id=survivor)
        )
        await session.execute(
            update(Candidate)
            .where(Candidate.id == absorbed)
            .values(merged_into=survivor, version=Candidate.version + 1)
        )
        await recompute_candidate(session, tenant_id, survivor)
        await self.on_candidate_changed(session, tenant_id, survivor)


def _summary(row: Candidate) -> CandidateSummaryOut:
    return CandidateSummaryOut(
        id=row.id,
        full_name=row.full_name,
        location=row.location,
        total_experience_years=row.total_experience_years,
        current_title=row.current_title,
        skills=tuple(row.skills),
        updated_at=row.updated_at,
    )


def _flag_out(row: CandidateDuplicateFlag) -> DuplicateFlagOut:
    return DuplicateFlagOut(
        id=row.id,
        candidate_a=row.candidate_a,
        candidate_b=row.candidate_b,
        reason=row.reason,
        details=row.details,
        status=row.status,
        resolved_by=row.resolved_by,
        resolved_at=row.resolved_at,
        created_at=row.created_at,
    )
