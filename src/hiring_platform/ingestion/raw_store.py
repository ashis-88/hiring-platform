"""Raw source records: every partner profile as received, before any interpretation.

Pushed and pulled profiles both land here, each with a ``process_raw_record`` outbox command
written in the same transaction, so one pipeline processes every profile whatever its route.

The payload is envelope-encrypted under the tenant's data key (V2 task 12): the row stores only
ciphertext. ``payload_sha256`` is a digest of the whole canonical profile, which is not
enumerable, and is kept for de-duplication evidence.
"""

import hashlib
import json
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import insert, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from hiring_platform.domain.enums import RawRecordStatus, ReceivedVia, SourceProvider
from hiring_platform.persistence.models import JobProviderRef, RawSourceRecord, WebhookEvent
from hiring_platform.protection.fields import raw_payload_columns
from hiring_platform.protection.session import tenant_cipher
from hiring_platform.sourcing.ports import WebhookBatch
from hiring_platform.workers.outbox import CommandType, enqueue


def payload_digest(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def strip_nul(value: Any) -> Any:
    """PostgreSQL ``jsonb`` cannot hold U+0000. Partner payloads are untrusted, so NUL characters
    are removed from every key and string before storage rather than failing the whole batch."""

    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, dict):
        return {strip_nul(k): strip_nul(v) for k, v in value.items()}
    if isinstance(value, list):
        return [strip_nul(item) for item in value]
    return value


@dataclass(frozen=True, slots=True)
class PushStoreResult:
    duplicate: bool
    record_ids: tuple[UUID, ...]


async def _insert_record(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    provider: SourceProvider,
    received_via: ReceivedVia,
    payload: dict[str, Any],
    source_profile_id: str | None,
    correlation_id: UUID,
    provider_event_id: str | None = None,
    sourcing_run_id: UUID | None = None,
    job_id: UUID | None = None,
) -> UUID:
    record_id = uuid4()
    payload = strip_nul(payload)
    if not isinstance(source_profile_id, str) or not source_profile_id.strip():
        source_profile_id = None
    else:
        source_profile_id = strip_nul(source_profile_id)[:255]
    cipher = await tenant_cipher(session)
    await session.execute(
        insert(RawSourceRecord).values(
            id=record_id,
            tenant_id=tenant_id,
            provider=provider.value,
            received_via=received_via.value,
            provider_event_id=provider_event_id,
            source_profile_id=source_profile_id,
            **raw_payload_columns(cipher, record_id, payload),
            payload_sha256=payload_digest(payload),
            sourcing_run_id=sourcing_run_id,
            job_id=job_id,
            status=RawRecordStatus.RECEIVED.value,
            correlation_id=correlation_id,
        )
    )
    await enqueue(
        session,
        tenant_id=tenant_id,
        command_type=CommandType.PROCESS_RAW_RECORD,
        payload={"raw_record_id": str(record_id)},
        idempotency_key=f"process_raw_record:{record_id}",
        correlation_id=correlation_id,
    )
    return record_id


async def store_push_batch(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    provider: SourceProvider,
    batch: WebhookBatch,
    correlation_id: UUID,
) -> PushStoreResult:
    event_id = strip_nul(batch.event_id)
    inserted = await session.execute(
        pg_insert(WebhookEvent)
        .values(
            tenant_id=tenant_id,
            provider=provider.value,
            provider_event_id=event_id,
            profile_count=len(batch.profiles),
        )
        .on_conflict_do_nothing(index_elements=["tenant_id", "provider", "provider_event_id"])
        .returning(WebhookEvent.provider_event_id)
    )
    if inserted.scalar_one_or_none() is None:
        return PushStoreResult(duplicate=True, record_ids=())

    refs = {strip_nul(item.job_ref) for item in batch.profiles if item.job_ref}
    job_for_ref: dict[str, UUID] = {}
    if refs:
        rows = await session.execute(
            select(JobProviderRef.external_job_ref, JobProviderRef.job_id).where(
                JobProviderRef.provider == provider.value,
                JobProviderRef.external_job_ref.in_(refs),
            )
        )
        job_for_ref = {ref: job_id for ref, job_id in rows.all()}

    record_ids = []
    for item in batch.profiles:
        record_ids.append(
            await _insert_record(
                session,
                tenant_id=tenant_id,
                provider=provider,
                received_via=ReceivedVia.PUSH,
                payload=item.payload,
                source_profile_id=item.source_profile_id,
                correlation_id=correlation_id,
                provider_event_id=event_id,
                job_id=job_for_ref.get(strip_nul(item.job_ref)) if item.job_ref else None,
            )
        )
    return PushStoreResult(duplicate=False, record_ids=tuple(record_ids))


async def store_pulled_profile(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    provider: SourceProvider,
    payload: dict[str, Any],
    source_profile_id: str | None,
    sourcing_run_id: UUID,
    job_id: UUID,
    correlation_id: UUID,
) -> UUID:
    return await _insert_record(
        session,
        tenant_id=tenant_id,
        provider=provider,
        received_via=ReceivedVia.PULL,
        payload=payload,
        source_profile_id=source_profile_id,
        correlation_id=correlation_id,
        sourcing_run_id=sourcing_run_id,
        job_id=job_id,
    )
