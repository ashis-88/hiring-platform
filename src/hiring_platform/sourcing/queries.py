"""Sourcing queries: saved partner searches attached to a job opening (Requirement 3.1, 3.2)."""

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any, Self
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from hiring_platform.audit.audit import AuditEntry, AuditOutcome, AuditRecorder
from hiring_platform.domain.actor import Actor
from hiring_platform.domain.enums import JobStatus, SourceProvider, SourcingRunStatus
from hiring_platform.errors import conflict, not_found
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import JobOpening, SourcingQuery, SourcingRun

Term = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Years = Annotated[Decimal, Field(ge=0, le=70, max_digits=4, decimal_places=2)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SourcingQueryIn(_Strict):
    provider: SourceProvider
    keywords: tuple[Term, ...] = Field(default=(), max_length=20)
    locations: tuple[Term, ...] = Field(default=(), max_length=20)
    min_years: Years | None = None
    max_years: Years | None = None
    result_cap: int = Field(default=200, ge=1, le=10_000)
    interval_minutes: int = Field(default=360, ge=5, le=10_080)
    enabled: bool = True

    @model_validator(mode="after")
    def _range(self) -> Self:
        if (
            self.min_years is not None
            and self.max_years is not None
            and self.min_years > self.max_years
        ):
            raise ValueError("min_years must not exceed max_years")
        return self


class SourcingQueryUpdate(_Strict):
    keywords: tuple[Term, ...] | None = Field(default=None, max_length=20)
    locations: tuple[Term, ...] | None = Field(default=None, max_length=20)
    min_years: Years | None = None
    max_years: Years | None = None
    result_cap: int | None = Field(default=None, ge=1, le=10_000)
    interval_minutes: int | None = Field(default=None, ge=5, le=10_080)
    enabled: bool | None = None


class SourcingQueryOut(_Strict):
    id: UUID
    job_id: UUID
    provider: SourceProvider
    keywords: tuple[str, ...]
    locations: tuple[str, ...]
    min_years: Decimal | None
    max_years: Decimal | None
    result_cap: int
    interval_minutes: int
    enabled: bool
    next_run_at: datetime
    pending_trigger: str | None
    created_at: datetime
    updated_at: datetime


class SourcingQueryListOut(_Strict):
    items: tuple[SourcingQueryOut, ...]


class SourcingRunOut(_Strict):
    id: UUID
    trigger: str
    status: str
    pages: int
    received: int
    quarantined: int
    error_code: str | None
    started_at: datetime
    ended_at: datetime | None


class SourcingRunListOut(_Strict):
    items: tuple[SourcingRunOut, ...]


def _out(row: SourcingQuery) -> SourcingQueryOut:
    return SourcingQueryOut(
        id=row.id,
        job_id=row.job_id,
        provider=SourceProvider(row.provider),
        keywords=tuple(row.keywords),
        locations=tuple(row.locations),
        min_years=row.min_years,
        max_years=row.max_years,
        result_cap=row.result_cap,
        interval_minutes=row.interval_minutes,
        enabled=row.enabled,
        next_run_at=row.next_run_at,
        pending_trigger=row.pending_trigger,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


@dataclass
class SourcingQueryService:
    database: Database

    async def create(self, actor: Actor, job_id: UUID, body: SourcingQueryIn) -> SourcingQueryOut:
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            await self._job(session, job_id, allow_open_only=False)
            query_id = uuid4()
            await session.execute(
                insert(SourcingQuery).values(
                    id=query_id,
                    tenant_id=actor.tenant_id,
                    job_id=job_id,
                    provider=body.provider.value,
                    keywords=list(body.keywords),
                    locations=list(body.locations),
                    min_years=body.min_years,
                    max_years=body.max_years,
                    result_cap=body.result_cap,
                    interval_minutes=body.interval_minutes,
                    enabled=body.enabled,
                )
            )
            await self._audit(session, actor, query_id, "sourcing_query.created", {
                "provider": body.provider.value, "job_id": str(job_id)
            })  # fmt: skip
            return _out(await self._query(session, job_id, query_id))

    async def list(self, actor: Actor, job_id: UUID) -> SourcingQueryListOut:
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            await self._job(session, job_id, allow_open_only=False, allow_closed=True)
            rows = (
                await session.scalars(
                    select(SourcingQuery)
                    .where(SourcingQuery.job_id == job_id)
                    .order_by(SourcingQuery.created_at)
                )
            ).all()
        return SourcingQueryListOut(items=tuple(_out(row) for row in rows))

    async def update(
        self, actor: Actor, job_id: UUID, query_id: UUID, body: SourcingQueryUpdate
    ) -> SourcingQueryOut:
        changes = body.model_dump(exclude_unset=True)
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            await self._job(session, job_id, allow_open_only=False)
            current = await self._query(session, job_id, query_id, lock=True)
            low = changes.get("min_years", current.min_years)
            high = changes.get("max_years", current.max_years)
            if low is not None and high is not None and low > high:
                raise conflict("invalid_range", "min_years must not exceed max_years.")
            values: dict[str, Any] = {
                key: list(value) if key in {"keywords", "locations"} else value
                for key, value in changes.items()
            }
            await session.execute(
                update(SourcingQuery)
                .where(SourcingQuery.id == query_id)
                .values(**values, updated_at=datetime.now(UTC))
            )
            await self._audit(
                session, actor, query_id, "sourcing_query.updated", {"fields": sorted(changes)}
            )
            return _out(await self._query(session, job_id, query_id))

    async def request_run(self, actor: Actor, job_id: UUID, query_id: UUID) -> SourcingQueryOut:
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            await self._job(session, job_id, allow_open_only=True)
            query = await self._query(session, job_id, query_id, lock=True)
            if not query.enabled:
                raise conflict("query_disabled", "Enable the sourcing query before running it.")
            now = datetime.now(UTC)
            await session.execute(
                update(SourcingQuery)
                .where(SourcingQuery.id == query_id)
                .values(pending_trigger="manual", next_run_at=now, updated_at=now)
            )
            await self._audit(session, actor, query_id, "sourcing_query.run_requested", {})
            return _out(await self._query(session, job_id, query_id))

    async def runs(self, actor: Actor, job_id: UUID, query_id: UUID) -> SourcingRunListOut:
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            await self._query(session, job_id, query_id)
            rows = (
                await session.scalars(
                    select(SourcingRun)
                    .where(SourcingRun.query_id == query_id)
                    .order_by(SourcingRun.started_at.desc())
                    .limit(100)
                )
            ).all()
        return SourcingRunListOut(
            items=tuple(
                SourcingRunOut(
                    id=r.id,
                    trigger=r.trigger,
                    status=SourcingRunStatus(r.status).value,
                    pages=r.pages,
                    received=r.received,
                    quarantined=r.quarantined,
                    error_code=r.error_code,
                    started_at=r.started_at,
                    ended_at=r.ended_at,
                )
                for r in rows
            )
        )

    @staticmethod
    async def _job(
        session: AsyncSession, job_id: UUID, *, allow_open_only: bool, allow_closed: bool = False
    ) -> JobOpening:
        job = await session.scalar(select(JobOpening).where(JobOpening.id == job_id))
        if job is None:
            raise not_found("job opening")
        if job.status == JobStatus.CLOSED.value and not allow_closed:
            raise conflict("job_closed", "A closed job opening cannot be sourced.")
        if allow_open_only and job.status != JobStatus.OPEN.value:
            raise conflict("job_not_open", "Open the job opening before running a search.")
        return job

    @staticmethod
    async def _query(
        session: AsyncSession, job_id: UUID, query_id: UUID, *, lock: bool = False
    ) -> SourcingQuery:
        statement = select(SourcingQuery).where(
            SourcingQuery.id == query_id, SourcingQuery.job_id == job_id
        )
        if lock:
            statement = statement.with_for_update()
        query = await session.scalar(statement)
        if query is None:
            raise not_found("sourcing query")
        return query

    @staticmethod
    async def _audit(
        session: AsyncSession, actor: Actor, query_id: UUID, action: str, details: dict[str, Any]
    ) -> None:
        await AuditRecorder(session, actor.tenant_id).record(
            AuditEntry(
                actor=actor.label,
                action=action,
                subject_type="sourcing_query",
                subject_id=str(query_id),
                outcome=AuditOutcome.SUCCEEDED,
                correlation_id=actor.correlation_id,
                details=details,
            )
        )
