from typing import Annotated
from uuid import UUID, uuid4

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient

from hiring_platform.api.dependencies import require_role
from hiring_platform.app import create_app
from hiring_platform.config import Settings
from hiring_platform.container import ApplicationContainer
from hiring_platform.domain.enums import Role
from hiring_platform.security.api_keys import InMemoryApiKeyStore, Principal, generate_api_key

TENANT = UUID("22222222-2222-4222-8222-222222222222")


@pytest.fixture
def setup() -> tuple[TestClient, dict[Role, str]]:
    keys = InMemoryApiKeyStore()
    issued: dict[Role, str] = {}
    for role in Role:
        issued[role] = generate_api_key()
        keys.add(issued[role], key_id=uuid4(), tenant_id=TENANT, role=role)
    container = ApplicationContainer(
        settings=Settings(_env_file=None),  # type: ignore[call-arg]
        api_key_store=keys,
    )
    app = create_app(container=container)

    @app.get("/operator-only")
    async def operator_only(
        principal: Annotated[Principal, Depends(require_role(Role.OPERATOR))],
    ) -> dict[str, str]:
        return {"role": principal.role.value}

    return TestClient(app), issued


@pytest.mark.parametrize(
    ("role", "status"), [(Role.OPERATOR, 200), (Role.ADMIN, 200), (Role.RECRUITER, 403)]
)
def test_role_guard(setup: tuple[TestClient, dict[Role, str]], role: Role, status: int) -> None:
    client, issued = setup
    response = client.get("/operator-only", headers={"Authorization": f"Bearer {issued[role]}"})
    assert response.status_code == status
    if status == 403:
        assert response.json()["code"] == "forbidden"
