"""Outreach_Service status events: storage on receipt and asynchronous processing.

The receiver authenticates the raw bytes, parses them as ``downstream-status-v1`` and calls
:func:`store_status_event` inside one tenant transaction. The event row and its
``process_outreach_event`` command commit together, so an acknowledged event is never lost and a
rolled-back one never runs. The primary key ``(tenant_id, event_id)`` makes a redelivery a no-op.

:class:`ProcessOutreachEventHandler` then acts on the stored event:

==================================  ===========================================================
``interview.scheduled``             pull the handoff (no transaction open during the call), map
                                    it to the Application by ``outreach_record_id``, and apply it
``interview.unscheduled``           cancel the record's unstarted Interview
anything else                       stored as ``ignored``
==================================  ===========================================================

Handoff responses: 403 (not scheduled yet), 401, 429, 5xx and no response retry under
``retry-v1`` and dead-letter with an operator notification when attempts run out; an invalid
handoff dead-letters at once. An event naming no known Application is marked ``unmatched`` and
an operator is notified.
"""

import hashlib
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from hiring_platform.domain.enums import StatusEventStatus
from hiring_platform.interviews.contracts import (
    EVENT_SCHEDULED,
    EVENT_UNSCHEDULED,
    StatusEventV1,
)
from hiring_platform.interviews.handoff_client import OutreachHandoffPort
from hiring_platform.interviews.handoffs import (
    HandoffInvalidError,
    HandoffUnavailableError,
    apply_handoff,
    cancel_unstarted,
    fetch_handoff,
)
from hiring_platform.persistence.models import Application, OutreachStatusEvent
from hiring_platform.workers.errors import PermanentCommandError, RetryableCommandError
from hiring_platform.workers.notifier import queue_operator_notification
from hiring_platform.workers.outbox import ClaimedCommand, CommandType, Outbox, enqueue

logger = logging.getLogger("hiring_platform.outreach_events")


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


async def _mark_event(
    session: AsyncSession,
    event_id: UUID,
    status: StatusEventStatus,
    application_id: UUID | None = None,
) -> None:
    await session.execute(
        update(OutreachStatusEvent)
        .where(OutreachStatusEvent.event_id == event_id)
        .values(status=status.value, application_id=application_id, processed_at=datetime.now(UTC))
    )


async def _application_for(session: AsyncSession, outreach_record_id: UUID) -> Application | None:
    return await session.scalar(
        select(Application).where(Application.outreach_record_id == outreach_record_id)
    )


class ProcessOutreachEventHandler:
    command_type = CommandType.PROCESS_OUTREACH_EVENT

    def __init__(self, outbox: Outbox, handoffs: OutreachHandoffPort, *, lead: timedelta) -> None:
        self._outbox = outbox
        self._handoffs = handoffs
        self._lead = lead

    async def __call__(self, command: ClaimedCommand) -> None:
        event_id = UUID(str(command.payload["event_id"]))
        async with self._outbox.guarded(command) as session:
            event = await session.scalar(
                select(OutreachStatusEvent).where(OutreachStatusEvent.event_id == event_id)
            )
        if event is None or event.status != StatusEventStatus.RECEIVED.value:
            async with self._outbox.fenced(command):
                pass
            return
        if event.event_type == EVENT_SCHEDULED:
            await self._scheduled(command, event)
        elif event.event_type == EVENT_UNSCHEDULED:
            await self._unscheduled(command, event)
        else:
            async with self._outbox.fenced(command) as session:
                await _mark_event(session, event_id, StatusEventStatus.IGNORED)
        logger.info(
            "status_event_processed",
            extra={
                "event_id": str(event_id),
                "event_type": event.event_type,
                "correlation_id": str(command.correlation_id),
            },
        )

    async def _scheduled(self, command: ClaimedCommand, event: OutreachStatusEvent) -> None:
        try:
            handoff = await fetch_handoff(
                self._handoffs, event.outreach_record_id, correlation_id=command.correlation_id
            )
        except HandoffUnavailableError as exc:
            raise RetryableCommandError(exc.code) from None
        except HandoffInvalidError as exc:
            raise PermanentCommandError(exc.code) from None

        async with self._outbox.fenced(command) as session:
            application = await _application_for(session, event.outreach_record_id)
            if application is None:
                await _mark_event(session, event.event_id, StatusEventStatus.UNMATCHED)
                await queue_operator_notification(
                    session,
                    tenant_id=command.tenant_id,
                    category="outreach_event_unmatched",
                    subject=str(event.event_id),
                    details={
                        "event_id": str(event.event_id),
                        "outreach_record_id": str(event.outreach_record_id),
                    },
                    correlation_id=command.correlation_id,
                )
                return
            await apply_handoff(
                session,
                tenant_id=command.tenant_id,
                application=application,
                handoff=handoff,
                lead=self._lead,
                correlation_id=command.correlation_id,
                source_event_id=event.event_id,
            )
            await _mark_event(session, event.event_id, StatusEventStatus.PROCESSED, application.id)

    async def _unscheduled(self, command: ClaimedCommand, event: OutreachStatusEvent) -> None:
        async with self._outbox.fenced(command) as session:
            application = await _application_for(session, event.outreach_record_id)
            _, running = await cancel_unstarted(
                session,
                tenant_id=command.tenant_id,
                outreach_record_id=event.outreach_record_id,
                correlation_id=command.correlation_id,
                reason=event.event_type,
            )
            for interview_id in running:
                await queue_operator_notification(
                    session,
                    tenant_id=command.tenant_id,
                    category="interview_unscheduled_while_running",
                    subject=f"{interview_id}:{event.event_id}",
                    details={"interview_id": str(interview_id), "event_id": str(event.event_id)},
                    correlation_id=command.correlation_id,
                )
            await _mark_event(
                session,
                event.event_id,
                StatusEventStatus.PROCESSED
                if application is not None
                else StatusEventStatus.UNMATCHED,
                application.id if application is not None else None,
            )
