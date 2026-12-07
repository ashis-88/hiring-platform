import asyncio
import time
from collections.abc import Iterator
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from hiring_platform.app import create_app
from hiring_platform.config import Settings
from hiring_platform.container import ApplicationContainer
from hiring_platform.cv.storage import InMemoryObjectStorage
from hiring_platform.domain.enums import Role
from hiring_platform.persistence.database import Database
from hiring_platform.security.api_keys import InMemoryApiKeyStore, generate_api_key

TENANT = UUID("11111111-1111-4111-8111-111111111111")


class UnavailableDatabase(Database):
    async def probe(self) -> None:
        raise ConnectionError("no database in unit tests")


class HangingDatabase(Database):
    async def probe(self) -> None:
        await asyncio.sleep(60)


class ReadyDatabase(Database):
    async def probe(self) -> None:
        return None


@pytest.fixture
def keys() -> InMemoryApiKeyStore:
    return InMemoryApiKeyStore()


def build_client(keys: InMemoryApiKeyStore, database_class: type[Database]) -> TestClient:
    settings = Settings(_env_file=None, readiness_timeout_seconds=0.2)  # type: ignore[call-arg]
    container = ApplicationContainer(
        settings=settings,
        database=database_class(settings),
        api_key_store=keys,
        object_storage=InMemoryObjectStorage(),
    )
    return TestClient(create_app(container=container))


@pytest.fixture
def client(keys: InMemoryApiKeyStore) -> Iterator[TestClient]:
    with build_client(keys, ReadyDatabase) as test_client:
        yield test_client


def issue(keys: InMemoryApiKeyStore, role: Role) -> tuple[str, UUID]:
    key, key_id = generate_api_key(), uuid4()
    keys.add(key, key_id=key_id, tenant_id=TENANT, role=role)
    return key, key_id


def test_live(client: TestClient) -> None:
    response = client.get("/v1/health/live")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    UUID(response.headers["x-correlation-id"])


def test_ready_reports_ok(client: TestClient) -> None:
    response = client.get("/v1/health/ready")
    assert response.status_code == 200
    assert response.json()["checks"] == {
        "database": "ok",
        "secret_provider": "ok",
        "data_protection": "ok",
        "object_storage": "ok",
    }


def test_ready_reports_unavailable_without_detail(keys: InMemoryApiKeyStore) -> None:
    with build_client(keys, UnavailableDatabase) as test_client:
        response = test_client.get("/v1/health/ready")
    assert response.status_code == 503
    assert response.json() == {
        "status": "unavailable",
        "checks": {
            "database": "unavailable",
            "secret_provider": "ok",
            "data_protection": "ok",
            "object_storage": "ok",
        },
    }


def test_ready_does_not_hang_on_a_stalled_database(keys: InMemoryApiKeyStore) -> None:
    started = time.monotonic()
    with build_client(keys, HangingDatabase) as test_client:
        response = test_client.get("/v1/health/ready")
    assert response.status_code == 503
    assert time.monotonic() - started < 5


def test_correlation_id_is_echoed(client: TestClient) -> None:
    supplied = str(uuid4())
    response = client.get("/v1/health/live", headers={"X-Correlation-ID": supplied})
    assert response.headers["x-correlation-id"] == supplied


def test_malformed_correlation_id_is_replaced(client: TestClient) -> None:
    response = client.get("/v1/health/live", headers={"X-Correlation-ID": "not-a-uuid"})
    UUID(response.headers["x-correlation-id"])


@pytest.mark.parametrize(
    "authorization",
    [
        None,
        "",
        "Bearer",
        "Basic abc",
        "Bearer not-a-key",
        "Bearer hp_unknown",
        "Bearer " + "x" * 300,
    ],
)
def test_whoami_rejects_missing_or_invalid_keys(
    client: TestClient, authorization: str | None
) -> None:
    headers = {"Authorization": authorization} if authorization is not None else {}
    response = client.get("/v1/whoami", headers=headers)
    assert response.status_code == 401
    body = response.json()
    assert body["code"] == "unauthenticated"
    assert response.headers["www-authenticate"] == "Bearer"
    assert body["correlation_id"] == response.headers["x-correlation-id"]


def test_whoami_returns_principal(client: TestClient, keys: InMemoryApiKeyStore) -> None:
    key, key_id = issue(keys, Role.RECRUITER)
    response = client.get("/v1/whoami", headers={"Authorization": f"Bearer {key}"})
    assert response.status_code == 200
    assert response.json() == {"key_id": str(key_id), "tenant_id": str(TENANT), "role": "recruiter"}


def test_revoked_key_is_rejected(client: TestClient, keys: InMemoryApiKeyStore) -> None:
    key, _ = issue(keys, Role.OPERATOR)
    keys.revoke(key)
    response = client.get("/v1/whoami", headers={"Authorization": f"Bearer {key}"})
    assert response.status_code == 401


def test_unknown_route_uses_envelope(client: TestClient) -> None:
    response = client.get("/v1/nope")
    assert response.status_code == 404
    assert response.json()["code"] == "not_found"


def test_interview_orchestration_routes_are_registered(client: TestClient) -> None:
    paths = client.app.openapi()["paths"]  # type: ignore[attr-defined]
    expected = {
        "/v1/tenants/{tenant_id}/outreach/status-events": {"post"},
        "/v1/jobs/{job_id}/interviews": {"get"},
        "/v1/candidates/{candidate_id}/interviews": {"get"},
        "/v1/interviews/{interview_id}": {"get"},
    }
    for path, methods in expected.items():
        assert set(paths.get(path, {})) == methods, path


def test_interview_routes_require_a_key(client: TestClient) -> None:
    assert client.get(f"/v1/interviews/{uuid4()}").status_code == 401
    unsigned = client.post(f"/v1/tenants/{TENANT}/outreach/status-events", content=b"{}")
    assert unsigned.status_code == 401
