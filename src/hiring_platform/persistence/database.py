"""Async PostgreSQL engine, schema readiness and tenant-scoped transactions."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from hiring_platform.config import Settings

if TYPE_CHECKING:
    from hiring_platform.protection.service import DataProtection

# V2 task 12.1 adds 0006 on top of task 12's 0005_data_protection.
EXPECTED_ALEMBIC_REVISION = "0006_outbox_trace_context"
# Keys of ``AsyncSession.info`` set by :meth:`Database.tenant_transaction`; read by
# ``hiring_platform.protection.session``.
SESSION_TENANT_KEY = "hiring_platform.tenant_id"
SESSION_PROTECTION_KEY = "hiring_platform.data_protection"


class DatabaseReadinessError(RuntimeError):
    """PostgreSQL is reachable but not at the schema revision this build expects."""


class Database:
    """Own process-level SQLAlchemy resources. Construction does not connect.

    ``protection`` is the process's envelope-encryption service (V2 task 12). Every tenant
    transaction carries it, so protected columns are sealed and opened with the bound tenant's
    keys. Without it, reading or writing a protected value fails closed.
    """

    def __init__(self, settings: Settings, *, protection: "DataProtection | None" = None) -> None:
        self.protection = protection
        self.engine: AsyncEngine = create_async_engine(
            str(settings.database_url),
            pool_pre_ping=True,
            pool_size=settings.database_pool_size,
            max_overflow=settings.database_max_overflow,
            pool_timeout=settings.database_pool_timeout_seconds,
            connect_args={"connect_timeout": settings.database_connect_timeout_seconds},
        )
        self.session_factory = async_sessionmaker(
            self.engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
        )

    async def probe(self) -> None:
        async with self.engine.connect() as connection:
            revision = await connection.scalar(text("SELECT version_num FROM alembic_version"))
        if revision != EXPECTED_ALEMBIC_REVISION:
            raise DatabaseReadinessError("database schema revision does not match this build")

    async def dispose(self) -> None:
        await self.engine.dispose()

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        """A transaction with no tenant bound. Row-level security hides every tenant row, so this
        is only useful for tenant-independent functions such as API-key resolution."""

        async with self.session_factory() as session, session.begin():
            yield session

    @asynccontextmanager
    async def tenant_transaction(self, tenant_id: UUID) -> AsyncIterator[AsyncSession]:
        """One transaction with the RLS tenant bound locally to it."""

        bound = UUID(str(tenant_id))
        async with self.session_factory() as session, session.begin():
            await session.execute(
                text("SELECT set_config('app.tenant_id', :tenant_id, true)"),
                {"tenant_id": str(bound)},
            )
            session.info[SESSION_TENANT_KEY] = bound
            if self.protection is not None:
                session.info[SESSION_PROTECTION_KEY] = self.protection
            yield session
