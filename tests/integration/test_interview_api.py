"""Recruiter interview API (Requirement 6): auth, tenant isolation, filters, the stored report."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, update

from hiring_platform.domain.enums import Role
from hiring_platform.interviews.contracts import ScheduledHandoffV1
from hiring_platform.interviews.handoffs import apply_handoff
from hiring_platform.persistence.api_keys import issue_api_key
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import Application, Interview
from tests.integration.conftest import TenantClient, TenantFactory
from tests.integration.interviews_support import Seeded, handoff_document, seed_application

pytestmark = pytest.mark.integration

REPORT = {"summary": "Strong Java fundamentals", "score": 8}


async def schedule(db: Database, seeded: Seeded, *, days: int = 2) -> UUID:
    document = handoff_document(
        seeded.outreach_record_id,
        starts_at=(datetime.now(UTC) + timedelta(days=days)).replace(microsecond=0),
    )
    async with db.tenant_transaction(seeded.tenant_id) as session:
        application = await session.scalar(
            select(Application).where(Application.id == seeded.application_id)
        )
        assert application is not None
        outcome = await apply_handoff(
            session,
            tenant_id=seeded.tenant_id,
            application=application,
            handoff=ScheduledHandoffV1.model_validate(document),
            lead=timedelta(minutes=10),
            correlation_id=uuid4(),
            source_event_id=None,
        )
    assert outcome.interview_id is not None
    return outcome.interview_id


async def complete(db: Database, tenant_id: UUID, interview_id: UUID) -> None:
    async with db.tenant_transaction(tenant_id) as session:
        await session.execute(
            update(Interview)
            .where(Interview.id == interview_id)
            .values(state="completed", agent_session_id="s-1", report=REPORT,
                    completed_at=datetime.now(UTC), next_action_at=None)
        )  # fmt: skip


async def test_list_by_job_and_candidate_and_detail_with_report(
    tenant_client: TenantClient, app_db: Database
) -> None:
    seeded = await seed_application(app_db, tenant_client.tenant_id)
    interview_id = await schedule(app_db, seeded)

    by_job = await tenant_client.request("GET", f"/v1/jobs/{seeded.job_id}/interviews")
    assert by_job.status_code == 200, by_job.text
    [item] = by_job.json()["items"]
    assert item["id"] == str(interview_id) and item["state"] == "scheduled"
    assert item["candidate_name"] == "Asha Rao" and item["has_report"] is False
    assert "report" not in item and "handoff" not in item and "meet_url" not in item

    by_candidate = await tenant_client.request(
        "GET", f"/v1/candidates/{seeded.candidate_id}/interviews"
    )
    assert [i["id"] for i in by_candidate.json()["items"]] == [str(interview_id)]

    await complete(app_db, tenant_client.tenant_id, interview_id)
    detail = await tenant_client.request("GET", f"/v1/interviews/{interview_id}")
    assert detail.status_code == 200
    body = detail.json()
    assert body["state"] == "completed" and body["has_report"] is True
    assert body["report"] == REPORT
    assert body["role_title"] == "Java Developer"
    assert body["meet_url"] == "https://meet.example/abc-defg-hij"
    assert "asha@example.in" not in detail.text  # handoff contact details are never returned


async def test_state_filter(tenant_client: TenantClient, app_db: Database) -> None:
    seeded = await seed_application(app_db, tenant_client.tenant_id)
    await schedule(app_db, seeded)
    url = f"/v1/jobs/{seeded.job_id}/interviews"
    assert len((await tenant_client.request("GET", url + "?state=scheduled")).json()["items"]) == 1
    assert (await tenant_client.request("GET", url + "?state=completed")).json()["items"] == []
    assert (await tenant_client.request("GET", url + "?state=bogus")).status_code in (400, 422)


async def test_requires_recruiter_credentials(
    tenant_client: TenantClient, app_db: Database
) -> None:
    seeded = await seed_application(app_db, tenant_client.tenant_id)
    interview_id = await schedule(app_db, seeded)
    urls = [
        f"/v1/jobs/{seeded.job_id}/interviews",
        f"/v1/candidates/{seeded.candidate_id}/interviews",
        f"/v1/interviews/{interview_id}",
    ]
    for url in urls:
        assert (await tenant_client.http.get(url)).status_code == 401, url
        bad = {"Authorization": "Bearer not-a-key"}
        assert (await tenant_client.http.get(url, headers=bad)).status_code == 401, url
        operator = await tenant_client.request("GET", url, role=Role.OPERATOR)
        assert operator.status_code == 403, url
        admin = await tenant_client.request("GET", url, role=Role.ADMIN)
        assert admin.status_code == 200, url


async def test_other_tenants_interviews_are_invisible(
    tenant_client: TenantClient,
    app_db: Database,
    admin_db: Database,
    make_tenant: TenantFactory,
) -> None:
    seeded = await seed_application(app_db, tenant_client.tenant_id)
    interview_id = await schedule(app_db, seeded)

    other = await make_tenant()
    async with admin_db.session() as session:
        _, key = await issue_api_key(session, tenant_id=other, role=Role.RECRUITER, label="o")
    headers = {"Authorization": f"Bearer {key}"}
    for url in (
        f"/v1/interviews/{interview_id}",
        f"/v1/jobs/{seeded.job_id}/interviews",
        f"/v1/candidates/{seeded.candidate_id}/interviews",
    ):
        response = await tenant_client.http.get(url, headers=headers)
        assert response.status_code == 404, (url, response.text)


async def test_unknown_ids_are_404(tenant_client: TenantClient) -> None:
    for url in (
        f"/v1/interviews/{uuid4()}",
        f"/v1/jobs/{uuid4()}/interviews",
        f"/v1/candidates/{uuid4()}/interviews",
    ):
        assert (await tenant_client.request("GET", url)).status_code == 404, url
