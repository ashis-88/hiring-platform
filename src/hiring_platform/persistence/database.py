"""Async PostgreSQL engine, schema readiness and tenant-scoped transactions."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from hiring_platform.config import Settings

# V2 task 12.1 adds 0006 on top of task 12's 0005_data_protection.
EXPECTED_ALEMBIC_REVISION = "0006_outbox_trace_context"


class DatabaseReadinessError(RuntimeError):
    """PostgreSQL is reachable but not at the schema revision this build expects."""


class Database:
    """Own process-level SQLAlchemy resources. Construction does not connect."""

    def __init__(self, settings: Settings) -> None:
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

        async with self.session_factory() as session, session.begin():
            await session.execute(
                text("SELECT set_config('app.tenant_id', :tenant_id, true)"),
                {"tenant_id": str(UUID(str(tenant_id)))},
            )
            yield session
