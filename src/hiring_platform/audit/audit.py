"""Append-only audit recording.

Audit events are written in the same transaction as the change they describe, so an event exists
exactly when its change committed. The database rejects UPDATE, DELETE and TRUNCATE on the table.
``details`` is passed through redaction: audit rows are read by more people than raw data is.
"""

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from hiring_platform.persistence.models import AuditEvent
from hiring_platform.security.redaction import redact


class AuditOutcome(StrEnum):
    SUCCEEDED = "succeeded"
    REJECTED = "rejected"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class AuditEntry:
    actor: str
    action: str
    subject_type: str
    subject_id: str
    outcome: AuditOutcome
    correlation_id: UUID
    details: dict[str, Any] = field(default_factory=dict)


class AuditRecorder:
    def __init__(self, session: AsyncSession, tenant_id: UUID) -> None:
        self._session = session
        self._tenant_id = tenant_id

    async def record(self, entry: AuditEntry) -> UUID:
        event_id = uuid4()
        await self._session.execute(
            insert(AuditEvent).values(
                id=event_id,
                tenant_id=self._tenant_id,
                actor=entry.actor,
                action=entry.action,
                subject_type=entry.subject_type,
                subject_id=entry.subject_id,
                outcome=entry.outcome.value,
                details=redact(entry.details),
                correlation_id=entry.correlation_id,
            )
        )
        return event_id

    async def history(self, subject_type: str, subject_id: str) -> list[AuditEvent]:
        result = await self._session.scalars(
            select(AuditEvent)
            .where(AuditEvent.subject_type == subject_type, AuditEvent.subject_id == subject_id)
            .order_by(AuditEvent.sequence_number)
        )
        return list(result)
