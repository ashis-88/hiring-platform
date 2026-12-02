"""The sourcing poller: runs due partner searches and stores what they find (Requirement 3).

Claiming and executing are separate. Claiming, in one short transaction per tenant, creates a
``running`` run for each due query (or adopts a run whose heartbeat went stale) and pushes the
query's next run time forward. Executing then pages through the partner's results with no
transaction open across network calls; after each page one transaction stores the profiles as
raw records (each with its ``process_raw_record`` command) and saves the cursor for the next page.
An interrupted run therefore resumes from the first page it had not stored.
"""

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import insert, select, text, update

from hiring_platform.connectors.scope import tenant_scope
from hiring_platform.domain.enums import (
    JobStatus,
    SourceProvider,
    SourcingRunStatus,
    SourcingRunTrigger,
)
from hiring_platform.ingestion.raw_store import store_pulled_profile
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import JobOpening, SourcingQuery, SourcingRun
from hiring_platform.sourcing.errors import (
    MappingError,
    ProviderAuthError,
    ProviderNotFoundError,
    ProviderRequestError,
    ProviderUnavailableError,
)
from hiring_platform.sourcing.ports import RawProfile, SourceProviderPort, SourcingQuerySpec
from hiring_platform.sourcing.providers_state import disable_provider, provider_enabled

logger = logging.getLogger("hiring_platform.poller")


@dataclass(frozen=True, slots=True)
class ClaimedRun:
    run_id: UUID
    tenant_id: UUID
    job_id: UUID
    provider: SourceProvider
    spec: SourcingQuerySpec
    cursor: str | None
    received: int
    result_cap: int
    correlation_id: UUID


