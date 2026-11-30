from collections.abc import AsyncIterator
from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy import text

from hiring_platform.app import create_app
from hiring_platform.config import Settings
from hiring_platform.container import ApplicationContainer
from hiring_platform.domain.enums import Role
from hiring_platform.persistence.api_keys import DatabaseApiKeyStore, issue_api_key
from hiring_platform.persistence.database import Database
from hiring_platform.security.api_keys import ApiKeyAuthenticator, digest_api_key
from tests.integration.conftest import TenantFactory

pytestmark = pytest.mark.integration


async def test_resolves_key_through_definer_function(
    admin_db: Database, app_db: Database, make_tenant: TenantFactory
) -> None:
    tenant = await make_tenant()
    async with admin_db.session() as session:
        key_id, plaintext = await issue_api_key(
            session, tenant_id=tenant, role=Role.RECRUITER, label="test"
        )
    principal = await ApiKeyAuthenticator(DatabaseApiKeyStore(app_db)).authenticate(plaintext)
    assert principal is not None
    assert (principal.key_id, principal.tenant_id, principal.role) == (
        key_id,
        tenant,
        Role.RECRUITER,
    )


async def test_only_the_digest_is_stored(admin_db: Database, make_tenant: TenantFactory) -> None:
    tenant = await make_tenant()
    async with admin_db.session() as session:
        key_id, plaintext = await issue_api_key(
            session, tenant_id=tenant, role=Role.OPERATOR, label="test"
        )
    async with admin_db.session() as session:
        stored = await session.scalar(
            text("SELECT digest FROM api_keys WHERE id = :id"), {"id": key_id}
        )
    assert stored == digest_api_key(plaintext)
    assert plaintext not in stored


async def test_revoked_key_is_rejected(
    admin_db: Database, app_db: Database, make_tenant: TenantFactory
) -> None:
    tenant = await make_tenant()
    async with admin_db.session() as session:
        key_id, plaintext = await issue_api_key(
            session, tenant_id=tenant, role=Role.RECRUITER, label="test"
        )
        await session.execute(
            text("UPDATE api_keys SET revoked_at = :now WHERE id = :id"),
            {"now": datetime.now(UTC), "id": key_id},
        )
    assert await ApiKeyAuthenticator(DatabaseApiKeyStore(app_db)).authenticate(plaintext) is None


@pytest.fixture
async def api(postgres_urls: object, app_db: Database) -> AsyncIterator[httpx.AsyncClient]:
    settings = Settings(_env_file=None, environment="test")  # type: ignore[call-arg]
    container = ApplicationContainer(settings=settings, database=app_db)
    app = create_app(container=container)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


async def test_whoami_and_readiness_against_database(
    api: httpx.AsyncClient, admin_db: Database, make_tenant: TenantFactory
) -> None:
    tenant = await make_tenant()
    async with admin_db.session() as session:
        _, plaintext = await issue_api_key(session, tenant_id=tenant, role=Role.ADMIN, label="t")
    response = await api.get("/v1/whoami", headers={"Authorization": f"Bearer {plaintext}"})
    assert response.status_code == 200
    assert response.json()["tenant_id"] == str(tenant)
    ready = await api.get("/v1/health/ready")
    assert ready.status_code == 200, ready.json()
