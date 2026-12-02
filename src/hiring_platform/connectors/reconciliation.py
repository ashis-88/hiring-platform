"""Reconciliation: compare provider-side applicants and profiles with local records.

Every ``connector_reconciliation_interval_minutes`` the worker asks each partner connector whose
contract defines a listing for the records changed in the last
``connector_reconciliation_window_hours`` and compares them with what this service holds:

- ``missing_locally``: the provider has it and we never received it (not even quarantined);
- ``missing_at_provider`` (extra): we hold it, changed inside the window, and the provider's
  complete list for the window does not include it;
- ``changed`` (profiles): the provider's copy is newer than ours.

Findings go to ``connector_discrepancies`` for operators, one unresolved row per finding with an
occurrence count. Nothing is deleted, re-ingested or merged automatically: the application role
cannot even DELETE from that table (migration 0004). Records within
``connector_reconciliation_edge_minutes`` of the window edges are not reported as extra, because
clocks and delivery delays differ between the two sides.

Only identifiers and timestamps are compared and stored; no candidate data.
"""

import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import and_, func, insert, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from hiring_platform.connectors.ports import (
    DescribedConnector,
    ProviderRecordRef,
    ReconciliationListingPort,
    ReconciliationSubject,
)
from hiring_platform.connectors.scope import tenant_scope
from hiring_platform.domain.enums import SourceProvider
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import (
    CandidateSourceProfile,
    ConnectorDiscrepancy,
    ConnectorReconciliationRun,
    JobProviderRef,
    RawSourceRecord,
)
from hiring_platform.sourcing.errors import ProviderError
from hiring_platform.sourcing.ports import SourceProviderPort
from hiring_platform.sourcing.providers_state import provider_enabled
from hiring_platform.workers.notifier import queue_operator_notification

logger = logging.getLogger("hiring_platform.connectors.reconciliation")

_CHUNK = 1000


class DiscrepancyKind:
    MISSING_LOCALLY = "missing_locally"
    MISSING_AT_PROVIDER = "missing_at_provider"
    CHANGED = "changed"


@dataclass(frozen=True, slots=True)
class LocalRecord:
    source_profile_id: str
    provider_job_ref: str | None
    last_modified: datetime | None


@dataclass(frozen=True, slots=True)
class Discrepancy:
    kind: str
    subject: ReconciliationSubject
    source_profile_id: str
    provider_job_ref: str | None
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def subject_key(self) -> str:
        return f"{self.source_profile_id}|{self.provider_job_ref or ''}"


def _key(subject: ReconciliationSubject, profile_id: str, job_ref: str | None) -> tuple[str, str]:
    return (profile_id, (job_ref or "") if subject is ReconciliationSubject.APPLICANT else "")


def _iso(moment: datetime | None) -> str | None:
    return None if moment is None else moment.astimezone(UTC).isoformat()


def compare(
    subject: ReconciliationSubject,
    provider_items: Sequence[ProviderRecordRef],
    local_items: Sequence[LocalRecord],
    *,
    known_keys: set[tuple[str, str]],
    window_start: datetime,
    window_end: datetime,
    edge: timedelta,
    provider_list_complete: bool,
) -> list[Discrepancy]:
    """Pure comparison. ``known_keys`` are provider keys we hold at any time (not just in the
    window); ``local_items`` are what we hold that changed in the window."""

    provider_map = {
        _key(subject, item.source_profile_id, item.provider_job_ref): item
        for item in provider_items
    }
    local_map = {
        _key(subject, item.source_profile_id, item.provider_job_ref): item for item in local_items
    }
    found: list[Discrepancy] = []
    for key, item in provider_map.items():
        local = local_map.get(key)
        if local is None and key not in known_keys:
            found.append(
                Discrepancy(
                    kind=DiscrepancyKind.MISSING_LOCALLY,
                    subject=subject,
                    source_profile_id=item.source_profile_id,
                    provider_job_ref=item.provider_job_ref,
                    details={"provider_last_modified": _iso(item.last_modified)},
                )
            )
            continue
        if (
            subject is ReconciliationSubject.PROFILE
            and local is not None
            and item.last_modified is not None
            and local.last_modified is not None
            and item.last_modified - local.last_modified > timedelta(seconds=1)
        ):
            found.append(
                Discrepancy(
                    kind=DiscrepancyKind.CHANGED,
                    subject=subject,
                    source_profile_id=item.source_profile_id,
                    provider_job_ref=None,
                    details={
                        "provider_last_modified": _iso(item.last_modified),
                        "local_last_modified": _iso(local.last_modified),
                    },
                )
            )
    if provider_list_complete:
        inner_start, inner_end = window_start + edge, window_end - edge
        for key, local in local_map.items():
            if key in provider_map or local.last_modified is None:
                continue
            if inner_start <= local.last_modified <= inner_end:
                found.append(
                    Discrepancy(
                        kind=DiscrepancyKind.MISSING_AT_PROVIDER,
                        subject=subject,
                        source_profile_id=local.source_profile_id,
                        provider_job_ref=local.provider_job_ref,
                        details={"local_last_modified": _iso(local.last_modified)},
                    )
                )
    return found