@dataclass
class SourcingPoller:
    database: Database
    sources: dict[SourceProvider, SourceProviderPort]
    stale_after: timedelta = timedelta(minutes=10)
    batch_size: int = 10

    async def run_due(self, only_tenants: Iterable[UUID] | None = None) -> int:
        allowed = set(only_tenants) if only_tenants is not None else None
        executed = 0
        async with self.database.session() as session:
            tenants = list(
                (await session.scalars(text("SELECT id FROM tenants ORDER BY id"))).all()
            )
        for tenant_id in tenants:
            if allowed is not None and tenant_id not in allowed:
                continue
            for run in await self.claim(tenant_id):
                await self.execute(run)
                executed += 1
        return executed

    async def claim(self, tenant_id: UUID) -> list[ClaimedRun]:
        now = datetime.now(UTC)
        claimed: list[ClaimedRun] = []
        async with self.database.tenant_transaction(tenant_id) as session:
            stale = (
                await session.execute(
                    select(SourcingRun, SourcingQuery)
                    .join(SourcingQuery, SourcingQuery.id == SourcingRun.query_id)
                    .where(
                        SourcingRun.status == SourcingRunStatus.RUNNING.value,
                        SourcingRun.updated_at < now - self.stale_after,
                    )
                    .with_for_update(of=SourcingRun, skip_locked=True)
                    .limit(self.batch_size)
                )
            ).all()
            for run, query in stale:
                await session.execute(
                    update(SourcingRun).where(SourcingRun.id == run.id).values(updated_at=now)
                )
                claimed.append(self._claimed(tenant_id, run.id, query, run.cursor, run.received))

            due = (
                await session.scalars(
                    select(SourcingQuery)
                    .join(JobOpening, JobOpening.id == SourcingQuery.job_id)
                    .where(
                        SourcingQuery.enabled.is_(True),
                        SourcingQuery.next_run_at <= now,
                        JobOpening.status == JobStatus.OPEN.value,
                    )
                    .order_by(SourcingQuery.next_run_at)
                    .with_for_update(of=SourcingQuery, skip_locked=True)
                    .limit(self.batch_size)
                )
            ).all()
            for query in due:
                provider = SourceProvider(query.provider)
                if not await provider_enabled(session, provider):
                    continue
                running = await session.scalar(
                    select(SourcingRun.id).where(
                        SourcingRun.query_id == query.id,
                        SourcingRun.status == SourcingRunStatus.RUNNING.value,
                    )
                )
                if running is not None:
                    continue
                run_id = uuid4()
                await session.execute(
                    insert(SourcingRun).values(
                        id=run_id,
                        tenant_id=tenant_id,
                        query_id=query.id,
                        trigger=(
                            SourcingRunTrigger.MANUAL
                            if query.pending_trigger == "manual"
                            else SourcingRunTrigger.SCHEDULED
                        ).value,
                        status=SourcingRunStatus.RUNNING.value,
                    )
                )
                await session.execute(
                    update(SourcingQuery)
                    .where(SourcingQuery.id == query.id)
                    .values(
                        next_run_at=now + timedelta(minutes=query.interval_minutes),
                        pending_trigger=None,
                    )
                )
                claimed.append(self._claimed(tenant_id, run_id, query, None, 0))
        return claimed

    @staticmethod
    def _claimed(
        tenant_id: UUID, run_id: UUID, query: SourcingQuery, cursor: str | None, received: int
    ) -> ClaimedRun:
        return ClaimedRun(
            run_id=run_id,
            tenant_id=tenant_id,
            job_id=query.job_id,
            provider=SourceProvider(query.provider),
            spec=SourcingQuerySpec(
                keywords=tuple(query.keywords),
                locations=tuple(query.locations),
                min_years=query.min_years,
                max_years=query.max_years,
            ),
            cursor=cursor,
            received=received,
            result_cap=query.result_cap,
            correlation_id=run_id,
        )

    async def execute(self, run: ClaimedRun) -> SourcingRunStatus:
        # Partner connectors bill quota and resolve tenant-held credentials per tenant.
        with tenant_scope(run.tenant_id):
            return await self._execute(run)

    async def _execute(self, run: ClaimedRun) -> SourcingRunStatus:
        adapter = self.sources[run.provider]
        cursor, received = run.cursor, run.received
        try:
            while received < run.result_cap:
                page = await adapter.search(run.spec, cursor)
                wanted = page.profile_ids[: run.result_cap - received]
                profiles: list[tuple[str, RawProfile]] = []
                for profile_id in wanted:
                    try:
                        profiles.append((profile_id, await adapter.get_profile(profile_id)))
                    except ProviderNotFoundError:
                        continue
                still_open = await self._store_page(run, page.next_cursor, profiles)
                received += len(profiles)
                cursor = page.next_cursor
                if cursor is None or not still_open:
                    break
        except ProviderAuthError:
            await self._finish(run, SourcingRunStatus.PROVIDER_AUTH_FAILED, "provider_auth_failed")
            return SourcingRunStatus.PROVIDER_AUTH_FAILED
        except (ProviderUnavailableError, ProviderRequestError, MappingError) as exc:
            await self._finish(run, SourcingRunStatus.FAILED, type(exc).__name__)
            return SourcingRunStatus.FAILED
        await self._finish(run, SourcingRunStatus.COMPLETED, None)
        return SourcingRunStatus.COMPLETED

    async def _store_page(
        self, run: ClaimedRun, next_cursor: str | None, profiles: list[tuple[str, RawProfile]]
    ) -> bool:
        async with self.database.tenant_transaction(run.tenant_id) as session:
            for profile_id, payload in profiles:
                await store_pulled_profile(
                    session,
                    tenant_id=run.tenant_id,
                    provider=run.provider,
                    payload=payload,
                    source_profile_id=profile_id,
                    sourcing_run_id=run.run_id,
                    job_id=run.job_id,
                    correlation_id=run.correlation_id,
                )
            await session.execute(
                update(SourcingRun)
                .where(SourcingRun.id == run.run_id)
                .values(
                    cursor=next_cursor,
                    pages=SourcingRun.pages + 1,
                    received=SourcingRun.received + len(profiles),
                    updated_at=datetime.now(UTC),
                )
            )
            status = await session.scalar(
                select(JobOpening.status).where(JobOpening.id == run.job_id)
            )
        return status == JobStatus.OPEN.value

    async def _finish(
        self, run: ClaimedRun, status: SourcingRunStatus, error_code: str | None
    ) -> None:
        now = datetime.now(UTC)
        async with self.database.tenant_transaction(run.tenant_id) as session:
            await session.execute(
                update(SourcingRun)
                .where(SourcingRun.id == run.run_id)
                .values(status=status.value, error_code=error_code, ended_at=now, updated_at=now)
            )
            if status is SourcingRunStatus.PROVIDER_AUTH_FAILED:
                await disable_provider(
                    session,
                    tenant_id=run.tenant_id,
                    provider=run.provider,
                    reason="auth_failed",
                    correlation_id=run.correlation_id,
                )
        logger.info(
            "sourcing_run_finished",
            extra={
                "provider": run.provider.value,
                "status": status.value,
                "reason_code": error_code,
            },
        )
