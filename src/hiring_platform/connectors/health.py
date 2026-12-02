"""Operator view of the connectors: health, quota, discrepancies (P5-REQ-009 criterion 6,
P5-REQ-016 criterion 5).

Status per connector and tenant:

- ``disabled``: the provider is disabled for the tenant (an auth failure, until re-enabled);
- ``failing``: 5 or more consecutive failures, or at least half of 10+ calls in the window failed;
- ``degraded``: error rate of 10 % or more, the quota bucket nearly empty or blocked, a credential
  expiring soon, a credential rotation awaiting promotion, slow webhooks, or open discrepancies;
- ``unknown``: no call recorded yet;
- ``healthy``: otherwise.

The reasons are listed so an operator sees why. Nothing here contains candidate data.
"""

from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from hiring_platform.audit.audit import AuditEntry, AuditOutcome, AuditRecorder
from hiring_platform.config import Settings
from hiring_platform.connectors.contract import QuotaSpec
from hiring_platform.connectors.ports import ConnectorDescriptor
from hiring_platform.domain.actor import Actor
from hiring_platform.domain.enums import SourceProvider
from hiring_platform.errors import DomainError, not_found
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import (
    ConnectorDiscrepancy,
    ConnectorHealth,
    ConnectorQuotaBucket,
    ConnectorReconciliationRun,
    SourceProviderSetting,
)

type ConnectorStatus = Literal["healthy", "degraded", "failing", "disabled", "unknown"]


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class QuotaOut(_Out):
    capacity: int
    refill_per_minute: float
    remaining: float
    blocked_until: datetime | None
    requests_total: int
    rejected_total: int
    throttled_total: int
    last_retry_after_seconds: float | None
    overridden_by: str | None
    source: Literal["tenant", "contract_default"]


class CredentialOut(_Out):
    version: int | None
    expires_at: datetime | None
    token_expires_at: datetime | None
    rotation_pending: bool


class WebhookHealthOut(_Out):
    last_received_at: datetime | None
    last_lag_seconds: float | None
    seconds_since_last: float | None


class ReconciliationHealthOut(_Out):
    last_run_status: str | None
    last_run_ended_at: datetime | None
    open_discrepancies: int


class ConnectorHealthOut(_Out):
    provider: SourceProvider
    connector: str
    kind: str
    contract_id: str
    contract_version: str
    certification: str
    enabled: bool
    status: ConnectorStatus
    reasons: tuple[str, ...]
    last_success_at: datetime | None
    last_failure_at: datetime | None
    last_error_class: str | None
    last_error_code: str | None
    window_minutes: int
    window_requests: int
    window_errors: int
    error_rate: float | None
    consecutive_failures: int
    quota: QuotaOut
    credential: CredentialOut
    webhook: WebhookHealthOut
    reconciliation: ReconciliationHealthOut


class ConnectorHealthListOut(_Out):
    generated_at: datetime
    items: tuple[ConnectorHealthOut, ...]


class QuotaOverrideIn(_Out):
    capacity: int = Field(ge=1, le=1_000_000)
    refill_per_minute: float = Field(gt=0, le=1_000_000)


class DiscrepancyOut(_Out):
    id: UUID
    provider: str
    subject: str
    kind: str
    source_profile_id: str
    provider_job_ref: str | None
    details: dict[str, object]
    status: str
    occurrences: int
    first_seen_at: datetime
    last_seen_at: datetime
    resolved_by: str | None
    resolved_at: datetime | None
    resolution_note: str | None


class DiscrepancyListOut(_Out):
    items: tuple[DiscrepancyOut, ...]


class DiscrepancyResolveIn(_Out):
    status: Literal["acknowledged", "resolved"]
    note: str | None = Field(default=None, max_length=1000)


def _remaining(bucket: ConnectorQuotaBucket, now: datetime) -> float:
    elapsed = max((now - bucket.updated_at).total_seconds(), 0.0)
    return min(float(bucket.capacity), bucket.tokens + elapsed * bucket.refill_per_minute / 60.0)


