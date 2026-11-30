"""Property 10: forwarding is at most once (Requirements 10.5, 10.10).

Whatever the sequence of transport failures, 5xx responses and successes, and even when a second
worker takes over an expired lease mid-flight, the Outreach_Service sees one idempotency key with
identical bytes, so at most one outreach record exists; and a ``forwarded`` application has
exactly one.
"""

import contextlib
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import select, update

from hiring_platform.cv.storage import InMemoryObjectStorage
from hiring_platform.forwarding.client import (
    InMemoryOutreachClient,
    OutreachResponse,
    OutreachTransportError,
)
from hiring_platform.forwarding.service import ForwardApplicationHandler, queue_forward
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import Application, OutboxCommand
from hiring_platform.workers.outbox import CommandType, LeaseLostError, Outbox
from hiring_platform.workers.supervisor import TickResult, Worker
from tests.properties.db import new_tenant
from tests.properties.forwarding_db import PDF, Scenario, seed

pytestmark = pytest.mark.integration

outcomes = st.lists(st.sampled_from(["transport", "503", "429"]), max_size=6)


@settings(
    suppress_health_check=[HealthCheck.function_scoped_fixture], deadline=None, max_examples=60
)
@given(failures=outcomes, takeover=st.booleans())
async def test_at_most_one_outreach_record(
    admin_db: Database, app_db: Database, failures: list[str], takeover: bool
) -> None:
    tenant = await new_tenant(admin_db)
    storage = InMemoryObjectStorage()
    seeded = await seed(
        app_db,
        tenant,
        storage,
        Scenario(True, True, Decimal("5"), "Pune", PDF, False, ["Java"], [], [3], ["Java"]),
    )
    async with app_db.tenant_transaction(tenant) as session:
        await session.execute(
            update(Application)
            .where(Application.id == seeded.application_id)
            .values(status="approved")
        )
        application = await session.scalar(
            select(Application).where(Application.id == seeded.application_id)
        )
        assert application is not None
        await queue_forward(session, application)

    client = InMemoryOutreachClient(
        scripted=[
            OutreachTransportError("t") if f == "transport" else OutreachResponse(int(f), None)
            for f in failures
        ]
    )
    outbox = Outbox(app_db, owner="a", lease_seconds=60)
    handler = ForwardApplicationHandler(outbox, client, storage)
    worker = Worker(
        outbox, {CommandType.FORWARD_APPLICATION: handler}, only_tenants=frozenset({tenant})
    )

    if takeover:
        # Worker A sends, then loses its lease before recording; worker B takes over and resends.
        [first] = await outbox.claim(tenant, limit=1)
        stale = Outbox(app_db, owner="b", lease_seconds=60)
        body = await handler._prepare(first, seeded.application_id, 1)
        assert body is not None
        # Worker A's send may fail in flight; B must still converge either way.
        with contextlib.suppress(OutreachTransportError):
            await client.submit(
                body,
                idempotency_key=f"hp-app-{seeded.application_id}-v1",
                correlation_id=first.correlation_id,
            )
        async with app_db.tenant_transaction(tenant) as session:
            await session.execute(
                update(OutboxCommand).values(
                    lease_expires_at=datetime.now(UTC) - timedelta(seconds=1)
                )
            )
        [second] = await stale.claim(tenant, limit=1)
        stale_worker = Worker(
            stale,
            {CommandType.FORWARD_APPLICATION: ForwardApplicationHandler(stale, client, storage)},
            only_tenants=frozenset({tenant}),
        )
        await stale_worker._run(second, TickResult())
        with pytest.raises(LeaseLostError):
            async with outbox.fenced(first):
                pass

    for _ in range(len(failures) + 3):
        await worker.drain()
        async with app_db.tenant_transaction(tenant) as session:
            await session.execute(
                update(OutboxCommand)
                .where(OutboxCommand.status == "pending")
                .values(next_attempt_at=datetime.now(UTC) - timedelta(seconds=1))
            )

    async with app_db.tenant_transaction(tenant) as session:
        final = await session.scalar(
            select(Application).where(Application.id == seeded.application_id)
        )
    assert final is not None
    assert client.records_created <= 1
    assert len({key for key, _ in client.calls}) <= 1
    bodies = [body for _, body in client.calls]
    assert all(body == bodies[0] for body in bodies)
    if final.status == "forwarded":
        assert client.records_created == 1
        assert final.outreach_record_id is not None
    else:
        assert final.status == "forward_failed"
