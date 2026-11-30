"""A Hiring Platform wired to an in-process Fake_Sources: adapters speak real HTTP to the fake over
an ASGI transport, storage is in memory, and the worker is scoped to one tenant."""

from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from fake_sources.app import create_app as create_fake
from fake_sources.config import FakeSettings
from fake_sources.state import FakeState
from hiring_platform.config import Settings
from hiring_platform.container import ApplicationContainer
from hiring_platform.cv.storage import InMemoryObjectStorage
from hiring_platform.forwarding.client import InMemoryOutreachClient
from hiring_platform.security.secrets import environment_variable_for
from hiring_platform.sourcing.factory import build_sources
from hiring_platform.workers.notifier import LogOperatorNotifier
from hiring_platform.workers.runtime import build_worker
from hiring_platform.workers.supervisor import Worker
from tests.integration.conftest import TenantClient


@dataclass
class World:
    fake: FastAPI
    container: ApplicationContainer
    worker: Worker
    storage: InMemoryObjectStorage
    notifier: LogOperatorNotifier
    client: TenantClient
    outreach: InMemoryOutreachClient

    @property
    def fake_state(self) -> FakeState:
        state: FakeState = self.fake.state.fake
        return state

    async def load_scenario(self, name: str) -> dict[str, Any]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.fake), base_url="http://fake"
        ) as client:
            response = await client.post(f"/admin/scenarios/{name}")
        response.raise_for_status()
        return response.json()  # type: ignore[no-any-return]


@pytest.fixture
async def world(
    tenant_client: TenantClient,
    container_factory: Callable[..., ApplicationContainer],
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[World]:
    monkeypatch.setenv(environment_variable_for("naukri-api-key"), "fake-naukri-key")
    monkeypatch.setenv(environment_variable_for("linkedin-api-token"), "fake-linkedin-token")
    fake = create_fake(FakeSettings(dataset_size=40, seed=5))
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=fake), base_url="http://fake")
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        environment="test",
        naukri_base_url="http://fake/naukri/v1",
        linkedin_base_url="http://fake/linkedin/v2",
        provider_max_attempts=3,
        provider_backoff_base_seconds=0,
        provider_backoff_cap_seconds=0,
    )
    storage = InMemoryObjectStorage()
    notifier = LogOperatorNotifier(environment="test")
    outreach = InMemoryOutreachClient()
    probe = container_factory(settings=settings)
    sources = build_sources(settings, probe.secrets, http)
    container = container_factory(
        settings=settings,
        source_adapters=sources,
        http_client=http,
        object_storage=storage,
        operator_notifier=notifier,
        outreach_client=outreach,
    )
    worker = build_worker(
        container, owner="world", only_tenants=frozenset({tenant_client.tenant_id})
    )
    yield World(fake, container, worker, storage, notifier, tenant_client, outreach)
    await http.aclose()
