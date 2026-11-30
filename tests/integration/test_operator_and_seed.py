"""Operator endpoints and the demo seed (Task 8.1, Requirements 13.1, 13.2)."""

from uuid import UUID

import pytest
from sqlalchemy import func, select, text

from fake_sources.state import FaultConfig
from hiring_platform.devtools import seed
from hiring_platform.domain.enums import Role
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import JobOpening, SourcingQuery
from tests.conftest import PostgresUrls
from tests.integration.helpers import NAUKRI, push
from tests.integration.test_sourcing_poller import add_query, open_job
from tests.integration.world import World

pytestmark = pytest.mark.integration


async def test_quarantine_is_operator_only_and_payload_opt_in(
    world: World, app_db: Database
) -> None:
    await push(app_db, world.client.tenant_id, NAUKRI, [{"profileId": "NK-X", "keySkills": 4}])
    await world.worker.drain()
    client = world.client
    assert (await client.request("GET", "/v1/operator/quarantine")).status_code == 403
    listed = await client.request("GET", "/v1/operator/quarantine", role=Role.OPERATOR)
    [item] = listed.json()["items"]
    assert item["payload"] is None and item["quarantine_reason"]
    full = await client.request(
        "GET", "/v1/operator/quarantine", role=Role.OPERATOR, params={"include_payload": "true"}
    )
    assert full.json()["items"][0]["payload"]["profileId"] == "NK-X"


async def test_provider_disable_and_enable(world: World) -> None:
    job_id = await open_job(world)
    await add_query(world, job_id)
    world.fake_state.faults = FaultConfig(auth_fail=True)
    await world.worker.tick()
    status = (await world.client.request("GET", "/v1/operator/status", role=Role.OPERATOR)).json()
    naukri = next(p for p in status["providers"] if p["provider"] == "naukri")
    assert (naukri["enabled"], naukri["disabled_reason"]) == (False, "auth_failed")

    enabled = await world.client.request(
        "POST", "/v1/operator/providers/naukri/enable", role=Role.OPERATOR
    )
    assert enabled.status_code == 200
    assert all(p["enabled"] for p in enabled.json()["providers"])
    dead = await world.client.request("GET", "/v1/operator/dead-letters", role=Role.OPERATOR)
    assert dead.status_code == 200


async def test_resume_forwarding_endpoint(world: World) -> None:
    resumed = await world.client.request(
        "POST", "/v1/operator/forwarding/resume", role=Role.OPERATOR
    )
    assert resumed.status_code == 200
    assert resumed.json()["forwarding_paused"] is False


async def test_seed_is_idempotent(
    postgres_urls: PostgresUrls, admin_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HIRING_PLATFORM_MIGRATION_DATABASE_URL", postgres_urls.admin)
    monkeypatch.setenv("HIRING_PLATFORM_DEMO_RECRUITER_KEY", "hp_seed-test-recruiter")
    monkeypatch.delenv("HIRING_PLATFORM_APP_PASSWORD", raising=False)
    assert await seed._main() == 0
    assert await seed._main() == 0
    async with admin_db.tenant_transaction(seed.DEMO_TENANT) as session:
        # The migrator is a superuser in tests and bypasses RLS, so filter explicitly.
        jobs = (
            await session.scalars(
                select(JobOpening).where(JobOpening.tenant_id == seed.DEMO_TENANT)
            )
        ).all()
        queries = await session.scalar(
            select(func.count())
            .select_from(SourcingQuery)
            .where(SourcingQuery.tenant_id == seed.DEMO_TENANT)
        )
    assert [(j.title, j.status) for j in jobs] == [(seed.DEMO_JOB_TITLE, "open")]
    assert queries == 2
    async with admin_db.session() as session:
        keys = await session.scalar(
            text("SELECT count(*) FROM api_keys WHERE tenant_id = :t"), {"t": seed.DEMO_TENANT}
        )
    assert keys == 2
    assert isinstance(seed.DEMO_TENANT, UUID)
