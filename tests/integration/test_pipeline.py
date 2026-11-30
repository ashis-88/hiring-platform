"""Raw record to candidate and application (Task 5.2, Requirements 2.4, 3.8, 4.6, 4.7, 5.6, 6)."""

from collections.abc import Callable
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import func, select

from hiring_platform.container import ApplicationContainer
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import (
    Application,
    Candidate,
    CandidateContact,
    CandidateDuplicateFlag,
    CandidateSourceProfile,
    OutboxCommand,
    RawSourceRecord,
)
from hiring_platform.workers.runtime import build_worker
from hiring_platform.workers.supervisor import Worker
from tests.factories import job_body
from tests.integration.conftest import TenantClient
from tests.integration.helpers import LINKEDIN, NAUKRI, people, push, render

pytestmark = pytest.mark.integration


@pytest.fixture
def worker(
    container_factory: Callable[..., ApplicationContainer], tenant_client: TenantClient
) -> Worker:
    return build_worker(
        container_factory(),
        owner="test-worker",
        only_tenants=frozenset({tenant_client.tenant_id}),
    )


async def open_job(client: TenantClient, ref: str = "NKJOB-1", **overrides: Any) -> str:
    job = (await client.request("POST", "/v1/jobs", json=job_body(**overrides))).json()
    await client.request(
        "PUT",
        f"/v1/jobs/{job['id']}/provider-refs",
        json={"refs": [{"provider": "naukri", "external_job_ref": ref},
                       {"provider": "linkedin", "external_job_ref": f"urn:{ref}"}]},
    )  # fmt: skip
    opened = await client.request("POST", f"/v1/jobs/{job['id']}/open")
    assert opened.status_code == 200, opened.json()
    return str(job["id"])


async def scalar_count(db: Database, tenant: UUID, model: type[Any], *where: Any) -> int:
    async with db.tenant_transaction(tenant) as session:
        value = await session.scalar(select(func.count()).select_from(model).where(*where))
    return int(value or 0)


async def test_pushed_profiles_become_candidates_and_applications(
    tenant_client: TenantClient, app_db: Database, worker: Worker
) -> None:
    tenant = tenant_client.tenant_id
    job_id = await open_job(tenant_client)
    a, b = people(1, 2)
    await push(app_db, tenant, NAUKRI, [render(NAUKRI, a), render(NAUKRI, b)], job_ref="NKJOB-1")
    await worker.drain()

    assert await scalar_count(app_db, tenant, Candidate) == 2
    assert await scalar_count(app_db, tenant, Application, Application.job_id == UUID(job_id)) == 2
    assert (
        await scalar_count(app_db, tenant, RawSourceRecord, RawSourceRecord.status == "processed")
        == 2
    )
    assert await scalar_count(
        app_db, tenant, OutboxCommand, OutboxCommand.command_type == "fetch_cv"
    ) == sum(1 for p in (a, b) if p.resume_format)

    response = await tenant_client.request("GET", "/v1/candidates", params={"q": a.last_name})
    match = next(i for i in response.json()["items"] if i["full_name"] == a.full_name)
    detail = (await tenant_client.request("GET", f"/v1/candidates/{match['id']}")).json()
    assert detail["location"] == "Bengaluru"
    assert detail["total_experience_years"] == "5.00"
    assert {c["kind"] for c in detail["contacts"]} == {"email", "phone"}
    assert all(a.email not in c["masked_value"] for c in detail["contacts"])
    assert detail["field_provenance"]["full_name"] == "naukri"


async def test_unmapped_push_creates_candidate_without_application(
    tenant_client: TenantClient, app_db: Database, worker: Worker
) -> None:
    tenant = tenant_client.tenant_id
    await open_job(tenant_client)
    [person] = people(2, 1)
    await push(app_db, tenant, NAUKRI, [render(NAUKRI, person)], job_ref="SOMETHING-ELSE")
    await worker.drain()
    assert await scalar_count(app_db, tenant, Candidate) == 1
    assert await scalar_count(app_db, tenant, Application) == 0


async def test_closed_job_gets_no_application(
    tenant_client: TenantClient, app_db: Database, worker: Worker
) -> None:
    tenant = tenant_client.tenant_id
    job_id = await open_job(tenant_client)
    await tenant_client.request("POST", f"/v1/jobs/{job_id}/close")
    [person] = people(3, 1)
    await push(app_db, tenant, NAUKRI, [render(NAUKRI, person)], job_ref="NKJOB-1")
    await worker.drain()
    assert await scalar_count(app_db, tenant, Application) == 0


