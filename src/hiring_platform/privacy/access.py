"""Access audit for protected data.

Every read that returns decrypted candidate data to a person or an external caller records a
``data.accessed`` event in the same transaction as the read: who, which subject and records,
which data classes and for what purpose. Values are never recorded. System processing (ingestion,
forwarding, interview preparation) is covered by the audit of the action itself.
"""

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from hiring_platform.audit.audit import AuditEntry, AuditOutcome, AuditRecorder
from hiring_platform.domain.actor import Actor

ACCESS_ACTION = "data.accessed"
SEARCH_ACTION = "data.searched"
MAX_RECORDED_IDS = 200


async def record_access(
    session: AsyncSession,
    actor: Actor,
    *,
    subject_type: str,
    subject_id: str,
    data_classes: Sequence[str],
    purpose: str,
    candidate_id: UUID | None = None,
    record_ids: Sequence[str] = (),
    action: str = ACCESS_ACTION,
) -> UUID:
    details: dict[str, Any] = {"data_classes": sorted(set(data_classes)), "purpose": purpose}
    if candidate_id is not None:
        details["candidate_id"] = str(candidate_id)
    if record_ids:
        details["record_ids"] = list(record_ids[:MAX_RECORDED_IDS])
        details["record_count"] = len(record_ids)
    return await AuditRecorder(session, actor.tenant_id).record(
        AuditEntry(
            actor=actor.label,
            action=action,
            subject_type=subject_type,
            subject_id=subject_id,
            outcome=AuditOutcome.SUCCEEDED,
            correlation_id=actor.correlation_id,
            details=details,
        )
    )
