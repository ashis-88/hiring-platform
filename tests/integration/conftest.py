from collections.abc import AsyncIterator, Callable, Coroutine
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text

from hiring_platform.app import create_app
from hiring_platform.config import Settings
from hiring_platform.container import ApplicationContainer
from hiring_platform.cv.storage import InMemoryObjectStorage
from hiring_platform.domain.enums import Role
from hiring_platform.persistence.api_keys import issue_api_key
from hiring_platform.persistence.database import Database
from hiring_platform.protection.keys import LocalKekWrapper
from hiring_platform.protection.service import DataProtection
from hiring_platform.security.secrets import EnvironmentSecretProvider
from tests.conftest import PostgresUrls

pytestmark = pytest.mark.integration


def _settings(url: str) -> Settings:
    return Settings(_env_file=None, database_url=url, environment="test")  # type: ignore[call-arg]


def data_protection_for_tests() -> DataProtection:
    """Envelope encryption with the test KEK (tests/conftest.py), as the container builds it."""

    return DataProtection(
        LocalKekWrapper(
            EnvironmentSecretProvider(environment="test"),
            secret_name="data-kek",
            environment="test",
        )
    )


@pytest.fixture(scope="session")
async def app_db(postgres_urls: PostgresUrls) -> AsyncIterator[Database]:
    """Connected as the RLS-bound runtime role."""

    database = Database(
        _settings(postgres_urls.application), protection=data_protection_for_tests()
    )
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


@pytest.fixture
def container_factory(app_db: Database) -> Callable[..., ApplicationContainer]:
    def build(**overrides: Any) -> ApplicationContainer:
        settings = overrides.pop("settings", None) or Settings(
            _env_file=None,  # type: ignore[call-arg]
            environment="test",
        )
        overrides.setdefault("object_storage", InMemoryObjectStorage())
        return ApplicationContainer(settings=settings, database=app_db, **overrides)

    return build


class TenantClient:
    """An HTTP client bound to one tenant, with one API key per role."""

    def __init__(self, client: httpx.AsyncClient, tenant_id: UUID, keys: dict[Role, str]) -> None:
        self.http = client
        self.tenant_id = tenant_id
        self.keys = keys

    def headers(self, role: Role = Role.RECRUITER, **extra: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.keys[role]}", **extra}

    async def request(
        self, method: str, url: str, *, role: Role = Role.RECRUITER, **kwargs: Any
    ) -> httpx.Response:
        headers = {**self.headers(role), **kwargs.pop("headers", {})}
        return await self.http.request(method, url, headers=headers, **kwargs)


@pytest.fixture
async def tenant_client(
    admin_db: Database,
    make_tenant: TenantFactory,
    container_factory: Callable[..., ApplicationContainer],
) -> AsyncIterator[TenantClient]:
    tenant = await make_tenant()
    keys: dict[Role, str] = {}
    async with admin_db.session() as session:
        for role in Role:
            _, keys[role] = await issue_api_key(session, tenant_id=tenant, role=role, label="t")
    app = create_app(container=container_factory())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield TenantClient(client, tenant, keys)


from tests.integration.world import world  # noqa: E402, F401 - shared fixture