async def test_same_person_on_both_partners_is_one_candidate(
    tenant_client: TenantClient, app_db: Database, worker: Worker
) -> None:
    tenant = tenant_client.tenant_id
    await open_job(tenant_client)
    [person] = people(4, 1)
    await push(app_db, tenant, NAUKRI, [render(NAUKRI, person)], job_ref="NKJOB-1")
    await push(app_db, tenant, LINKEDIN, [render(LINKEDIN, person)], job_ref="urn:NKJOB-1")
    await worker.drain()
    assert await scalar_count(app_db, tenant, Candidate) == 1
    assert await scalar_count(app_db, tenant, CandidateSourceProfile) == 2
    assert await scalar_count(app_db, tenant, CandidateContact) == 2
    assert await scalar_count(app_db, tenant, Application) == 1


async def test_repeated_profile_is_idempotent(
    tenant_client: TenantClient, app_db: Database, worker: Worker
) -> None:
    tenant = tenant_client.tenant_id
    await open_job(tenant_client)
    [person] = people(5, 1)
    for _ in range(3):
        await push(app_db, tenant, NAUKRI, [render(NAUKRI, person)], job_ref="NKJOB-1")
    await worker.drain()
    assert await scalar_count(app_db, tenant, Candidate) == 1
    assert await scalar_count(app_db, tenant, Application) == 1
    assert (
        await scalar_count(app_db, tenant, OutboxCommand, OutboxCommand.command_type == "fetch_cv")
        <= 1
    )


async def test_conflicting_contacts_flag_then_merge(
    tenant_client: TenantClient, app_db: Database, worker: Worker
) -> None:
    tenant = tenant_client.tenant_id
    await open_job(tenant_client)
    first, second, third = people(6, 3)
    conflicted = third.with_changes(email=first.email, mobile=second.mobile)
    await push(app_db, tenant, NAUKRI, [render(NAUKRI, first)])
    await push(app_db, tenant, LINKEDIN, [render(LINKEDIN, second)])
    await worker.drain()
    await push(app_db, tenant, NAUKRI, [render(NAUKRI, conflicted)], job_ref="NKJOB-1")
    await worker.drain()

    assert await scalar_count(app_db, tenant, Candidate) == 3
    flags = (await tenant_client.request("GET", "/v1/duplicate-flags")).json()["items"]
    assert len(flags) == 2
    assert {f["reason"] for f in flags} == {"conflicting_contacts"}

    flag = flags[0]
    newcomer = flag["candidate_b"]
    merge = await tenant_client.request(
        "POST",
        f"/v1/duplicate-flags/{flag['id']}/resolve",
        json={"resolution": "merge", "surviving_candidate_id": flag["candidate_a"]},
    )
    assert merge.status_code == 200, merge.json()
    assert merge.json()["status"] == "merged"

    async with app_db.tenant_transaction(tenant) as session:
        absorbed = await session.scalar(select(Candidate).where(Candidate.id == UUID(newcomer)))
        apps = (await session.scalars(select(Application))).all()
        open_flags = await session.scalar(
            select(func.count())
            .select_from(CandidateDuplicateFlag)
            .where(CandidateDuplicateFlag.status == "open")
        )
    assert absorbed is not None and str(absorbed.merged_into) == flag["candidate_a"]
    assert [str(a.candidate_id) for a in apps] == [flag["candidate_a"]]
    assert open_flags == 0  # the other flag named the absorbed candidate

    again = await tenant_client.request(
        "POST", f"/v1/duplicate-flags/{flag['id']}/resolve", json={"resolution": "distinct"}
    )
    assert again.status_code == 409


async def test_malformed_payload_is_quarantined(
    tenant_client: TenantClient, app_db: Database, worker: Worker
) -> None:
    tenant = tenant_client.tenant_id
    await open_job(tenant_client)
    await push(
        app_db,
        tenant,
        NAUKRI,
        [{"profileId": "NK-BROKEN", "totalExperience": "lots", "keySkills": 42}],
        job_ref="NKJOB-1",
    )
    await worker.drain()
    async with app_db.tenant_transaction(tenant) as session:
        record = (await session.scalars(select(RawSourceRecord))).one()
    assert record.status == "quarantined"
    assert record.quarantine_reason is not None
    assert record.quarantine_reason.startswith(("missing_field:", "invalid_type:"))
    assert await scalar_count(app_db, tenant, Candidate) == 0