class ConnectorOperations:
    def __init__(
        self,
        database: Database,
        settings: Settings,
        descriptors: dict[SourceProvider, ConnectorDescriptor],
        quota_defaults: dict[SourceProvider, QuotaSpec],
    ) -> None:
        self._db = database
        self._settings = settings
        self._descriptors = descriptors
        self._quota_defaults = quota_defaults

    async def health(self, actor: Actor) -> ConnectorHealthListOut:
        now = datetime.now(UTC)
        window = timedelta(minutes=self._settings.connector_health_window_minutes)
        async with self._db.tenant_transaction(actor.tenant_id) as session:
            health = {row.provider: row for row in (await session.scalars(select(ConnectorHealth)))}
            quota = {
                row.provider: row for row in (await session.scalars(select(ConnectorQuotaBucket)))
            }
            disabled = {
                row.provider: row
                for row in (await session.scalars(select(SourceProviderSetting)))
                if not row.enabled
            }
            open_counts = dict(
                (
                    await session.execute(
                        select(ConnectorDiscrepancy.provider, func.count())
                        .where(ConnectorDiscrepancy.status == "open")
                        .group_by(ConnectorDiscrepancy.provider)
                    )
                )
                .tuples()
                .all()
            )
            latest_runs: dict[str, ConnectorReconciliationRun] = {}
            for run in await session.scalars(
                select(ConnectorReconciliationRun)
                .order_by(ConnectorReconciliationRun.started_at.desc())
                .limit(50)
            ):
                latest_runs.setdefault(run.provider, run)

        items: list[ConnectorHealthOut] = []
        for provider, descriptor in self._descriptors.items():
            items.append(
                self._one(
                    provider,
                    descriptor,
                    health.get(provider.value),
                    quota.get(provider.value),
                    provider.value in disabled,
                    int(open_counts.get(provider.value, 0)),
                    latest_runs.get(provider.value),
                    now,
                    window,
                )
            )
        return ConnectorHealthListOut(generated_at=now, items=tuple(items))

    def _one(
        self,
        provider: SourceProvider,
        descriptor: ConnectorDescriptor,
        health: ConnectorHealth | None,
        bucket: ConnectorQuotaBucket | None,
        disabled: bool,
        open_discrepancies: int,
        last_run: ConnectorReconciliationRun | None,
        now: datetime,
        window: timedelta,
    ) -> ConnectorHealthOut:
        defaults = self._quota_defaults.get(provider, QuotaSpec())
        if bucket is not None:
            quota = QuotaOut(
                capacity=bucket.capacity,
                refill_per_minute=bucket.refill_per_minute,
                remaining=round(_remaining(bucket, now), 2),
                blocked_until=bucket.blocked_until
                if bucket.blocked_until and bucket.blocked_until > now
                else None,
                requests_total=bucket.requests_total,
                rejected_total=bucket.rejected_total,
                throttled_total=bucket.throttled_total,
                last_retry_after_seconds=bucket.last_retry_after_seconds,
                overridden_by=bucket.overridden_by,
                source="tenant",
            )
        else:
            quota = QuotaOut(
                capacity=defaults.capacity,
                refill_per_minute=defaults.refill_per_minute,
                remaining=float(defaults.capacity),
                blocked_until=None,
                requests_total=0,
                rejected_total=0,
                throttled_total=0,
                last_retry_after_seconds=None,
                overridden_by=None,
                source="contract_default",
            )

        in_window = health is not None and health.window_started_at >= now - window
        requests = health.window_requests if health is not None and in_window else 0
        errors = health.window_errors if health is not None and in_window else 0
        error_rate = round(errors / requests, 4) if requests else None
        consecutive = health.consecutive_failures if health is not None else 0

        reasons: list[str] = []
        status: ConnectorStatus
        if disabled:
            status = "disabled"
            reasons.append("provider disabled for this tenant")
        elif health is None or (health.last_success_at is None and health.last_failure_at is None):
            status = "unknown"
            reasons.append("no partner call recorded yet")
        elif consecutive >= 5 or (requests >= 10 and errors * 2 >= requests):
            status = "failing"
            reasons.append(f"{consecutive} consecutive failures, {errors}/{requests} in window")
        else:
            status = "healthy"
        if error_rate is not None and error_rate >= 0.1 and status == "healthy":
            reasons.append(f"error rate {error_rate:.0%} in the last {window}")
        if quota.blocked_until is not None:
            reasons.append("partner throttled this tenant (429)")
        elif quota.remaining < max(1.0, quota.capacity * 0.1):
            reasons.append("quota nearly exhausted")
        warn = timedelta(days=self._settings.connector_credential_expiry_warning_days)
        credential = CredentialOut(
            version=health.credential_version if health else None,
            expires_at=health.credential_expires_at if health else None,
            token_expires_at=health.token_expires_at if health else None,
            rotation_pending=bool(health and health.rotation_pending),
        )
        if credential.expires_at is not None and credential.expires_at - now < warn:
            reasons.append(
                "credential expires soon" if credential.expires_at > now else "credential expired"
            )
        if credential.rotation_pending:
            reasons.append("running on the next credential version; promote it in configuration")
        last_webhook = health.last_webhook_received_at if health else None
        lag = health.last_webhook_lag_seconds if health else None
        webhook = WebhookHealthOut(
            last_received_at=last_webhook,
            last_lag_seconds=lag,
            seconds_since_last=round((now - last_webhook).total_seconds(), 1)
            if last_webhook
            else None,
        )
        if lag is not None and lag > self._settings.connector_webhook_lag_warning_seconds:
            reasons.append(f"webhook lag {lag:.0f}s")
        if open_discrepancies:
            reasons.append(f"{open_discrepancies} open reconciliation discrepancies")
        if descriptor.certification != "certified":
            reasons.append(f"contract {descriptor.contract_version} is {descriptor.certification}")
        if status == "healthy" and reasons:
            status = "degraded"

        return ConnectorHealthOut(
            provider=provider,
            connector=descriptor.name,
            kind=descriptor.kind,
            contract_id=descriptor.contract_id,
            contract_version=descriptor.contract_version,
            certification=descriptor.certification,
            enabled=not disabled,
            status=status,
            reasons=tuple(reasons),
            last_success_at=health.last_success_at if health else None,
            last_failure_at=health.last_failure_at if health else None,
            last_error_class=health.last_error_class if health else None,
            last_error_code=health.last_error_code if health else None,
            window_minutes=int(window.total_seconds() // 60),
            window_requests=requests,
            window_errors=errors,
            error_rate=error_rate,
            consecutive_failures=consecutive,
            quota=quota,
            credential=credential,
            webhook=webhook,
            reconciliation=ReconciliationHealthOut(
                last_run_status=last_run.status if last_run else None,
                last_run_ended_at=last_run.ended_at if last_run else None,
                open_discrepancies=open_discrepancies,
            ),
        )

    async def set_quota(
        self, actor: Actor, provider: SourceProvider, change: QuotaOverrideIn
    ) -> ConnectorHealthListOut:
        now = datetime.now(UTC)
        async with self._db.tenant_transaction(actor.tenant_id) as session:
            await session.execute(
                pg_insert(ConnectorQuotaBucket)
                .values(
                    tenant_id=actor.tenant_id,
                    provider=provider.value,
                    capacity=change.capacity,
                    refill_per_minute=change.refill_per_minute,
                    tokens=float(change.capacity),
                    updated_at=now,
                    overridden_by=actor.label,
                    overridden_at=now,
                )
                .on_conflict_do_update(
                    index_elements=["tenant_id", "provider"],
                    set_={
                        "capacity": change.capacity,
                        "refill_per_minute": change.refill_per_minute,
                        # Keep the tokens already spent; never grant more than the new capacity.
                        "tokens": func.least(ConnectorQuotaBucket.tokens, float(change.capacity)),
                        "overridden_by": actor.label,
                        "overridden_at": now,
                    },
                )
            )
            await AuditRecorder(session, actor.tenant_id).record(
                AuditEntry(
                    actor=actor.label,
                    action="connector.quota_changed",
                    subject_type="source_provider",
                    subject_id=provider.value,
                    outcome=AuditOutcome.SUCCEEDED,
                    correlation_id=actor.correlation_id,
                    details={
                        "capacity": change.capacity,
                        "refill_per_minute": change.refill_per_minute,
                    },
                )
            )
        return await self.health(actor)

    async def discrepancies(
        self,
        actor: Actor,
        *,
        status: str | None,
        provider: SourceProvider | None,
        limit: int,
    ) -> DiscrepancyListOut:
        query = select(ConnectorDiscrepancy).order_by(ConnectorDiscrepancy.last_seen_at.desc())
        if status is not None:
            query = query.where(ConnectorDiscrepancy.status == status)
        if provider is not None:
            query = query.where(ConnectorDiscrepancy.provider == provider.value)
        async with self._db.tenant_transaction(actor.tenant_id) as session:
            rows = (await session.scalars(query.limit(limit))).all()
        return DiscrepancyListOut(items=tuple(_discrepancy(row) for row in rows))

    async def resolve_discrepancy(
        self, actor: Actor, discrepancy_id: UUID, change: DiscrepancyResolveIn
    ) -> DiscrepancyOut:
        now = datetime.now(UTC)
        async with self._db.tenant_transaction(actor.tenant_id) as session:
            row = await session.scalar(
                select(ConnectorDiscrepancy)
                .where(ConnectorDiscrepancy.id == discrepancy_id)
                .with_for_update()
            )
            if row is None:
                raise not_found("discrepancy")
            if row.status == "resolved":
                raise DomainError(
                    code="discrepancy_resolved",
                    message="The discrepancy is already resolved.",
                    status_code=409,
                )
            values: dict[str, object] = {"status": change.status, "resolution_note": change.note}
            if change.status == "resolved":
                values.update(resolved_by=actor.label, resolved_at=now)
            await session.execute(
                update(ConnectorDiscrepancy)
                .where(ConnectorDiscrepancy.id == discrepancy_id)
                .values(**values)
            )
            await AuditRecorder(session, actor.tenant_id).record(
                AuditEntry(
                    actor=actor.label,
                    action=f"connector.discrepancy_{change.status}",
                    subject_type="connector_discrepancy",
                    subject_id=str(discrepancy_id),
                    outcome=AuditOutcome.SUCCEEDED,
                    correlation_id=actor.correlation_id,
                    details={"provider": row.provider, "kind": row.kind},
                )
            )
            await session.refresh(row)
        return _discrepancy(row)


def _discrepancy(row: ConnectorDiscrepancy) -> DiscrepancyOut:
    return DiscrepancyOut(
        id=row.id,
        provider=row.provider,
        subject=row.subject,
        kind=row.kind,
        source_profile_id=row.source_profile_id,
        provider_job_ref=row.provider_job_ref,
        details=dict(row.details),
        status=row.status,
        occurrences=row.occurrences,
        first_seen_at=row.first_seen_at,
        last_seen_at=row.last_seen_at,
        resolved_by=row.resolved_by,
        resolved_at=row.resolved_at,
        resolution_note=row.resolution_note,
    )
