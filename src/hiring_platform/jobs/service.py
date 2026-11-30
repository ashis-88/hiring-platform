"""Job-opening lifecycle: create, update with optimistic versions, open, close, partner refs.

Every write runs in one tenant transaction together with its audit event. Listeners registered in
``change_listeners`` run inside that same transaction after a job's content or status changes, so
dependent state (application re-evaluation) commits or rolls back with the change.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol
from uuid import UUID, uuid4

from sqlalchemy import delete, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from hiring_platform.audit.audit import AuditEntry, AuditOutcome, AuditRecorder
from hiring_platform.domain.actor import Actor
from hiring_platform.domain.enums import JobStatus, SkillKind
from hiring_platform.errors import DomainError, FieldError, conflict, invalid, not_found
from hiring_platform.jobs.contracts import (
    JobCreate,
    JobListOut,
    JobOut,
    JobSummaryOut,
    JobUpdate,
    MatchFilterIn,
    MatchFilterOut,
    ProviderRefIn,
    SkillRequirementIn,
    SkillRequirementOut,
    SlotIn,
    SlotOut,
)
from hiring_platform.jobs.slots import NormalizedSlot, SlotError, normalize_slot
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import (
    JobOpening,
    JobProviderRef,
    JobSkillRequirement,
    JobSlot,
)

ALLOWED_TRANSITIONS: frozenset[tuple[JobStatus, JobStatus]] = frozenset(
    {
        (JobStatus.DRAFT, JobStatus.OPEN),
        (JobStatus.OPEN, JobStatus.CLOSED),
        (JobStatus.DRAFT, JobStatus.CLOSED),
    }
)


class JobChangeListener(Protocol):
    async def __call__(self, session: AsyncSession, tenant_id: UUID, job_id: UUID) -> None: ...


def version_mismatch() -> DomainError:
    return DomainError(
        code="version_mismatch",
        message="The job opening was changed by someone else; reload it and retry.",
        status_code=412,
    )


def _validate_skills(
    required: Sequence[SkillRequirementIn], preferred: Sequence[SkillRequirementIn]
) -> list[FieldError]:
    errors: list[FieldError] = []
    seen: set[str] = set()
    for kind, items in (("required_skills", required), ("preferred_skills", preferred)):
        for index, item in enumerate(items):
            if item.requirement_id in seen:
                errors.append(
                    FieldError(
                        ("body", kind, index, "requirement_id"),
                        "duplicate_requirement_id",
                        "Requirement identifiers must be unique across required and preferred.",
                    )
                )
            seen.add(item.requirement_id)
    return errors


def _normalize_slots(slots: Sequence[SlotIn]) -> tuple[list[NormalizedSlot], list[FieldError]]:
    normalized: list[NormalizedSlot] = []
    errors: list[FieldError] = []
    seen: set[tuple[datetime, int]] = set()
    for index, slot in enumerate(slots):
        try:
            value = normalize_slot(slot.local_start, slot.timezone_name, slot.duration_minutes)
        except SlotError as exc:
            location = "timezone_name" if exc.problem == "unknown_timezone" else "local_start"
            errors.append(
                FieldError(("body", "slots", index, location), exc.problem.value, str(exc.problem))
            )
            continue
        key = (value.starts_at_utc, value.duration_minutes)
        if key in seen:
            errors.append(
                FieldError(("body", "slots", index), "duplicate_slot", "The slot is listed twice.")
            )
            continue
        seen.add(key)
        normalized.append(value)
    return normalized, errors


@dataclass
class JobService:
    database: Database
    change_listeners: list[JobChangeListener] = field(default_factory=list)

    # ----- reads -----

    async def get(self, actor: Actor, job_id: UUID) -> JobOut:
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            return await self._load(session, job_id)

    async def list(
        self, actor: Actor, *, status: JobStatus | None, limit: int, offset: int
    ) -> JobListOut:
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            query = select(JobOpening).order_by(JobOpening.created_at.desc(), JobOpening.id)
            if status is not None:
                query = query.where(JobOpening.status == status.value)
            rows = (await session.scalars(query.limit(limit).offset(offset))).all()
        return JobListOut(
            items=tuple(
                JobSummaryOut(
                    id=row.id,
                    status=JobStatus(row.status),
                    title=row.title,
                    company_name=row.company_name,
                    version=row.version,
                    created_at=row.created_at,
                )
                for row in rows
            )
        )

    # ----- writes -----

    async def create(self, actor: Actor, data: JobCreate) -> JobOut:
        errors = _validate_skills(data.required_skills, data.preferred_skills)
        slots, slot_errors = _normalize_slots(data.slots)
        if errors or slot_errors:
            raise invalid([*errors, *slot_errors])
        job_id = uuid4()
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            await session.execute(
                insert(JobOpening).values(
                    id=job_id,
                    tenant_id=actor.tenant_id,
                    status=JobStatus.DRAFT.value,
                    title=data.title,
                    jd_full_text=data.jd_full_text,
                    role_title=data.role_title,
                    company_name=data.company_name,
                    company_location=data.company_location,
                    seniority=data.seniority,
                    forwarding_mode=data.forwarding_mode.value,
                    daily_forward_cap=data.daily_forward_cap,
                    allow_profile_snapshot_cv=data.allow_profile_snapshot_cv,
                    **self._match_columns(data.match_filter),
                )
            )
            await self._replace_skills(
                session, actor.tenant_id, job_id, data.required_skills, data.preferred_skills
            )
            await self._replace_slots(session, actor.tenant_id, job_id, slots)
            await self._audit(session, actor, job_id, "job.created", {"status": "draft"})
            return await self._load(session, job_id)

    async def update(
        self, actor: Actor, job_id: UUID, expected_version: int, data: JobUpdate
    ) -> JobOut:
        changes = data.model_dump(exclude_unset=True)
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            job = await self._lock(session, job_id)
            if job.version != expected_version:
                raise version_mismatch()
            if job.status == JobStatus.CLOSED.value:
                raise conflict("job_closed", "A closed job opening cannot be changed.")

            current = await self._load(session, job_id)
            required = data.required_skills if "required_skills" in changes else None
            preferred = data.preferred_skills if "preferred_skills" in changes else None
            new_required = required if required is not None else _as_inputs(current.required_skills)
            new_preferred = (
                preferred if preferred is not None else _as_inputs(current.preferred_skills)
            )
            errors = _validate_skills(new_required, new_preferred)
            slots: list[NormalizedSlot] | None = None
            if data.slots is not None:
                slots, slot_errors = _normalize_slots(data.slots)
                errors.extend(slot_errors)
            if errors:
                raise invalid(errors)

            values: dict[str, Any] = {}
            for name in (
                "title",
                "jd_full_text",
                "role_title",
                "company_name",
                "company_location",
                "seniority",
                "daily_forward_cap",
                "allow_profile_snapshot_cv",
            ):
                if name in changes:
                    values[name] = changes[name]
            if data.forwarding_mode is not None:
                values["forwarding_mode"] = data.forwarding_mode.value
            if data.match_filter is not None:
                values.update(self._match_columns(data.match_filter))
            if required is not None or preferred is not None:
                await self._replace_skills(
                    session, actor.tenant_id, job_id, new_required, new_preferred
                )
            if slots is not None:
                await self._replace_slots(session, actor.tenant_id, job_id, slots)

            if job.status == JobStatus.OPEN.value:
                self._require_openable(new_required, await self._future_slot_count(session, job_id))

            await session.execute(
                update(JobOpening)
                .where(JobOpening.id == job_id)
                .values(**values, version=job.version + 1, updated_at=_now())
            )
            await self._audit(
                session, actor, job_id, "job.updated", {"fields": sorted(changes.keys())}
            )
            await self._notify(session, actor.tenant_id, job_id)
            return await self._load(session, job_id)

    async def open(self, actor: Actor, job_id: UUID, expected_version: int | None) -> JobOut:
        return await self._transition(actor, job_id, JobStatus.OPEN, expected_version)

    async def close(self, actor: Actor, job_id: UUID, expected_version: int | None) -> JobOut:
        return await self._transition(actor, job_id, JobStatus.CLOSED, expected_version)

    async def set_provider_refs(
        self, actor: Actor, job_id: UUID, refs: Sequence[ProviderRefIn]
    ) -> JobOut:
        unique = {(ref.provider.value, ref.external_job_ref) for ref in refs}
        if len(unique) != len(refs):
            raise invalid(
                [FieldError(("body", "refs"), "duplicate_ref", "A reference is listed twice.")]
            )
        try:
            async with self.database.tenant_transaction(actor.tenant_id) as session:
                job = await self._lock(session, job_id)
                if job.status == JobStatus.CLOSED.value:
                    raise conflict("job_closed", "A closed job opening cannot be changed.")
                await session.execute(delete(JobProviderRef).where(JobProviderRef.job_id == job_id))
                if unique:
                    await session.execute(
                        insert(JobProviderRef),
                        [
                            {
                                "tenant_id": actor.tenant_id,
                                "job_id": job_id,
                                "provider": provider,
                                "external_job_ref": ref,
                            }
                            for provider, ref in sorted(unique)
                        ],
                    )
                await session.execute(
                    update(JobOpening)
                    .where(JobOpening.id == job_id)
                    .values(version=job.version + 1, updated_at=_now())
                )
                await self._audit(
                    session, actor, job_id, "job.provider_refs_updated", {"count": len(unique)}
                )
                return await self._load(session, job_id)
        except IntegrityError as exc:
            raise conflict(
                "provider_ref_in_use", "A partner job reference is already mapped to another job."
            ) from exc

    # ----- internals -----

    async def _transition(
        self, actor: Actor, job_id: UUID, target: JobStatus, expected_version: int | None
    ) -> JobOut:
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            job = await self._lock(session, job_id)
            if expected_version is not None and job.version != expected_version:
                raise version_mismatch()
            current = JobStatus(job.status)
            if (current, target) not in ALLOWED_TRANSITIONS:
                raise conflict(
                    "invalid_transition",
                    f"A {current.value} job opening cannot become {target.value}.",
                )
            now = _now()
            values: dict[str, Any] = {"status": target.value, "version": job.version + 1}
            if target is JobStatus.OPEN:
                loaded = await self._load(session, job_id)
                self._require_openable(
                    _as_inputs(loaded.required_skills),
                    await self._future_slot_count(session, job_id),
                )
                values["opened_at"] = now
            else:
                values["closed_at"] = now
            await session.execute(
                update(JobOpening).where(JobOpening.id == job_id).values(**values, updated_at=now)
            )
            await self._audit(
                session,
                actor,
                job_id,
                f"job.{'opened' if target is JobStatus.OPEN else 'closed'}",
                {"from": current.value, "to": target.value},
            )
            await self._notify(session, actor.tenant_id, job_id)
            return await self._load(session, job_id)

    @staticmethod
    def _require_openable(required: Sequence[SkillRequirementIn], future_slots: int) -> None:
        errors: list[FieldError] = []
        if not required:
            errors.append(
                FieldError(
                    ("body", "required_skills"),
                    "required_skills_empty",
                    "An open job opening needs at least one required skill.",
                )
            )
        if future_slots == 0:
            errors.append(
                FieldError(
                    ("body", "slots"),
                    "no_future_slot",
                    "An open job opening needs at least one interview slot in the future.",
                )
            )
        if errors:
            raise DomainError(
                code="job_not_openable",
                message="The job opening is missing what outreach needs.",
                status_code=422,
                errors=errors,
            )

    @staticmethod
    async def _future_slot_count(session: AsyncSession, job_id: UUID) -> int:
        rows = await session.scalars(
            select(JobSlot.id).where(JobSlot.job_id == job_id, JobSlot.starts_at_utc > _now())
        )
        return len(rows.all())

    @staticmethod
    def _match_columns(match: MatchFilterIn) -> dict[str, Any]:
        return {
            "match_min_years": match.min_years,
            "match_max_years": match.max_years,
            "match_locations": list(match.locations),
            "match_min_required_skills": match.min_required_skills,
        }

    @staticmethod
    async def _lock(session: AsyncSession, job_id: UUID) -> JobOpening:
        job = await session.scalar(
            select(JobOpening).where(JobOpening.id == job_id).with_for_update()
        )
        if job is None:
            raise not_found("job opening")
        return job

    @staticmethod
    async def _replace_skills(
        session: AsyncSession,
        tenant_id: UUID,
        job_id: UUID,
        required: Sequence[SkillRequirementIn],
        preferred: Sequence[SkillRequirementIn],
    ) -> None:
        await session.execute(
            delete(JobSkillRequirement).where(JobSkillRequirement.job_id == job_id)
        )
        rows = [
            {
                "id": uuid4(),
                "tenant_id": tenant_id,
                "job_id": job_id,
                "requirement_id": item.requirement_id,
                "kind": kind.value,
                "name": item.name,
                "minimum_years": item.minimum_years,
            }
            for kind, items in ((SkillKind.REQUIRED, required), (SkillKind.PREFERRED, preferred))
            for item in items
        ]
        if rows:
            await session.execute(insert(JobSkillRequirement), rows)

    @staticmethod
    async def _replace_slots(
        session: AsyncSession, tenant_id: UUID, job_id: UUID, slots: Sequence[NormalizedSlot]
    ) -> None:
        await session.execute(delete(JobSlot).where(JobSlot.job_id == job_id))
        if slots:
            await session.execute(
                insert(JobSlot),
                [
                    {
                        "id": uuid4(),
                        "tenant_id": tenant_id,
                        "job_id": job_id,
                        "local_start": slot.local_start,
                        "timezone_name": slot.timezone_name,
                        "duration_minutes": slot.duration_minutes,
                        "starts_at_utc": slot.starts_at_utc,
                    }
                    for slot in slots
                ],
            )

    async def _notify(self, session: AsyncSession, tenant_id: UUID, job_id: UUID) -> None:
        for listener in self.change_listeners:
            await listener(session, tenant_id, job_id)

    @staticmethod
    async def _audit(
        session: AsyncSession, actor: Actor, job_id: UUID, action: str, details: dict[str, Any]
    ) -> None:
        await AuditRecorder(session, actor.tenant_id).record(
            AuditEntry(
                actor=actor.label,
                action=action,
                subject_type="job_opening",
                subject_id=str(job_id),
                outcome=AuditOutcome.SUCCEEDED,
                correlation_id=actor.correlation_id,
                details=details,
            )
        )

    @staticmethod
    async def _load(session: AsyncSession, job_id: UUID) -> JobOut:
        job = await session.scalar(select(JobOpening).where(JobOpening.id == job_id))
        if job is None:
            raise not_found("job opening")
        skills = (
            await session.scalars(
                select(JobSkillRequirement)
                .where(JobSkillRequirement.job_id == job_id)
                .order_by(JobSkillRequirement.kind, JobSkillRequirement.requirement_id)
            )
        ).all()
        slots = (
            await session.scalars(
                select(JobSlot).where(JobSlot.job_id == job_id).order_by(JobSlot.starts_at_utc)
            )
        ).all()
        refs = (
            await session.scalars(
                select(JobProviderRef)
                .where(JobProviderRef.job_id == job_id)
                .order_by(JobProviderRef.provider, JobProviderRef.external_job_ref)
            )
        ).all()

        def skill_out(kind: SkillKind) -> tuple[SkillRequirementOut, ...]:
            return tuple(
                SkillRequirementOut(
                    requirement_id=s.requirement_id, name=s.name, minimum_years=s.minimum_years
                )
                for s in skills
                if s.kind == kind.value
            )

        return JobOut(
            id=job.id,
            status=JobStatus(job.status),
            title=job.title,
            jd_full_text=job.jd_full_text,
            role_title=job.role_title,
            company_name=job.company_name,
            company_location=job.company_location,
            seniority=job.seniority,
            required_skills=skill_out(SkillKind.REQUIRED),
            preferred_skills=skill_out(SkillKind.PREFERRED),
            slots=tuple(
                SlotOut(
                    id=s.id,
                    local_start=s.local_start,
                    timezone_name=s.timezone_name,
                    duration_minutes=s.duration_minutes,
                    starts_at_utc=s.starts_at_utc,
                )
                for s in slots
            ),
            match_filter=MatchFilterOut(
                min_years=job.match_min_years,
                max_years=job.match_max_years,
                locations=tuple(job.match_locations),
                min_required_skills=job.match_min_required_skills,
            ),
            forwarding_mode=job.forwarding_mode,  # type: ignore[arg-type]
            daily_forward_cap=job.daily_forward_cap,
            allow_profile_snapshot_cv=job.allow_profile_snapshot_cv,
            provider_refs=tuple(
                ProviderRefIn(provider=r.provider, external_job_ref=r.external_job_ref)  # type: ignore[arg-type]
                for r in refs
            ),
            version=job.version,
            created_at=job.created_at,
            updated_at=job.updated_at,
            opened_at=job.opened_at,
            closed_at=job.closed_at,
        )


def _as_inputs(skills: Sequence[SkillRequirementOut]) -> tuple[SkillRequirementIn, ...]:
    return tuple(
        SkillRequirementIn(
            requirement_id=s.requirement_id, name=s.name, minimum_years=s.minimum_years
        )
        for s in skills
    )


def _now() -> datetime:
    return datetime.now(UTC)
