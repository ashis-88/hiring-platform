"""Sourcing queries and the poller (Task 5.4, Requirement 3)."""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import func, select, update

from fake_sources.state import FaultConfig
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import (
    Application,
    AuditEvent,
    RawSourceRecord,
    SourceProviderSetting,
    SourcingRun,
)
from tests.factories import job_body
from tests.integration.world import World

pytestmark = pytest.mark.integration


async def open_job(world: World) -> str:
    client = world.client
    job = (await client.request("POST", "/v1/jobs", json=job_body())).json()
    assert (await client.request("POST", f"/v1/jobs/{job['id']}/open")).status_code == 200
    return str(job["id"])


async def add_query(world: World, job_id: str, **overrides: Any) -> dict[str, Any]:
    body = {"provider": "naukri", "keywords": ["java"], "locations": ["Bengaluru"], **overrides}
    response = await world.client.request("POST", f"/v1/jobs/{job_id}/sourcing-queries", json=body)
    assert response.status_code == 201, response.json()
    return response.json()  # type: ignore[no-any-return]


async def runs(world: World, job_id: str, query_id: str) -> list[dict[str, Any]]:
    response = await world.client.request(
        "GET", f"/v1/jobs/{job_id}/sourcing-queries/{query_id}/runs"
    )
    return response.json()["items"]  # type: ignore[no-any-return]


def expected_matches(world: World, provider: str = "naukri") -> int:
    from fake_sources.providers.search import filtered

    return len(
        filtered(
            world.fake_state.dataset.ordered(provider),
            keywords="java",
            locations="Bengaluru",
            min_years=None,
            max_years=None,
        )
    )


async def count(db: Database, tenant: UUID, model: type[Any]) -> int:
    async with db.tenant_transaction(tenant) as session:
        return int(await session.scalar(select(func.count()).select_from(model)) or 0)


async def test_scheduled_run_pulls_profiles_and_creates_applications(
    world: World, app_db: Database
) -> None:
    job_id = await open_job(world)
    query = await add_query(world, job_id)
    matches = expected_matches(world)
    assert matches > 0
    await world.worker.tick()
    await world.worker.drain()

    [run] = await runs(world, job_id, query["id"])
    assert (run["status"], run["trigger"], run["received"]) == ("completed", "scheduled", matches)
    tenant = world.client.tenant_id
    assert await count(app_db, tenant, RawSourceRecord) == matches
    assert await count(app_db, tenant, Application) == matches

    # The next run is not due yet, so another tick starts nothing.
    await world.worker.tick()
    assert len(await runs(world, job_id, query["id"])) == 1


async def test_result_cap_is_respected(world: World, app_db: Database) -> None:
    job_id = await open_job(world)
    query = await add_query(world, job_id, keywords=[], locations=[], result_cap=7)
    await world.worker.tick()
    [run] = await runs(world, job_id, query["id"])
    assert (run["status"], run["received"]) == ("completed", 7)


async def test_manual_run(world: World) -> None:
    job_id = await open_job(world)
    query = await add_query(world, job_id, provider="linkedin", keywords=[], locations=[])
    await world.worker.tick()
    requested = await world.client.request(
        "POST", f"/v1/jobs/{job_id}/sourcing-queries/{query['id']}/run"
    )
    assert requested.status_code == 202
    assert requested.json()["pending_trigger"] == "manual"
    await world.worker.tick()
    triggers = [r["trigger"] for r in await runs(world, job_id, query["id"])]
    assert sorted(triggers) == ["manual", "scheduled"]


async def test_auth_failure_disables_provider_and_stops_runs(
    world: World, app_db: Database
) -> None:
    job_id = await open_job(world)
    query = await add_query(world, job_id)
    world.fake_state.faults = FaultConfig(auth_fail=True)
    await world.worker.tick()
    [run] = await runs(world, job_id, query["id"])
    assert run["status"] == "provider_auth_failed"
    tenant = world.client.tenant_id
    async with app_db.tenant_transaction(tenant) as session:
        setting = (await session.scalars(select(SourceProviderSetting))).one()
        actions = (await session.scalars(select(AuditEvent.action))).all()
    assert setting.enabled is False
    assert "provider.disabled" in actions

    world.fake_state.faults = FaultConfig()
    await world.client.request("POST", f"/v1/jobs/{job_id}/sourcing-queries/{query['id']}/run")
    await world.worker.tick()
    assert len(await runs(world, job_id, query["id"])) == 1  # still disabled


async def test_rate_limit_burst_is_retried(world: World) -> None:
    job_id = await open_job(world)
    query = await add_query(world, job_id)
    world.fake_state.faults = FaultConfig(burst_429=2, retry_after_seconds=0)
    await world.worker.tick()
    [run] = await runs(world, job_id, query["id"])
    assert run["status"] == "completed"


async def test_persistent_outage_fails_the_run(world: World) -> None:
    job_id = await open_job(world)
    query = await add_query(world, job_id)
    world.fake_state.faults = FaultConfig(error_rate=1.0)
    await world.worker.tick()
    [run] = await runs(world, job_id, query["id"])
    assert (run["status"], run["error_code"]) == ("failed", "ProviderUnavailableError")


async def test_interrupted_run_resumes_from_its_cursor(world: World, app_db: Database) -> None:
    job_id = await open_job(world)
    query = await add_query(world, job_id, keywords=[], locations=[])
    from hiring_platform.sourcing.poller import SourcingPoller

    poller = SourcingPoller(app_db, world.container.sources)
    [claimed] = await poller.claim(world.client.tenant_id)
    # Store one page by hand, then "crash" before finishing.
    adapter = world.container.sources[claimed.provider]
    page = await adapter.search(claimed.spec, None)
    profiles = [(pid, await adapter.get_profile(pid)) for pid in page.profile_ids]
    await poller._store_page(claimed, page.next_cursor, profiles)
    async with app_db.tenant_transaction(world.client.tenant_id) as session:
        await session.execute(
            update(SourcingRun).values(updated_at=datetime.now(UTC) - timedelta(hours=1))
        )

    await world.worker.tick()
    [run] = await runs(world, job_id, query["id"])
    total = len(world.fake_state.dataset.listings["naukri"])
    assert run["status"] == "completed"
    assert run["received"] == total
    assert await count(app_db, world.client.tenant_id, RawSourceRecord) == total


async def test_closed_job_is_not_sourced(world: World) -> None:
    job_id = await open_job(world)
    query = await add_query(world, job_id)
    await world.client.request("POST", f"/v1/jobs/{job_id}/close")
    await world.worker.tick()
    assert await runs(world, job_id, query["id"]) == []
    response = await world.client.request(
        "POST", f"/v1/jobs/{job_id}/sourcing-queries/{query['id']}/run"
    )
    assert response.status_code == 409
