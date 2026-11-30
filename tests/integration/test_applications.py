"""Application evaluation end to end through Fake_Sources (Tasks 6.1, 6.2)."""

from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import update

from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import JobSlot
from tests.factories import job_body
from tests.integration.helpers import NAUKRI, push
from tests.integration.world import World

pytestmark = pytest.mark.integration


async def open_job(world: World, **overrides: Any) -> dict[str, Any]:
    client = world.client
    job = (await client.request("POST", "/v1/jobs", json=job_body(**overrides))).json()
    refs = {"refs": [{"provider": "naukri", "external_job_ref": "JOB"},
                     {"provider": "linkedin", "external_job_ref": "urn:JOB"}]}  # fmt: skip
    await client.request("PUT", f"/v1/jobs/{job['id']}/provider-refs", json=refs)
    opened = await client.request("POST", f"/v1/jobs/{job['id']}/open")
    assert opened.status_code == 200, opened.json()
    return opened.json()  # type: ignore[no-any-return]


async def push_scenario(world: World, app_db: Database, name: str) -> dict[str, Any]:
    from fake_sources.providers import linkedin, naukri

    loaded = await world.load_scenario(name)
    for item in loaded["profiles"]:
        listing = world.fake_state.dataset.get(item["provider"], item["profile_id"])
        assert listing is not None
        is_naukri = item["provider"] == NAUKRI
        render = naukri.render_profile if is_naukri else linkedin.render_profile
        await push(
            app_db,
            world.client.tenant_id,
            item["provider"],
            [render(listing, "http://fake")],
            job_ref="JOB" if is_naukri else "urn:JOB",
        )
    await world.worker.drain()
    return loaded


async def applications(world: World, job_id: str, **params: str) -> list[dict[str, Any]]:
    response = await world.client.request("GET", f"/v1/jobs/{job_id}/applications", params=params)
    assert response.status_code == 200
    return response.json()["items"]  # type: ignore[no-any-return]


async def test_happy_path_becomes_ready(world: World, app_db: Database) -> None:
    job = await open_job(world)
    loaded = await push_scenario(world, app_db, "happy_path")
    items = await applications(world, job["id"])
    assert len(items) == len(loaded["profiles"])
    assert {i["status"] for i in items} == {"ready"}, [i["missing_items"] for i in items]
    assert all(i["match_result"]["passed"] for i in items)


@pytest.mark.parametrize(
    ("scenario", "missing"),
    [("missing_email", ["email"]), ("missing_phone", ["phone"]), ("missing_resume", ["cv"])],
)
async def test_missing_data_is_incomplete(
    world: World, app_db: Database, scenario: str, missing: list[str]
) -> None:
    job = await open_job(world)
    await push_scenario(world, app_db, scenario)
    [item] = await applications(world, job["id"])
    assert (item["status"], item["missing_items"]) == ("incomplete", missing)


async def test_profile_snapshot_satisfies_cv_when_allowed(world: World, app_db: Database) -> None:
    job = await open_job(world, allow_profile_snapshot_cv=True)
    await push_scenario(world, app_db, "missing_resume")
    [item] = await applications(world, job["id"])
    assert item["status"] == "ready"


async def test_rejected_cv_leaves_application_incomplete(world: World, app_db: Database) -> None:
    job = await open_job(world)
    await push_scenario(world, app_db, "disguised_resume")
    [item] = await applications(world, job["id"])
    assert item["missing_items"] == ["cv"]


async def test_exclusion_override_and_reevaluation(world: World, app_db: Database) -> None:
    job = await open_job(world, match_filter={"min_years": "20"})
    await push_scenario(world, app_db, "missing_email")
    [item] = await applications(world, job["id"])
    assert item["status"] == "excluded"
    failing = [r["rule"] for r in item["match_result"]["rules"] if not r["passed"]]
    assert failing == ["min_experience"]

    short = await world.client.request(
        "POST", f"/v1/applications/{item['id']}/override-match", json={"reason": "no"}
    )
    assert short.status_code == 422
    overridden = await world.client.request(
        "POST",
        f"/v1/applications/{item['id']}/override-match",
        json={"reason": "Strong referral from the hiring manager"},
    )
    assert overridden.status_code == 200
    body = overridden.json()
    assert body["status"] == "incomplete"  # passes the filter now, still has no email
    assert body["match_override"]["reason"].startswith("Strong referral")

    again = await world.client.request(
        "POST", f"/v1/applications/{item['id']}/override-match", json={"reason": "again please"}
    )
    assert again.status_code == 409


async def test_job_change_reevaluates_applications(world: World, app_db: Database) -> None:
    job = await open_job(world)
    await push_scenario(world, app_db, "happy_path")
    assert {i["status"] for i in await applications(world, job["id"])} == {"ready"}
    patched = await world.client.request(
        "PATCH",
        f"/v1/jobs/{job['id']}",
        json={"match_filter": {"locations": ["Mysuru"]}},
        headers={"If-Match": f'"{job["version"]}"'},
    )
    assert patched.status_code == 200, patched.json()
    assert {i["status"] for i in await applications(world, job["id"])} == {"excluded"}
    assert await applications(world, job["id"], status="ready") == []


async def test_expired_slots_make_applications_incomplete(world: World, app_db: Database) -> None:
    job = await open_job(world)
    await push_scenario(world, app_db, "happy_path")
    async with app_db.tenant_transaction(world.client.tenant_id) as session:
        await session.execute(
            update(JobSlot).values(starts_at_utc=JobSlot.starts_at_utc - timedelta(days=400))
        )
    await world.worker.tick()
    items = await applications(world, job["id"])
    assert {tuple(i["missing_items"]) for i in items} == {("future_slot",)}


async def test_attach_existing_candidate(world: World, app_db: Database) -> None:
    first = await open_job(world)
    await push_scenario(world, app_db, "happy_path")
    [candidate] = (await applications(world, first["id"]))[:1]
    second = (await world.client.request("POST", "/v1/jobs", json=job_body())).json()
    closed = await world.client.request(
        "POST", f"/v1/jobs/{second['id']}/applications",
        json={"candidate_id": candidate["candidate_id"]},
    )  # fmt: skip
    assert closed.status_code == 409  # draft job
    await world.client.request("POST", f"/v1/jobs/{second['id']}/open")
    attached = await world.client.request(
        "POST", f"/v1/jobs/{second['id']}/applications",
        json={"candidate_id": candidate["candidate_id"]},
    )  # fmt: skip
    assert attached.status_code == 201
    assert attached.json()["status"] == "ready"
    repeat = await world.client.request(
        "POST", f"/v1/jobs/{second['id']}/applications",
        json={"candidate_id": candidate["candidate_id"]},
    )  # fmt: skip
    assert repeat.json()["id"] == attached.json()["id"]
