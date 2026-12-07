"""Operator views and actions (Requirements 3.6, 10.9, 13.2).

Quarantined raw payloads are personal data from partners; only the operator role reaches these
routes, and the payload is returned only when asked for explicitly. Payloads are stored sealed
(V2 task 12): asking for them decrypts them and records a ``data.accessed`` audit event naming the
records, in the same transaction. A payload purged by retention is returned as ``null``.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select

from hiring_platform.domain.actor import Actor
from hiring_platform.domain.enums import RawRecordStatus, SourceProvider
from hiring_platform.forwarding.service import ForwardingService
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import (
    DeadLetter,
    PlatformFlags,
    RawSourceRecord,
    SourceProviderSetting,
)
from hiring_platform.privacy.access import record_access
from hiring_platform.protection.fields import ProtectedDataUnavailableError, raw_payload
from hiring_platform.protection.session import tenant_cipher
from hiring_platform.sourcing.providers_state import enable_provider


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class QuarantinedOut(_Out):
    id: UUID
    provider: str
    received_via: str
    source_profile_id: str | None
    quarantine_reason: str | None
    correlation_id: UUID
    received_at: datetime
    payload: dict[str, Any] | None


class QuarantineListOut(_Out):
    items: tuple[QuarantinedOut, ...]


class DeadLetterOut(_Out):
    id: UUID
    command_id: UUID
    command_type: str
    reason: str
    created_at: datetime


class DeadLetterListOut(_Out):
    items: tuple[DeadLetterOut, ...]


class ProviderStatusOut(_Out):
    provider: SourceProvider
    enabled: bool
    disabled_reason: str | None
    disabled_at: datetime | None


class PlatformStatusOut(_Out):
    forwarding_paused: bool
    paused_reason: str | None
    providers: tuple[ProviderStatusOut, ...]


@dataclass
class OperatorService:
    database: Database
    forwarding: ForwardingService

    async def quarantine(
        self, actor: Actor, *, include_payload: bool, limit: int
    ) -> QuarantineListOut:
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            rows = (
                await session.scalars(
                    select(RawSourceRecord)
                    .where(RawSourceRecord.status == RawRecordStatus.QUARANTINED.value)
                    .order_by(RawSourceRecord.received_at.desc())
                    .limit(limit)
                )
            ).all()
            payloads: dict[UUID, dict[str, Any] | None] = {}
            if include_payload and rows:
                cipher = await tenant_cipher(session)
                for r in rows:
                    try:
                        payloads[r.id] = raw_payload(cipher, r)
                    except ProtectedDataUnavailableError:
                        payloads[r.id] = None
                await record_access(
                    session,
                    actor,
                    subject_type="raw_source_record",
                    subject_id="quarantine",
                    record_ids=tuple(str(r.id) for r in rows if payloads[r.id] is not None),
                    data_classes=("sourcing_raw_record",),
                    purpose="quarantine_review",
                )
        return QuarantineListOut(
            items=tuple(
                QuarantinedOut(
                    id=r.id,
                    provider=r.provider,
                    received_via=r.received_via,
                    source_profile_id=r.source_profile_id,
                    quarantine_reason=r.quarantine_reason,
                    correlation_id=r.correlation_id,
                    received_at=r.received_at,
                    payload=payloads.get(r.id) if include_payload else None,
                )
                for r in rows
            )
        )

    async def dead_letters(self, actor: Actor, *, limit: int) -> DeadLetterListOut:
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            rows = (
                await session.scalars(
                    select(DeadLetter).order_by(DeadLetter.created_at.desc()).limit(limit)
                )
            ).all()
        return DeadLetterListOut(
            items=tuple(
                DeadLetterOut(
                    id=r.id,
                    command_id=r.command_id,
                    command_type=r.command_type,
                    reason=r.reason,
                    created_at=r.created_at,
                )
                for r in rows
            )
        )

    async def status(self, actor: Actor) -> PlatformStatusOut:
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            flags = await session.scalar(select(PlatformFlags))
            settings = {
                row.provider: row
                for row in (await session.scalars(select(SourceProviderSetting))).all()
            }
        providers = []
        for provider in SourceProvider:
            row = settings.get(provider.value)
            providers.append(
                ProviderStatusOut(
                    provider=provider,
                    enabled=row is None or row.enabled,
                    disabled_reason=row.disabled_reason if row else None,
                    disabled_at=row.disabled_at if row else None,
                )
            )
        return PlatformStatusOut(
            forwarding_paused=bool(flags and flags.forwarding_paused),
            paused_reason=flags.paused_reason if flags else None,
            providers=tuple(providers),
        )

    async def enable_provider(self, actor: Actor, provider: SourceProvider) -> PlatformStatusOut:
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            await enable_provider(
                session,
                tenant_id=actor.tenant_id,
                provider=provider,
                actor=actor.label,
                correlation_id=actor.correlation_id,
            )
        return await self.status(actor)

    async def resume_forwarding(self, actor: Actor) -> PlatformStatusOut:
        await self.forwarding.resume(actor)
        return await self.status(actor)
