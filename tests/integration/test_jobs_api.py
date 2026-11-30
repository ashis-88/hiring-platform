from typing import Any

import pytest
from sqlalchemy import select

from hiring_platform.domain.enums import Role
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import AuditEvent
from tests.factories import future_local, job_body
from tests.integration.conftest import TenantClient

pytestmark = pytest.mark.integration


async def create(client: TenantClient, **overrides: Any) -> dict[str, Any]:
    response = await client.request("POST", "/v1/jobs", json=job_body(**overrides))
    assert response.status_code == 201, response.json()
    return response.json()  # type: ignore[no-any-return]


async def test_create_returns_draft_with_defaults(tenant_client: TenantClient) -> None:
    response = await tenant_client.request("POST", "/v1/jobs", json=job_body())
    assert response.status_code == 201
    job = response.json()
    assert response.headers["etag"] == '"1"'
    assert response.headers["location"] == f"/v1/jobs/{job['id']}"
    assert job["status"] == "draft"
    assert job["forwarding_mode"] == "manual_approval"
    assert job["allow_profile_snapshot_cv"] is False
    assert [s["requirement_id"] for s in job["required_skills"]] == ["java", "spring-boot"]
    assert len(job["slots"]) == 2
    assert (
        job["slots"][0]["starts_at_utc"].endswith("Z")
        or "+00:00" in job["slots"][0]["starts_at_utc"]
    )


async def test_operator_cannot_manage_jobs(tenant_client: TenantClient) -> None:
    response = await tenant_client.request("POST", "/v1/jobs", json=job_body(), role=Role.OPERATOR)
    assert response.status_code == 403


async def test_duplicate_requirement_ids_are_rejected(tenant_client: TenantClient) -> None:
    body = job_body(preferred_skills=[{"requirement_id": "java", "name": "Java again"}])
    response = await tenant_client.request("POST", "/v1/jobs", json=body)
    assert response.status_code == 422
    assert response.json()["errors"][0]["code"] == "duplicate_requirement_id"


async def test_bad_slot_reports_field_location(tenant_client: TenantClient) -> None:
    body = job_body(
        slots=[{"local_start": "2030-03-10T02:30", "timezone_name": "America/New_York",
                "duration_minutes": 30}]
    )  # fmt: skip
    response = await tenant_client.request("POST", "/v1/jobs", json=body)
    assert response.status_code == 422
    error = response.json()["errors"][0]
    assert error["code"] == "nonexistent_local_time"
    assert error["location"] == ["body", "slots", 0, "local_start"]


async def test_open_requires_required_skill_and_future_slot(tenant_client: TenantClient) -> None:
    job = await create(
        tenant_client,
        required_skills=[],
        slots=[{"local_start": "2020-01-01T10:00", "timezone_name": "Asia/Kolkata",
                "duration_minutes": 30}],
    )  # fmt: skip
    response = await tenant_client.request("POST", f"/v1/jobs/{job['id']}/open")
    assert response.status_code == 422
    codes = {e["code"] for e in response.json()["errors"]}
    assert codes == {"required_skills_empty", "no_future_slot"}


async def test_lifecycle_and_transitions(tenant_client: TenantClient, app_db: Database) -> None:
    job = await create(tenant_client)
    opened = await tenant_client.request("POST", f"/v1/jobs/{job['id']}/open")
    assert opened.status_code == 200
    assert opened.json()["status"] == "open"
    assert opened.json()["opened_at"] is not None

    again = await tenant_client.request("POST", f"/v1/jobs/{job['id']}/open")
    assert again.status_code == 409
    assert again.json()["code"] == "invalid_transition"

    closed = await tenant_client.request("POST", f"/v1/jobs/{job['id']}/close")
    assert closed.json()["status"] == "closed"

    reopen = await tenant_client.request("POST", f"/v1/jobs/{job['id']}/open")
    assert reopen.status_code == 409

    patch = await tenant_client.request(
        "PATCH", f"/v1/jobs/{job['id']}", json={"title": "x"}, headers={"If-Match": '"3"'}
    )
    assert patch.status_code == 409
    assert patch.json()["code"] == "job_closed"

    async with app_db.tenant_transaction(tenant_client.tenant_id) as session:
        actions = (
            await session.scalars(
                select(AuditEvent.action)
                .where(AuditEvent.subject_id == job["id"])
                .order_by(AuditEvent.sequence_number)
            )
        ).all()
    assert actions == ["job.created", "job.opened", "job.closed"]


async def test_update_requires_current_version(tenant_client: TenantClient) -> None:
    job = await create(tenant_client)
    url = f"/v1/jobs/{job['id']}"
    missing = await tenant_client.request("PATCH", url, json={"title": "New"})
    assert missing.status_code == 428

    stale = await tenant_client.request(
        "PATCH", url, json={"title": "New"}, headers={"If-Match": '"7"'}
    )
    assert stale.status_code == 412

    ok = await tenant_client.request(
        "PATCH",
        url,
        json={"title": "Staff Java Developer", "slots": [
            {"local_start": future_local(10), "timezone_name": "Asia/Kolkata",
             "duration_minutes": 60}
        ]},
        headers={"If-Match": '"1"'},
    )  # fmt: skip
    assert ok.status_code == 200, ok.json()
    assert ok.headers["etag"] == '"2"'
    assert ok.json()["title"] == "Staff Java Developer"
    assert len(ok.json()["slots"]) == 1
    assert ok.json()["required_skills"] == job["required_skills"]


async def test_open_job_cannot_lose_its_required_skills(tenant_client: TenantClient) -> None:
    job = await create(tenant_client)
    await tenant_client.request("POST", f"/v1/jobs/{job['id']}/open")
    response = await tenant_client.request(
        "PATCH",
        f"/v1/jobs/{job['id']}",
        json={"required_skills": []},
        headers={"If-Match": '"2"'},
    )
    assert response.status_code == 422
    assert response.json()["code"] == "job_not_openable"


async def test_provider_refs_are_unique_per_tenant(tenant_client: TenantClient) -> None:
    first = await create(tenant_client)
    second = await create(tenant_client)
    refs = {"refs": [{"provider": "naukri", "external_job_ref": "NKJOB-42"}]}
    ok = await tenant_client.request("PUT", f"/v1/jobs/{first['id']}/provider-refs", json=refs)
    assert ok.status_code == 200
    assert ok.json()["provider_refs"] == refs["refs"]
    clash = await tenant_client.request("PUT", f"/v1/jobs/{second['id']}/provider-refs", json=refs)
    assert clash.status_code == 409
    assert clash.json()["code"] == "provider_ref_in_use"


async def test_list_filters_by_status(tenant_client: TenantClient) -> None:
    job = await create(tenant_client)
    await create(tenant_client)
    await tenant_client.request("POST", f"/v1/jobs/{job['id']}/open")
    response = await tenant_client.request("GET", "/v1/jobs", params={"status": "open"})
    assert [item["id"] for item in response.json()["items"]] == [job["id"]]


async def test_unknown_job_is_404(tenant_client: TenantClient) -> None:
    response = await tenant_client.request("GET", "/v1/jobs/00000000-0000-4000-8000-000000000000")
    assert response.status_code == 404
