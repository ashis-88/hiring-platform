"""Transactional outbox: enqueue, claim with leases, fenced completion and retry scheduling.

Commands are written in the same transaction as the state change that requires them, so work is
never lost and never runs for a change that rolled back. Workers claim due commands per tenant
with ``FOR UPDATE SKIP LOCKED`` and a lease; completion and rescheduling are fenced by the lease
token, so a worker whose lease expired cannot overwrite the result of the worker that took over.

The worker iterates tenants rather than claiming across them, so row-level security stays in
force for every query it makes.
"""

import random
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import and_, insert, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from hiring_platform.domain.enums import OutboxStatus
from hiring_platform.observability.telemetry import inject_trace_context
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import DeadLetter, OutboxCommand

RETRY_POLICY_VERSION = "retry-v1"


class CommandType(StrEnum):
    PROCESS_RAW_RECORD = "process_raw_record"
    FETCH_CV = "fetch_cv"
    FORWARD_APPLICATION = "forward_application"
    NOTIFY_OPERATOR = "notify_operator"
    PROCESS_OUTREACH_EVENT = "process_outreach_event"


@dataclass(frozen=True, slots=True)
class OutboxRetryPolicy:
    """``retry-v1``: 5 attempts, 30 s base, doubling, 15 min cap, ±25 % jitter."""

    max_attempts: int = 5
    base_seconds: float = 30.0
    factor: float = 2.0
    cap_seconds: float = 900.0
    jitter: float = 0.25

    def delay(self, attempts: int, rng: random.Random) -> timedelta:
        raw = min(self.cap_seconds, self.base_seconds * self.factor ** max(attempts - 1, 0))
        return timedelta(seconds=max(0.0, raw * (1 + rng.uniform(-self.jitter, self.jitter))))


@dataclass(frozen=True, slots=True)
class ClaimedCommand:
    id: UUID
    tenant_id: UUID
    command_type: CommandType
    payload: dict[str, Any]
    attempts: int
    lease_token: UUID
    correlation_id: UUID
    # W3C trace context of the enqueuing span (V2 task 12.1); empty when it was not traced.
    trace_context: dict[str, str] = field(default_factory=dict)
    # When the command became due (``next_attempt_at`` at claim time), for the queue-age metric.
    due_at: datetime | None = None


class LeaseLostError(RuntimeError):
    """Another worker owns this command now; the current result must be discarded."""


async def enqueue(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    command_type: CommandType,
    payload: dict[str, Any],
    idempotency_key: str,
    correlation_id: UUID,
    not_before: datetime | None = None,
) -> bool:
    """Add a command unless one with the same key exists. Returns whether it was added.

    The current span's W3C trace context is stored with the command, so the worker that runs it
    continues the same trace (P5-REQ-006 criterion 3).
    """

    values: dict[str, Any] = {
        "id": uuid4(),
        "tenant_id": tenant_id,
        "command_type": command_type.value,
        "payload": payload,
        "idempotency_key": idempotency_key,
        "correlation_id": correlation_id,
        "trace_context": inject_trace_context() or None,
    }
    if not_before is not None:
        values["next_attempt_at"] = not_before
    result = await session.execute(
        pg_insert(OutboxCommand)
        .values(**values)
        .on_conflict_do_nothing(index_elements=["tenant_id", "idempotency_key"])
        .returning(OutboxCommand.id)
    )
    return result.scalar_one_or_none() is not None


