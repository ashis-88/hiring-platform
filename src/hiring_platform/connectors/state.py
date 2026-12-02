"""Connector state: per-tenant quota budgets and health counters.

The production adapter, :class:`DatabaseConnectorState`, keeps both in PostgreSQL
(``connector_quota_buckets`` and ``connector_health``, migration 0004) so every API and worker
process shares one budget per tenant and provider and operators can read it.
:class:`LocalConnectorState` keeps them in memory, for local runs, tests and the certification
harness only.

Quota is a token bucket: ``capacity`` tokens, refilled continuously at ``refill_per_minute``. Each
partner request takes one token. A partner 429 empties the bucket and blocks it until the
``Retry-After`` instant, so no process calls the partner again before the partner allows it.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Protocol, runtime_checkable
from uuid import UUID

from sqlalchemy import case, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from hiring_platform.connectors.contract import QuotaSpec
from hiring_platform.domain.enums import PRODUCTION_LIKE_ENVIRONMENTS, Environment
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import ConnectorHealth, ConnectorQuotaBucket
from hiring_platform.sourcing.errors import ErrorClass, ProviderQuotaError


class ConnectorStateConfigurationError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class QuotaGrant:
    remaining: float
    capacity: int


@dataclass(frozen=True, slots=True)
class CallOutcome:
    """One finished connector operation (after the transport's own retries)."""

    operation: str
    succeeded: bool
    error_class: ErrorClass | None = None
    error_code: str | None = None
    credential_version: int | None = None
    credential_expires_at: datetime | None = None
    token_expires_at: datetime | None = None
    rotation_pending: bool = False
    at: datetime = field(default_factory=lambda: datetime.now(UTC))


@runtime_checkable
class ConnectorStatePort(Protocol):
    async def acquire(self, tenant_id: UUID, provider: str, defaults: QuotaSpec) -> QuotaGrant: ...

    async def throttled(
        self, tenant_id: UUID, provider: str, retry_after_seconds: float, defaults: QuotaSpec
    ) -> None: ...

    async def record_outcome(
        self, tenant_id: UUID, provider: str, outcome: CallOutcome
    ) -> None: ...

    async def record_webhook(
        self, tenant_id: UUID, provider: str, received_at: datetime, signed_at: datetime | None
    ) -> None: ...


def _refill(tokens: float, capacity: int, per_minute: float, elapsed_seconds: float) -> float:
    return min(float(capacity), tokens + max(elapsed_seconds, 0.0) * per_minute / 60.0)


@dataclass(frozen=True, slots=True)
class _Decision:
    granted: bool
    remaining: float
    capacity: int
    retry_after: float | None


def _decide(
    *,
    tokens: float,
    capacity: int,
    per_minute: float,
    updated_at: datetime,
    blocked_until: datetime | None,
    now: datetime,
) -> _Decision:
    current = _refill(tokens, capacity, per_minute, (now - updated_at).total_seconds())
    if blocked_until is not None and blocked_until > now:
        return _Decision(False, current, capacity, (blocked_until - now).total_seconds())
    if current < 1.0:
        return _Decision(False, current, capacity, (1.0 - current) * 60.0 / per_minute)
    return _Decision(True, current - 1.0, capacity, None)


def _quota_error(provider: str, retry_after: float | None) -> ProviderQuotaError:
    return ProviderQuotaError(
        f"{provider} request budget exhausted for this tenant",
        retry_after_seconds=retry_after,
        code="quota_budget_exhausted",
    )


class DatabaseConnectorState:
    def __init__(self, database: Database, *, health_window: timedelta) -> None:
        self._db = database
        self._window = health_window

    async def acquire(self, tenant_id: UUID, provider: str, defaults: QuotaSpec) -> QuotaGrant:
        now = datetime.now(UTC)
        async with self._db.tenant_transaction(tenant_id) as session:
            await session.execute(
                pg_insert(ConnectorQuotaBucket)
                .values(
                    tenant_id=tenant_id,
                    provider=provider,
                    capacity=defaults.capacity,
                    refill_per_minute=defaults.refill_per_minute,
                    tokens=float(defaults.capacity),
                    updated_at=now,
                )
                .on_conflict_do_nothing(index_elements=["tenant_id", "provider"])
            )
            bucket = await session.scalar(
                select(ConnectorQuotaBucket)
                .where(ConnectorQuotaBucket.provider == provider)
                .with_for_update()
            )
            assert bucket is not None  # inserted above under the same tenant
            decision = _decide(
                tokens=bucket.tokens,
                capacity=bucket.capacity,
                per_minute=bucket.refill_per_minute,
                updated_at=bucket.updated_at,
                blocked_until=bucket.blocked_until,
                now=now,
            )
            await session.execute(
                update(ConnectorQuotaBucket)
                .where(ConnectorQuotaBucket.provider == provider)
                .values(
                    tokens=decision.remaining,
                    updated_at=now,
                    requests_total=ConnectorQuotaBucket.requests_total
                    + (1 if decision.granted else 0),
                    rejected_total=ConnectorQuotaBucket.rejected_total
                    + (0 if decision.granted else 1),
                )
            )
        # Raised after commit so the rejection counter is kept.
        if not decision.granted:
            raise _quota_error(provider, decision.retry_after)
        return QuotaGrant(remaining=decision.remaining, capacity=decision.capacity)

    async def throttled(
        self, tenant_id: UUID, provider: str, retry_after_seconds: float, defaults: QuotaSpec
    ) -> None:
        now = datetime.now(UTC)
        until = now + timedelta(seconds=retry_after_seconds)
        async with self._db.tenant_transaction(tenant_id) as session:
            await session.execute(
                pg_insert(ConnectorQuotaBucket)
                .values(
                    tenant_id=tenant_id,
                    provider=provider,
                    capacity=defaults.capacity,
                    refill_per_minute=defaults.refill_per_minute,
                    tokens=0.0,
                    updated_at=now,
                    blocked_until=until,
                    throttled_total=1,
                    last_retry_after_seconds=retry_after_seconds,
                )
                .on_conflict_do_update(
                    index_elements=["tenant_id", "provider"],
                    set_={
                        "tokens": 0.0,
                        "updated_at": now,
                        "blocked_until": until,
                        "throttled_total": ConnectorQuotaBucket.throttled_total + 1,
                        "last_retry_after_seconds": retry_after_seconds,
                    },
                )
            )

    async def record_outcome(self, tenant_id: UUID, provider: str, outcome: CallOutcome) -> None:
        now = outcome.at
        failed = 0 if outcome.succeeded else 1
        stale = ConnectorHealth.window_started_at < now - self._window
        statement = pg_insert(ConnectorHealth).values(
            tenant_id=tenant_id,
            provider=provider,
            window_started_at=now,
            window_requests=1,
            window_errors=failed,
            consecutive_failures=failed,
            last_success_at=now if outcome.succeeded else None,
            last_failure_at=None if outcome.succeeded else now,
            last_error_class=None if outcome.error_class is None else outcome.error_class.value,
            last_error_code=outcome.error_code,
            last_operation=outcome.operation,
            credential_version=outcome.credential_version,
            credential_expires_at=outcome.credential_expires_at,
            token_expires_at=outcome.token_expires_at,
            rotation_pending=outcome.rotation_pending,
            updated_at=now,
        )
        set_: dict[str, object] = {
            "window_started_at": case((stale, now), else_=ConnectorHealth.window_started_at),
            "window_requests": case((stale, 1), else_=ConnectorHealth.window_requests + 1),
            "window_errors": case((stale, failed), else_=ConnectorHealth.window_errors + failed),
            "consecutive_failures": (
                0 if outcome.succeeded else ConnectorHealth.consecutive_failures + 1
            ),
            "last_operation": outcome.operation,
            "updated_at": now,
        }
        if outcome.succeeded:
            set_["last_success_at"] = now
        else:
            set_["last_failure_at"] = now
            set_["last_error_class"] = (
                None if outcome.error_class is None else outcome.error_class.value
            )
            set_["last_error_code"] = outcome.error_code
        if outcome.credential_version is not None:
            set_["credential_version"] = outcome.credential_version
            set_["credential_expires_at"] = outcome.credential_expires_at
            set_["token_expires_at"] = outcome.token_expires_at
            set_["rotation_pending"] = outcome.rotation_pending
        async with self._db.tenant_transaction(tenant_id) as session:
            await session.execute(
                statement.on_conflict_do_update(
                    index_elements=["tenant_id", "provider"], set_=set_
                )
            )

    async def record_webhook(
        self, tenant_id: UUID, provider: str, received_at: datetime, signed_at: datetime | None
    ) -> None:
        lag = None if signed_at is None else max((received_at - signed_at).total_seconds(), 0.0)
        async with self._db.tenant_transaction(tenant_id) as session:
            await session.execute(
                pg_insert(ConnectorHealth)
                .values(
                    tenant_id=tenant_id,
                    provider=provider,
                    window_started_at=received_at,
                    last_webhook_received_at=received_at,
                    last_webhook_lag_seconds=lag,
                    updated_at=received_at,
                )
                .on_conflict_do_update(
                    index_elements=["tenant_id", "provider"],
                    set_={
                        "last_webhook_received_at": received_at,
                        "last_webhook_lag_seconds": lag,
                        "updated_at": received_at,
                    },
                )
            )


@dataclass
class _MemoryBucket:
    capacity: int
    refill_per_minute: float
    tokens: float
    updated_at: datetime
    blocked_until: datetime | None = None
    requests_total: int = 0
    rejected_total: int = 0
    throttled_total: int = 0
    last_retry_after_seconds: float | None = None


@dataclass
class LocalConnectorState:
    """In-memory state. Local, test and the certification harness only."""

    environment: Environment
    certification_harness: bool = False
    buckets: dict[tuple[UUID, str], _MemoryBucket] = field(default_factory=dict)
    outcomes: list[tuple[UUID, str, CallOutcome]] = field(default_factory=list)
    webhooks: list[tuple[UUID, str, datetime, datetime | None]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.environment in PRODUCTION_LIKE_ENVIRONMENTS and not self.certification_harness:
            raise ConnectorStateConfigurationError(
                "the in-memory connector state is forbidden in staging and production"
            )

    def _bucket(self, tenant_id: UUID, provider: str, defaults: QuotaSpec) -> _MemoryBucket:
        key = (tenant_id, provider)
        if key not in self.buckets:
            self.buckets[key] = _MemoryBucket(
                capacity=defaults.capacity,
                refill_per_minute=defaults.refill_per_minute,
                tokens=float(defaults.capacity),
                updated_at=datetime.now(UTC),
            )
        return self.buckets[key]

    async def acquire(self, tenant_id: UUID, provider: str, defaults: QuotaSpec) -> QuotaGrant:
        now = datetime.now(UTC)
        bucket = self._bucket(tenant_id, provider, defaults)
        decision = _decide(
            tokens=bucket.tokens,
            capacity=bucket.capacity,
            per_minute=bucket.refill_per_minute,
            updated_at=bucket.updated_at,
            blocked_until=bucket.blocked_until,
            now=now,
        )
        bucket.tokens, bucket.updated_at = decision.remaining, now
        if not decision.granted:
            bucket.rejected_total += 1
            raise _quota_error(provider, decision.retry_after)
        bucket.requests_total += 1
        return QuotaGrant(remaining=decision.remaining, capacity=decision.capacity)

    async def throttled(
        self, tenant_id: UUID, provider: str, retry_after_seconds: float, defaults: QuotaSpec
    ) -> None:
        now = datetime.now(UTC)
        bucket = self._bucket(tenant_id, provider, defaults)
        bucket.tokens, bucket.updated_at = 0.0, now
        bucket.blocked_until = now + timedelta(seconds=retry_after_seconds)
        bucket.throttled_total += 1
        bucket.last_retry_after_seconds = retry_after_seconds

    async def record_outcome(self, tenant_id: UUID, provider: str, outcome: CallOutcome) -> None:
        self.outcomes.append((tenant_id, provider, outcome))

    async def record_webhook(
        self, tenant_id: UUID, provider: str, received_at: datetime, signed_at: datetime | None
    ) -> None:
        self.webhooks.append((tenant_id, provider, received_at, signed_at))
