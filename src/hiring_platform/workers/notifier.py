"""Operator notification port.

Notifications are queued as ``notify_operator`` outbox commands so they survive restarts; the
handler hands them to an :class:`OperatorNotifierPort`. The local adapter writes a structured
warning log line. Staging and production use the managed Novu adapter
(``managed/novu.py``, ``operator_notifier_backend=novu``) or an injected one.
"""

import logging
from typing import Any, Protocol, runtime_checkable
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from hiring_platform.domain.enums import PRODUCTION_LIKE_ENVIRONMENTS, Environment
from hiring_platform.observability.telemetry import instruments
from hiring_platform.workers.outbox import ClaimedCommand, CommandType, Outbox, enqueue

logger = logging.getLogger("hiring_platform.operator")


@runtime_checkable
class OperatorNotifierPort(Protocol):
    async def notify(self, tenant_id: UUID, category: str, details: dict[str, Any]) -> None: ...


class LogOperatorNotifier:
    def __init__(self, *, environment: Environment) -> None:
        if environment in PRODUCTION_LIKE_ENVIRONMENTS:
            raise RuntimeError("the log operator notifier is forbidden in this environment")
        self.sent: list[tuple[UUID, str, dict[str, Any]]] = []

    async def notify(self, tenant_id: UUID, category: str, details: dict[str, Any]) -> None:
        self.sent.append((tenant_id, category, details))
        logger.warning(
            "operator_notification",
            extra={"tenant_id": str(tenant_id), "category": category, "fields": details},
        )


async def queue_operator_notification(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    category: str,
    subject: str,
    details: dict[str, Any],
    correlation_id: UUID,
) -> None:
    """Queue at most one notification per category and subject."""

    await enqueue(
        session,
        tenant_id=tenant_id,
        command_type=CommandType.NOTIFY_OPERATOR,
        payload={"category": category, "subject": subject, "details": details},
        idempotency_key=f"notify_operator:{category}:{subject}",
        correlation_id=correlation_id,
    )


class NotifyOperatorHandler:
    command_type = CommandType.NOTIFY_OPERATOR

    def __init__(self, outbox: Outbox, notifier: OperatorNotifierPort) -> None:
        self._outbox = outbox
        self._notifier = notifier

    async def __call__(self, command: ClaimedCommand) -> None:
        payload = command.payload
        category = str(payload.get("category"))
        outcome = "failed"
        try:
            await self._notifier.notify(
                command.tenant_id,
                category,
                {"subject": payload.get("subject"), **dict(payload.get("details") or {})},
            )
            outcome = "delivered"
        finally:
            # Categories are a closed, code-defined set, so the attribute stays low-cardinality.
            instruments().operator_notifications.add(
                1,
                {
                    "hiring_platform.notification.category": category[:64],
                    "hiring_platform.outcome": outcome,
                },
            )
        async with self._outbox.fenced(command):
            pass
