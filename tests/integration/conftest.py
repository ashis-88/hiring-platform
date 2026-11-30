from collections.abc import AsyncIterator, Callable, Coroutine
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from hiring_platform.config import Settings
from hiring_platform.persistence.database import Database
from tests.conftest import PostgresUrls

pytestmark = pytest.mark.integration


def _settings(url: str) -> Settings:
    return Settings(_env_file=None, database_url=url, environment="test")  # type: ignore[call-arg]


@pytest.fixture(scope="session")
async def app_db(postgres_urls: PostgresUrls) -> AsyncIterator[Database]:
    """Connected as the RLS-bound runtime role."""

    database = Database(_settings(postgres_urls.application))
    yield database
    await database.dispose()


@pytest.fixture(scope="session")
async def admin_db(postgres_urls: PostgresUrls) -> AsyncIterator[Database]:
    """Connected as the migrator. Use only for setup that the runtime role may not do."""

    database = Database(_settings(postgres_urls.admin))
    yield database
    await database.dispose()


type TenantFactory = Callable[[], Coroutine[Any, Any, UUID]]


@pytest.fixture
def make_tenant(admin_db: Database) -> TenantFactory:
    async def create() -> UUID:
        tenant_id = uuid4()
        async with admin_db.session() as session:
            await session.execute(
                text("INSERT INTO tenants (id, name) VALUES (:id, :name)"),
                {"id": tenant_id, "name": f"tenant-{tenant_id.hex[:8]}"},
            )
        return tenant_id

    return create
