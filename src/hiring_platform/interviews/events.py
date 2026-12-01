"""Outreach_Service status events: storage on receipt.

The receiver authenticates the raw bytes, parses them as ``downstream-status-v1`` and calls
:func:`store_status_event` inside one tenant transaction. The event row and its
``process_outreach_event`` command commit together, so an acknowledged event is never lost and a
rolled-back one never runs. The primary key ``(tenant_id, event_id)`` makes a redelivery a no-op.
"""

import hashlib
from uuid import UUID

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from hiring_platform.domain.enums import StatusEventStatus
from hiring_platform.interviews.contracts import StatusEventV1
from hiring_platform.persistence.models import OutreachStatusEvent
from hiring_platform.workers.outbox import CommandType, enqueue


def status_event_secret_name(tenant_id: UUID) -> str:
    return f"outreach-status-webhook-{tenant_id}"


def process_command_key(event_id: UUID) -> str:
    return f"process_outreach_event:{event_id}"


async def store_status_event(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    event: StatusEventV1,
    body: bytes,
    correlation_id: UUID,
) -> bool:
    """Store the event and queue its processing. Returns ``False`` for a repeated event id."""

    inserted = await session.execute(
        pg_insert(OutreachStatusEvent)
        .values(
            tenant_id=tenant_id,
            event_id=event.event_id,
            schema_version=event.schema_version,
            event_type=event.event_type,
            outreach_record_id=event.outreach_record_id,
            interview_status=event.interview_status,
            occurred_at=event.occurred_at,
            sender_correlation_id=event.correlation_id,
            document=event.model_dump(mode="json"),
            body_sha256=hashlib.sha256(body).hexdigest(),
            status=StatusEventStatus.RECEIVED.value,
            correlation_id=correlation_id,
        )
        .on_conflict_do_nothing(index_elements=["tenant_id", "event_id"])
        .returning(OutreachStatusEvent.event_id)
    )
    if inserted.scalar_one_or_none() is None:
        return False
    await enqueue(
        session,
        tenant_id=tenant_id,
        command_type=CommandType.PROCESS_OUTREACH_EVENT,
        payload={"event_id": str(event.event_id)},
        idempotency_key=process_command_key(event.event_id),
        correlation_id=correlation_id,
    )
    return True
