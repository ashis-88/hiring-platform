"""Forwarding to the Outreach_Service (Tasks 7.1, 7.2; Requirement 10)."""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import select, update

from hiring_platform.domain.actor import Actor
from hiring_platform.forwarding.client import OutreachResponse, OutreachTransportError
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import OutboxCommand, PlatformFlags
from tests.integration.test_applications import applications, open_job, push_scenario
from tests.integration.world import World
from tests.outreach_contract import outreach_errors

pytestmark = pytest.mark.integration


async def make_due(app_db: Database, tenant: UUID) -> None:
    async with app_db.tenant_transaction(tenant) as session:
        await session.execute(
            update(OutboxCommand)
            .where(OutboxCommand.status == "pending")
            .values(next_attempt_at=datetime.now(UTC) - timedelta(seconds=1))
        )


async def approve(world: World, ids: list[str]) -> dict[str, Any]:
    response = await world.client.request(
        "POST", "/v1/applications/approve", json={"application_ids": ids}
    )
    assert response.status_code == 200, response.json()
    return response.json()  # type: ignore[no-any-return]


async def ready_ids(world: World, job_id: str) -> list[str]:
    return [i["id"] for i in await applications(world, job_id, status="ready")]


async def test_manual_approval_forwards_valid_requests(world: World, app_db: Database) -> None:
    job = await open_job(world)
    await push_scenario(world, app_db, "happy_path")
    ids = await ready_ids(world, job["id"])
    await world.worker.drain()
    assert world.outreach.calls == []  # manual mode: nothing sent before approval

    result = await approve(world, ids)
    assert sorted(result["approved"]) == sorted(ids)
    await world.worker.drain()

    items = {i["id"]: i for i in await applications(world, job["id"])}
    assert {items[i]["status"] for i in ids} == {"forwarded"}
    assert all(items[i]["outreach_record_id"] for i in ids)
    assert world.outreach.records_created == len(ids)
    for key, body in world.outreach.calls:
        assert key.startswith("hp-app-") and key.endswith("-v1")
        assert outreach_errors(body) == []
        assert body["cv"]["media_type"] in {
            "application/pdf",
            "text/plain",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        }


async def test_approve_skips_applications_that_are_not_ready(
    world: World, app_db: Database
) -> None:
    job = await open_job(world)
    await push_scenario(world, app_db, "missing_email")
    [item] = await applications(world, job["id"])
    result = await approve(world, [item["id"], "00000000-0000-4000-8000-000000000000"])
    assert result["approved"] == []
    assert {s["reason"] for s in result["skipped"]} == {"status_incomplete", "not_found"}


async def test_snapshot_cv_is_sent_when_allowed(world: World, app_db: Database) -> None:
    await open_job(world, allow_profile_snapshot_cv=True, forwarding_mode="auto")
    await push_scenario(world, app_db, "missing_resume")
    await world.worker.drain()
    [(_, body)] = world.outreach.calls
    assert body["cv"]["filename"] == "profile-snapshot.txt"
    assert outreach_errors(body) == []


async def test_auto_mode_respects_daily_cap(world: World, app_db: Database) -> None:
    job = await open_job(world, forwarding_mode="auto", daily_forward_cap=2)
    loaded = await push_scenario(world, app_db, "happy_path")
    await world.worker.drain()
    statuses = [i["status"] for i in await applications(world, job["id"])]
    assert statuses.count("forwarded") == 2
    assert statuses.count("ready") == len(loaded["profiles"]) - 2


async def test_rejection_then_recruiter_retry(world: World, app_db: Database) -> None:
    job = await open_job(world)
    await push_scenario(world, app_db, "happy_path")
    [first, *_] = await ready_ids(world, job["id"])
    errors = [{"location": ["body", "cv"], "code": "x", "message": "m"}]
    world.outreach.scripted.append(
        OutreachResponse(422, {"code": "request_validation_failed", "errors": errors})
    )
    await approve(world, [first])
    await world.worker.drain()
    rejected = (await world.client.request("GET", f"/v1/applications/{first}")).json()
    assert rejected["status"] == "forward_rejected"
    assert rejected["last_forward_error"]["status_code"] == 422

    retried = await world.client.request("POST", f"/v1/applications/{first}/retry")
    assert retried.status_code == 200
    assert (retried.json()["status"], retried.json()["forward_version"]) == ("approved", 2)
    await world.worker.drain()
    done = (await world.client.request("GET", f"/v1/applications/{first}")).json()
    assert done["status"] == "forwarded"
    assert [key[-3:] for key, _ in world.outreach.calls] == ["-v1", "-v2"]


async def test_transient_failures_are_retried_with_identical_bytes(
    world: World, app_db: Database
) -> None:
    job = await open_job(world)
    await push_scenario(world, app_db, "happy_path")
    [first, *_] = await ready_ids(world, job["id"])
    world.outreach.scripted += [OutreachTransportError("timeout"), OutreachResponse(503, None)]
    await approve(world, [first])
    for _ in range(3):
        await world.worker.drain()
        await make_due(app_db, world.client.tenant_id)
    done = (await world.client.request("GET", f"/v1/applications/{first}")).json()
    assert done["status"] == "forwarded"
    bodies = [body for _, body in world.outreach.calls]
    assert len(bodies) == 3 and bodies[0] == bodies[1] == bodies[2]
    assert world.outreach.records_created == 1


async def test_persistent_outage_marks_forward_failed(world: World, app_db: Database) -> None:
    job = await open_job(world)
    await push_scenario(world, app_db, "happy_path")
    [first, *_] = await ready_ids(world, job["id"])
    world.outreach.scripted += [OutreachResponse(503, None)] * 5
    await approve(world, [first])
    for _ in range(6):
        await world.worker.drain()
        await make_due(app_db, world.client.tenant_id)
    failed = (await world.client.request("GET", f"/v1/applications/{first}")).json()
    assert failed["status"] == "forward_failed"
    assert "forward_failed" in [category for _, category, _ in world.notifier.sent]


async def test_auth_failure_pauses_forwarding_until_resumed(world: World, app_db: Database) -> None:
    job = await open_job(world)
    await push_scenario(world, app_db, "happy_path")
    first, second, *_ = await ready_ids(world, job["id"])
    world.outreach.scripted.append(OutreachResponse(401, {"code": "authentication_failed"}))
    await approve(world, [first, second])
    await world.worker.drain()
    async with app_db.tenant_transaction(world.client.tenant_id) as session:
        flags = (await session.scalars(select(PlatformFlags))).one()
    assert flags.forwarding_paused and flags.paused_reason == "outreach_auth_401"
    assert "forwarding_paused" in [c for _, c, _ in world.notifier.sent]
    assert world.outreach.records_created == 0

    await world.container.forwarding.resume(
        Actor(tenant_id=world.client.tenant_id, label="operator", correlation_id=UUID(int=1))
    )
    await make_due(app_db, world.client.tenant_id)
    await world.worker.drain()
    statuses = {i["id"]: i["status"] for i in await applications(world, job["id"])}
    assert statuses[first] == statuses[second] == "forwarded"