@dataclass(frozen=True, slots=True)
class ReconciliationResult:
    run_id: UUID
    status: str
    discrepancies: int


def _chunks(values: Iterable[str]) -> Iterable[list[str]]:
    batch: list[str] = []
    for value in values:
        batch.append(value)
        if len(batch) == _CHUNK:
            yield batch
            batch = []
    if batch:
        yield batch


@dataclass
class Reconciler:
    database: Database
    sources: dict[SourceProvider, SourceProviderPort]
    interval: timedelta
    window: timedelta
    edge: timedelta
    max_pages: int

    def listable(self) -> list[tuple[SourceProvider, ReconciliationListingPort]]:
        found: list[tuple[SourceProvider, ReconciliationListingPort]] = []
        for provider, adapter in self.sources.items():
            if not isinstance(adapter, ReconciliationListingPort):
                continue
            if isinstance(adapter, DescribedConnector) and adapter.descriptor.kind != "partner":
                continue
            found.append((provider, adapter))
        return found

    async def run_due(self, only_tenants: Iterable[UUID] | None = None) -> int:
        listable = self.listable()
        if not listable:
            return 0
        allowed = set(only_tenants) if only_tenants is not None else None
        async with self.database.session() as session:
            tenants = list(
                (await session.scalars(text("SELECT id FROM tenants ORDER BY id"))).all()
            )
        executed = 0
        now = datetime.now(UTC)
        for tenant_id in tenants:
            if allowed is not None and tenant_id not in allowed:
                continue
            for provider, adapter in listable:
                for subject in ReconciliationSubject:
                    if not adapter.supports_listing(subject):
                        continue
                    if not await self._due(tenant_id, provider, subject, now):
                        continue
                    await self.run(tenant_id, provider, subject, now - self.window, now)
                    executed += 1
        return executed

    async def _due(
        self,
        tenant_id: UUID,
        provider: SourceProvider,
        subject: ReconciliationSubject,
        now: datetime,
    ) -> bool:
        async with self.database.tenant_transaction(tenant_id) as session:
            if not await provider_enabled(session, provider):
                return False
            last = await session.scalar(
                select(func.max(ConnectorReconciliationRun.started_at)).where(
                    ConnectorReconciliationRun.provider == provider.value,
                    ConnectorReconciliationRun.subject == subject.value,
                )
            )
        return last is None or now - last >= self.interval

    async def run(
        self,
        tenant_id: UUID,
        provider: SourceProvider,
        subject: ReconciliationSubject,
        window_start: datetime,
        window_end: datetime,
    ) -> ReconciliationResult:
        adapter = self.sources[provider]
        assert isinstance(adapter, ReconciliationListingPort)
        run_id = uuid4()
        async with self.database.tenant_transaction(tenant_id) as session:
            await session.execute(
                insert(ConnectorReconciliationRun).values(
                    id=run_id,
                    tenant_id=tenant_id,
                    provider=provider.value,
                    subject=subject.value,
                    window_start=window_start,
                    window_end=window_end,
                    status="running",
                    correlation_id=run_id,
                )
            )

        items: list[ProviderRecordRef] = []
        pages = 0
        cursor: str | None = None
        complete = False
        try:
            with tenant_scope(tenant_id):
                while pages < self.max_pages:
                    page = await adapter.list_records(subject, window_start, window_end, cursor)
                    pages += 1
                    items.extend(page.items)
                    cursor = page.next_cursor
                    if cursor is None:
                        complete = True
                        break
        except ProviderError as exc:
            await self._fail(tenant_id, run_id, pages, exc)
            return ReconciliationResult(run_id, "failed", 0)
        if not complete:
            logger.warning(
                "reconciliation_listing_truncated",
                extra={"provider": provider.value, "subject": subject.value, "pages": pages},
            )

        async with self.database.tenant_transaction(tenant_id) as session:
            local, known = await self._local(
                session, provider, subject, items, window_start, window_end
            )
            found = compare(
                subject,
                items,
                local,
                known_keys=known,
                window_start=window_start,
                window_end=window_end,
                edge=self.edge,
                provider_list_complete=complete,
            )
            now = datetime.now(UTC)
            for discrepancy in found:
                await session.execute(
                    pg_insert(ConnectorDiscrepancy)
                    .values(
                        id=uuid4(),
                        tenant_id=tenant_id,
                        provider=provider.value,
                        subject=subject.value,
                        kind=discrepancy.kind,
                        subject_key=discrepancy.subject_key[:600],
                        source_profile_id=discrepancy.source_profile_id[:255],
                        provider_job_ref=(
                            discrepancy.provider_job_ref[:255]
                            if discrepancy.provider_job_ref
                            else None
                        ),
                        details=discrepancy.details,
                        status="open",
                        occurrences=1,
                        first_run_id=run_id,
                        last_run_id=run_id,
                        first_seen_at=now,
                        last_seen_at=now,
                    )
                    .on_conflict_do_update(
                        index_elements=["tenant_id", "provider", "subject", "kind", "subject_key"],
                        index_where=ConnectorDiscrepancy.status != "resolved",
                        set_={
                            "occurrences": ConnectorDiscrepancy.occurrences + 1,
                            "last_run_id": run_id,
                            "last_seen_at": now,
                            "details": discrepancy.details,
                        },
                    )
                )
            by_kind = {
                DiscrepancyKind.MISSING_LOCALLY: 0,
                DiscrepancyKind.MISSING_AT_PROVIDER: 0,
                DiscrepancyKind.CHANGED: 0,
            }
            for discrepancy in found:
                by_kind[discrepancy.kind] += 1
            await session.execute(
                update(ConnectorReconciliationRun)
                .where(ConnectorReconciliationRun.id == run_id)
                .values(
                    status="completed",
                    pages=pages,
                    provider_count=len(items),
                    local_count=len(local),
                    missing_locally=by_kind[DiscrepancyKind.MISSING_LOCALLY],
                    missing_at_provider=by_kind[DiscrepancyKind.MISSING_AT_PROVIDER],
                    changed=by_kind[DiscrepancyKind.CHANGED],
                    ended_at=now,
                )
            )
            if found:
                await queue_operator_notification(
                    session,
                    tenant_id=tenant_id,
                    category="connector_discrepancies",
                    subject=f"{provider.value}:{subject.value}:{run_id}",
                    details={
                        "provider": provider.value,
                        "subject": subject.value,
                        "run_id": str(run_id),
                        **by_kind,
                    },
                    correlation_id=run_id,
                )
        return ReconciliationResult(run_id, "completed", len(found))

    async def _fail(self, tenant_id: UUID, run_id: UUID, pages: int, exc: ProviderError) -> None:
        async with self.database.tenant_transaction(tenant_id) as session:
            await session.execute(
                update(ConnectorReconciliationRun)
                .where(ConnectorReconciliationRun.id == run_id)
                .values(
                    status="failed",
                    pages=pages,
                    error_class=exc.error_class.value,
                    error_code=exc.code[:64],
                    ended_at=datetime.now(UTC),
                )
            )

    async def _local(
        self,
        session: AsyncSession,
        provider: SourceProvider,
        subject: ReconciliationSubject,
        items: Sequence[ProviderRecordRef],
        window_start: datetime,
        window_end: datetime,
    ) -> tuple[list[LocalRecord], set[tuple[str, str]]]:
        ids = sorted({item.source_profile_id for item in items})
        known: set[tuple[str, str]] = set()
        local: list[LocalRecord] = []
        if subject is ReconciliationSubject.PROFILE:
            rows = await session.execute(
                select(
                    CandidateSourceProfile.source_profile_id,
                    CandidateSourceProfile.last_modified,
                )
                .where(
                    CandidateSourceProfile.provider == provider.value,
                    CandidateSourceProfile.last_modified.between(window_start, window_end),
                )
            )
            local = [LocalRecord(pid, None, modified) for pid, modified in rows.all()]
            local_ids = {record.source_profile_id for record in local}
            for chunk in _chunks(ids):
                profiles = await session.execute(
                    select(
                        CandidateSourceProfile.source_profile_id,
                        CandidateSourceProfile.last_modified,
                    ).where(
                        CandidateSourceProfile.provider == provider.value,
                        CandidateSourceProfile.source_profile_id.in_(chunk),
                    )
                )
                for pid, modified in profiles.all():
                    known.add((pid, ""))
                    if pid not in local_ids:
                        local.append(LocalRecord(pid, None, modified))
                        local_ids.add(pid)
                raw = await session.scalars(
                    select(RawSourceRecord.source_profile_id)
                    .where(
                        RawSourceRecord.provider == provider.value,
                        RawSourceRecord.source_profile_id.in_(chunk),
                    )
                    .distinct()
                )
                known.update((pid, "") for pid in raw.all() if pid)
            return local, known

        joined = (
            select(
                RawSourceRecord.source_profile_id,
                JobProviderRef.external_job_ref,
                func.max(RawSourceRecord.received_at),
            )
            .join(
                JobProviderRef,
                and_(
                    JobProviderRef.job_id == RawSourceRecord.job_id,
                    JobProviderRef.provider == RawSourceRecord.provider,
                ),
            )
            .where(RawSourceRecord.provider == provider.value)
            .group_by(RawSourceRecord.source_profile_id, JobProviderRef.external_job_ref)
        )
        applicant_rows = await session.execute(
            joined.where(RawSourceRecord.received_at.between(window_start, window_end))
        )
        local = [
            LocalRecord(pid, ref, received)
            for pid, ref, received in applicant_rows.all()
            if pid is not None
        ]
        known.update((record.source_profile_id, record.provider_job_ref or "") for record in local)
        for chunk in _chunks(ids):
            everything = await session.execute(
                joined.where(RawSourceRecord.source_profile_id.in_(chunk))
            )
            known.update((pid, ref or "") for pid, ref, _ in everything.all() if pid)
        return local, known
