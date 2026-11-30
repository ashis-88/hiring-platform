"""Outbox leasing, fencing, retries, dead letters and the worker's handler outcomes (Task 5.1)."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, update

from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import DeadLetter, OutboxCommand
from hiring_platform.workers.errors import (
    DeferCommand,
    PermanentCommandError,
    RetryableCommandError,
)
from hiring_platform.workers.notifier import LogOperatorNotifier, NotifyOperatorHandler
from hiring_platform.workers.outbox import (
    ClaimedCommand,
    CommandType,
    LeaseLostError,
    Outbox,
    enqueue,
)
from hiring_platform.workers.supervisor import Worker
from tests.integration.conftest import TenantFactory

pytestmark = pytest.mark.integration


async def add(db: Database, tenant: UUID, key: str = "k1") -> bool:
    async with db.tenant_transaction(tenant) as session:
        return await enqueue(
            session,
            tenant_id=tenant,
            command_type=CommandType.FETCH_CV,
            payload={"n": 1},
            idempotency_key=key,
            correlation_id=uuid4(),
        )


async def row(db: Database, tenant: UUID) -> OutboxCommand:
    async with db.tenant_transaction(tenant) as session:
        return (await session.scalars(select(OutboxCommand))).one()


async def make_due(db: Database, tenant: UUID) -> None:
    async with db.tenant_transaction(tenant) as session:
        await session.execute(
            update(OutboxCommand).values(next_attempt_at=datetime.now(UTC) - timedelta(seconds=1))
        )


async def test_enqueue_is_idempotent(app_db: Database, make_tenant: TenantFactory) -> None:
    tenant = await make_tenant()
    assert await add(app_db, tenant) is True
    assert await add(app_db, tenant) is False


async def test_claim_leases_and_fences(app_db: Database, make_tenant: TenantFactory) -> None:
    tenant = await make_tenant()
    await add(app_db, tenant)
    first = Outbox(app_db, owner="w1", lease_seconds=60)
    second = Outbox(app_db, owner="w2", lease_seconds=60)
    [claimed] = await first.claim(tenant, limit=10)
    assert claimed.attempts == 1
    assert await second.claim(tenant, limit=10) == []

    # Expire the lease; the second worker takes over and the first can no longer complete.
    async with app_db.tenant_transaction(tenant) as session:
        await session.execute(
            update(OutboxCommand).values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
    [taken] = await second.claim(tenant, limit=10)
    assert taken.lease_token != claimed.lease_token and taken.attempts == 2
    with pytest.raises(LeaseLostError):
        async with first.fenced(claimed):
            pass
    async with second.fenced(taken):
        pass
    assert (await row(app_db, tenant)).status == "completed"


async def test_retries_then_dead_letters(app_db: Database, make_tenant: TenantFactory) -> None:
    tenant = await make_tenant()
    await add(app_db, tenant)
    outbox = Outbox(app_db, owner="w")
    for attempt in range(1, 6):
        await make_due(app_db, tenant)
        [command] = await outbox.claim(tenant, limit=1)
        assert command.attempts == attempt
        dead = await outbox.retry_or_dead_letter(command, f"boom {attempt}")
        assert dead is (attempt == 5)
        stored = await row(app_db, tenant)
        if not dead:
            assert stored.status == "pending"
            assert stored.next_attempt_at > datetime.now(UTC)
    assert (await row(app_db, tenant)).status == "dead_lettered"
    async with app_db.tenant_transaction(tenant) as session:
        letter = (await session.scalars(select(DeadLetter))).one()
    assert letter.reason == "boom 5"


async def test_release_does_not_consume_an_attempt(
    app_db: Database, make_tenant: TenantFactory
) -> None:
    tenant = await make_tenant()
    await add(app_db, tenant)
    outbox = Outbox(app_db, owner="w")
    [command] = await outbox.claim(tenant, limit=1)
    await outbox.release(command, delay=timedelta(0), reason="paused")
    stored = await row(app_db, tenant)
    assert (stored.status, stored.attempts) == ("pending", 0)


class Scripted:
    def __init__(self, outbox: Outbox, outcome: Exception | None) -> None:
        self.outbox = outbox
        self.outcome = outcome
        self.calls = 0

    async def __call__(self, command: ClaimedCommand) -> None:
        self.calls += 1
        if self.outcome is not None:
            raise self.outcome
        async with self.outbox.fenced(command):
            pass


@pytest.mark.parametrize(
    ("outcome", "status", "attempts"),
    [
        (None, "completed", 1),
        (RetryableCommandError("later"), "pending", 1),
        (RuntimeError("surprise"), "pending", 1),
        (PermanentCommandError("never"), "dead_lettered", 1),
        (DeferCommand("paused", 60), "pending", 0),
    ],
)
async def test_worker_maps_handler_outcomes(
    app_db: Database,
    make_tenant: TenantFactory,
    outcome: Exception | None,
    status: str,
    attempts: int,
) -> None:
    tenant = await make_tenant()
    await add(app_db, tenant)
    outbox = Outbox(app_db, owner="w")
    notifier = LogOperatorNotifier(environment="test")
    handler = Scripted(outbox, outcome)
    worker = Worker(
        outbox,
        {
            CommandType.FETCH_CV: handler,
            CommandType.NOTIFY_OPERATOR: NotifyOperatorHandler(outbox, notifier),
        },
        only_tenants=frozenset({tenant}),
    )
    await worker.drain()
    async with app_db.tenant_transaction(tenant) as session:
        stored = (
            await session.scalars(
                select(OutboxCommand).where(OutboxCommand.command_type == "fetch_cv")
            )
        ).one()
    assert (stored.status, stored.attempts) == (status, attempts)
    assert handler.calls == 1
    if status == "dead_lettered":
        assert [category for _, category, _ in notifier.sent] == ["command_dead_lettered"]
    else:
        assert notifier.sent == []
