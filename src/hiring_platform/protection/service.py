"""Tenant key provisioning, caching and rotation over ``tenant_data_keys``.

Each tenant has one active key version (a partial unique index enforces it) and any number of
retired ones that still decrypt. A version holds a wrapped data key and a wrapped index key. The
index key is carried unchanged into every new version (re-wrapped), so rotating the data key never
invalidates a blind index; only the data key changes.

Keys are provisioned on first use with ``INSERT ... ON CONFLICT DO NOTHING`` and a re-read, so two
concurrent first writers for a tenant agree on one key instead of each encrypting under a key the
other discards.

Every method takes the caller's tenant transaction instead of holding its own connection: the key
rows are under row-level security, so the keys reachable are exactly the bound tenant's.

Unwrapped material is cached per process by ``(tenant, version)``, bounded, and never written
anywhere. That cache is the same trust boundary as the plaintext values it protects.
"""

import logging
from collections import OrderedDict
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from hiring_platform.audit.audit import AuditEntry, AuditOutcome, AuditRecorder
from hiring_platform.persistence.models import TenantDataKey
from hiring_platform.protection.cipher import TenantCipher
from hiring_platform.protection.envelope import KeyMaterial, new_key
from hiring_platform.protection.keys import KeyWrapperPort, WrapContext

logger = logging.getLogger("hiring_platform.protection")


class DataProtection:
    def __init__(self, wrapper: KeyWrapperPort, *, max_cached_versions: int = 1024) -> None:
        self._wrapper = wrapper
        self._max_cached = max_cached_versions
        self._cache: OrderedDict[tuple[UUID, int], KeyMaterial] = OrderedDict()

    @property
    def wrapper_name(self) -> str:
        return self._wrapper.name

    def probe(self) -> None:
        self._wrapper.probe()

    def clear_cache(self) -> None:
        self._cache.clear()

    async def cipher(self, session: AsyncSession, tenant_id: UUID) -> TenantCipher:
        """The tenant's keys, provisioning version 1 on first use. ``session`` must be a tenant
        transaction for ``tenant_id``."""

        rows = await self._rows(session)
        if not any(row.retired_at is None for row in rows):
            await self._provision(session, tenant_id)
            rows = await self._rows(session)
        materials: dict[int, KeyMaterial] = {}
        current: KeyMaterial | None = None
        for row in rows:
            material = await self._material(tenant_id, row)
            materials[row.key_version] = material
            if row.retired_at is None:
                current = material
        if current is None:
            raise RuntimeError("tenant has no active data key")
        return TenantCipher(tenant_id=tenant_id, current=current, materials=materials)

    async def rotate(
        self, session: AsyncSession, tenant_id: UUID, *, actor: str, correlation_id: UUID
    ) -> int:
        """Retire the active data key and activate a new version. Returns the active version.

        Existing values stay readable under the retired version; the backfill job re-encrypts
        them to the new one. Concurrent rotations serialize on the active row; the loser returns
        the version the winner created.
        """

        active = await session.scalar(
            select(TenantDataKey)
            .where(TenantDataKey.retired_at.is_(None))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if active is None:
            existing = await session.scalar(
                select(TenantDataKey.key_version)
                .where(TenantDataKey.retired_at.is_(None))
                .execution_options(populate_existing=True)
            )
            if existing is not None:
                return existing
            await self._provision(session, tenant_id)
            return (await self.cipher(session, tenant_id)).version
        index_key = await self._wrapper.unwrap(
            active.wrapped_index_key, WrapContext(str(tenant_id), "index")
        )
        next_version = active.key_version + 1
        now = datetime.now(UTC)
        await session.execute(
            update(TenantDataKey)
            .where(TenantDataKey.key_version == active.key_version)
            .values(retired_at=now)
        )
        await session.execute(
            pg_insert(TenantDataKey).values(
                tenant_id=tenant_id,
                key_version=next_version,
                wrapped_data_key=await self._wrapper.wrap(
                    new_key(), WrapContext(str(tenant_id), "data")
                ),
                wrapped_index_key=await self._wrapper.wrap(
                    index_key, WrapContext(str(tenant_id), "index")
                ),
                wrapper=self._wrapper.name,
            )
        )
        await AuditRecorder(session, tenant_id).record(
            AuditEntry(
                actor=actor,
                action="data_key.rotated",
                subject_type="tenant_data_key",
                subject_id=str(next_version),
                outcome=AuditOutcome.SUCCEEDED,
                correlation_id=correlation_id,
                details={"retired_version": active.key_version, "wrapper": self._wrapper.name},
            )
        )
        logger.info(
            "tenant_data_key_rotated",
            extra={"tenant_id": str(tenant_id), "key_version": next_version},
        )
        return next_version

    async def _rows(self, session: AsyncSession) -> list[TenantDataKey]:
        return list(
            (
                await session.scalars(
                    select(TenantDataKey)
                    .order_by(TenantDataKey.key_version)
                    .execution_options(populate_existing=True)
                )
            ).all()
        )

    async def _provision(self, session: AsyncSession, tenant_id: UUID) -> None:
        # The plaintext keys generated here are discarded: the row is re-read and unwrapped, so
        # whichever insert won the race is the key every caller uses.
        await session.execute(
            pg_insert(TenantDataKey)
            .values(
                tenant_id=tenant_id,
                key_version=1,
                wrapped_data_key=await self._wrapper.wrap(
                    new_key(), WrapContext(str(tenant_id), "data")
                ),
                wrapped_index_key=await self._wrapper.wrap(
                    new_key(), WrapContext(str(tenant_id), "index")
                ),
                wrapper=self._wrapper.name,
            )
            .on_conflict_do_nothing()
        )

    async def _material(self, tenant_id: UUID, row: TenantDataKey) -> KeyMaterial:
        cache_key = (tenant_id, row.key_version)
        cached = self._cache.get(cache_key)
        if cached is not None:
            self._cache.move_to_end(cache_key)
            return cached
        material = KeyMaterial(
            version=row.key_version,
            data_key=await self._wrapper.unwrap(
                row.wrapped_data_key, WrapContext(str(tenant_id), "data")
            ),
            index_key=await self._wrapper.unwrap(
                row.wrapped_index_key, WrapContext(str(tenant_id), "index")
            ),
        )
        self._cache[cache_key] = material
        while len(self._cache) > self._max_cached:
            self._cache.popitem(last=False)
        return material