@dataclass
class Outbox:
    database: Database
    owner: str
    lease_seconds: int = 120
    policy: OutboxRetryPolicy = field(default_factory=OutboxRetryPolicy)
    rng: random.Random = field(default_factory=random.Random)

    async def tenants(self) -> list[UUID]:
        async with self.database.session() as session:
            return list((await session.scalars(text("SELECT id FROM tenants ORDER BY id"))).all())

    async def claim(
        self,
        tenant_id: UUID,
        *,
        limit: int,
        types: frozenset[CommandType] | None = None,
    ) -> list[ClaimedCommand]:
        now = _now()
        async with self.database.tenant_transaction(tenant_id) as session:
            due = or_(
                and_(
                    OutboxCommand.status == OutboxStatus.PENDING.value,
                    OutboxCommand.next_attempt_at <= now,
                ),
                and_(
                    OutboxCommand.status == OutboxStatus.LEASED.value,
                    OutboxCommand.lease_expires_at < now,
                ),
            )
            query = select(OutboxCommand.id).where(due)
            if types is not None:
                query = query.where(OutboxCommand.command_type.in_([t.value for t in types]))
            ids = (
                await session.scalars(
                    query.order_by(OutboxCommand.next_attempt_at)
                    .limit(limit)
                    .with_for_update(skip_locked=True)
                )
            ).all()
            claimed: list[ClaimedCommand] = []
            for command_id in ids:
                token = uuid4()
                row = (
                    await session.execute(
                        update(OutboxCommand)
                        .where(OutboxCommand.id == command_id)
                        .values(
                            status=OutboxStatus.LEASED.value,
                            lease_owner=self.owner,
                            lease_token=token,
                            lease_expires_at=now + timedelta(seconds=self.lease_seconds),
                            attempts=OutboxCommand.attempts + 1,
                        )
                        .returning(
                            OutboxCommand.command_type,
                            OutboxCommand.payload,
                            OutboxCommand.attempts,
                            OutboxCommand.correlation_id,
                            OutboxCommand.trace_context,
                            OutboxCommand.next_attempt_at,
                        )
                    )
                ).one()
                claimed.append(
                    ClaimedCommand(
                        id=command_id,
                        tenant_id=tenant_id,
                        command_type=CommandType(row.command_type),
                        payload=row.payload,
                        attempts=row.attempts,
                        lease_token=token,
                        correlation_id=row.correlation_id,
                        trace_context={
                            str(key): value
                            for key, value in (row.trace_context or {}).items()
                            if isinstance(value, str)
                        },
                        due_at=row.next_attempt_at,
                    )
                )
            return claimed

    @asynccontextmanager
    async def guarded(self, command: ClaimedCommand) -> AsyncIterator[AsyncSession]:
        """A tenant transaction that commits only while this worker still holds the lease. The
        command stays leased; use for intermediate state before an external call."""

        async with self.database.tenant_transaction(command.tenant_id) as session:
            await self._lock_lease(session, command)
            yield session

    @asynccontextmanager
    async def fenced(self, command: ClaimedCommand) -> AsyncIterator[AsyncSession]:
        """A tenant transaction that commits only while this worker still holds the lease, and
        marks the command completed as part of the same commit."""

        async with self.database.tenant_transaction(command.tenant_id) as session:
            await self._lock_lease(session, command)
            yield session
            await session.execute(
                update(OutboxCommand)
                .where(OutboxCommand.id == command.id)
                .values(
                    status=OutboxStatus.COMPLETED.value,
                    completed_at=_now(),
                    lease_token=None,
                    lease_expires_at=None,
                    lease_owner=None,
                    last_error=None,
                )
            )

    async def retry_or_dead_letter(self, command: ClaimedCommand, reason: str) -> bool:
        """Schedule another attempt, or dead-letter when attempts are exhausted. Returns whether
        the command was dead-lettered."""

        if command.attempts >= self.policy.max_attempts:
            await self.dead_letter(command, reason)
            return True
        async with self.database.tenant_transaction(command.tenant_id) as session:
            await self._lock_lease(session, command)
            await session.execute(
                update(OutboxCommand)
                .where(OutboxCommand.id == command.id)
                .values(
                    status=OutboxStatus.PENDING.value,
                    next_attempt_at=_now() + self.policy.delay(command.attempts, self.rng),
                    lease_token=None,
                    lease_expires_at=None,
                    lease_owner=None,
                    last_error=reason[:1000],
                )
            )
        return False

    async def release(self, command: ClaimedCommand, *, delay: timedelta, reason: str) -> None:
        """Put the command back without consuming an attempt (for example, while paused)."""

        async with self.database.tenant_transaction(command.tenant_id) as session:
            await self._lock_lease(session, command)
            await session.execute(
                update(OutboxCommand)
                .where(OutboxCommand.id == command.id)
                .values(
                    status=OutboxStatus.PENDING.value,
                    attempts=OutboxCommand.attempts - 1,
                    next_attempt_at=_now() + delay,
                    lease_token=None,
                    lease_expires_at=None,
                    lease_owner=None,
                    last_error=reason[:1000],
                )
            )

    async def dead_letter(self, command: ClaimedCommand, reason: str) -> None:
        async with self.database.tenant_transaction(command.tenant_id) as session:
            await self._lock_lease(session, command)
            await session.execute(
                update(OutboxCommand)
                .where(OutboxCommand.id == command.id)
                .values(
                    status=OutboxStatus.DEAD_LETTERED.value,
                    lease_token=None,
                    lease_expires_at=None,
                    lease_owner=None,
                    last_error=reason[:1000],
                    completed_at=_now(),
                )
            )
            await session.execute(
                insert(DeadLetter).values(
                    id=uuid4(),
                    tenant_id=command.tenant_id,
                    command_id=command.id,
                    command_type=command.command_type.value,
                    reason=reason[:1000],
                    payload=command.payload,
                )
            )

    @staticmethod
    async def _lock_lease(session: AsyncSession, command: ClaimedCommand) -> None:
        held = await session.scalar(
            select(OutboxCommand.id)
            .where(
                OutboxCommand.id == command.id,
                OutboxCommand.status == OutboxStatus.LEASED.value,
                OutboxCommand.lease_token == command.lease_token,
            )
            .with_for_update()
        )
        if held is None:
            raise LeaseLostError(str(command.id))


def _now() -> datetime:
    return datetime.now(UTC)
