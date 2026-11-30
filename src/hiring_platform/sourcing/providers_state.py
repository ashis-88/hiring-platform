"""Per-tenant provider enablement (Requirement 3.6).

A provider with no row is enabled. Authentication failures disable it until an operator
re-enables it, because retrying a revoked credential cannot succeed and may lock the account.
"""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from hiring_platform.audit.audit import AuditEntry, AuditOutcome, AuditRecorder
from hiring_platform.domain.enums import SourceProvider
from hiring_platform.persistence.models import SourceProviderSetting
from hiring_platform.workers.notifier import queue_operator_notification


async def provider_enabled(session: AsyncSession, provider: SourceProvider) -> bool:
    enabled = await session.scalar(
        select(SourceProviderSetting.enabled).where(
            SourceProviderSetting.provider == provider.value
        )
    )
    return enabled is None or bool(enabled)


async def disable_provider(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    provider: SourceProvider,
    reason: str,
    correlation_id: UUID,
    actor: str = "system:worker",
) -> None:
    now = datetime.now(UTC)
    result = await session.execute(
        pg_insert(SourceProviderSetting)
        .values(
            tenant_id=tenant_id,
            provider=provider.value,
            enabled=False,
            disabled_reason=reason,
            disabled_at=now,
            updated_at=now,
        )
        .on_conflict_do_update(
            index_elements=["tenant_id", "provider"],
            set_={
                "enabled": False,
                "disabled_reason": reason,
                "disabled_at": now,
                "updated_at": now,
            },
            where=SourceProviderSetting.enabled.is_(True),
        )
        .returning(SourceProviderSetting.provider)
    )
    if result.scalar_one_or_none() is None:
        return  # already disabled; do not repeat the audit or notification
    await AuditRecorder(session, tenant_id).record(
        AuditEntry(
            actor=actor,
            action="provider.disabled",
            subject_type="source_provider",
            subject_id=provider.value,
            outcome=AuditOutcome.SUCCEEDED,
            correlation_id=correlation_id,
            details={"reason": reason},
        )
    )
    await queue_operator_notification(
        session,
        tenant_id=tenant_id,
        category="provider_disabled",
        subject=f"{provider.value}:{now.isoformat()}",
        details={"provider": provider.value, "reason": reason},
        correlation_id=correlation_id,
    )


async def enable_provider(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    provider: SourceProvider,
    actor: str,
    correlation_id: UUID,
) -> None:
    now = datetime.now(UTC)
    await session.execute(
        pg_insert(SourceProviderSetting)
        .values(tenant_id=tenant_id, provider=provider.value, enabled=True, updated_at=now)
        .on_conflict_do_update(
            index_elements=["tenant_id", "provider"],
            set_={"enabled": True, "disabled_reason": None, "disabled_at": None, "updated_at": now},
        )
    )
    await AuditRecorder(session, tenant_id).record(
        AuditEntry(
            actor=actor,
            action="provider.enabled",
            subject_type="source_provider",
            subject_id=provider.value,
            outcome=AuditOutcome.SUCCEEDED,
            correlation_id=correlation_id,
        )
    )
