"""Push intake: authenticate first, store raw records and commands atomically, de-duplicate events.
Also covers the database half of Property 11: a rejected request stores nothing."""

import json
import time
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import func, select

from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import OutboxCommand, RawSourceRecord, WebhookEvent
from hiring_platform.security.secrets import environment_variable_for
from hiring_platform.security.webhook_auth import signed_headers
from tests.factories import job_body
from tests.integration.conftest import TenantClient

pytestmark = pytest.mark.integration

SECRET = "tenant-naukri-webhook-secret"


@pytest.fixture
def webhook_secret(tenant_client: TenantClient, monkeypatch: pytest.MonkeyPatch) -> str:
    for provider in ("naukri", "linkedin"):
        name = f"webhook-{provider}-{tenant_client.tenant_id}"
        monkeypatch.setenv(environment_variable_for(name), SECRET)
    return SECRET


def naukri_event(event_id: str, job_ref: str | None, *profile_ids: str) -> bytes:
    profiles = [{"profileId": pid, "name": f"Person {pid}"} for pid in profile_ids]
    return json.dumps({"eventId": event_id, "jobRef": job_ref, "profiles": profiles}).encode()


async def post(
    client: TenantClient, body: bytes, *, secret: str = SECRET, provider: str = "naukri",
    tenant: UUID | None = None, headers: dict[str, str] | None = None,
) -> Any:  # fmt: skip
    url = f"/v1/tenants/{tenant or client.tenant_id}/sources/{provider}/webhooks"
    sent = headers if headers is not None else signed_headers(secret, int(time.time()), body)
    return await client.http.post(
        url, content=body, headers={**sent, "content-type": "application/json"}
    )


async def counts(db: Database, tenant: UUID) -> tuple[int, int, int]:
    async with db.tenant_transaction(tenant) as session:
        events = await session.scalar(select(func.count()).select_from(WebhookEvent))
        records = await session.scalar(select(func.count()).select_from(RawSourceRecord))
        commands = await session.scalar(select(func.count()).select_from(OutboxCommand))
    return int(events or 0), int(records or 0), int(commands or 0)


async def test_signed_push_is_stored_with_job_and_commands(
    tenant_client: TenantClient, app_db: Database, webhook_secret: str
) -> None:
    job = (await tenant_client.request("POST", "/v1/jobs", json=job_body())).json()
    await tenant_client.request(
        "PUT",
        f"/v1/jobs/{job['id']}/provider-refs",
        json={"refs": [{"provider": "naukri", "external_job_ref": "NKJOB-42"}]},
    )
    response = await post(tenant_client, naukri_event("evt-1", "NKJOB-42", "NK-1", "NK-2"))
    assert response.status_code == 202, response.json()
    assert response.json() == {"event_id": "evt-1", "accepted": 2}

    async with app_db.tenant_transaction(tenant_client.tenant_id) as session:
        records = (await session.scalars(select(RawSourceRecord))).all()
        commands = (await session.scalars(select(OutboxCommand))).all()
    assert {r.source_profile_id for r in records} == {"NK-1", "NK-2"}
    assert {str(r.job_id) for r in records} == {job["id"]}
    assert {r.received_via for r in records} == {"push"}
    assert {c.command_type for c in commands} == {"process_raw_record"}
    assert {c.payload["raw_record_id"] for c in commands} == {str(r.id) for r in records}


async def test_unmapped_job_ref_stores_record_without_job(
    tenant_client: TenantClient, app_db: Database, webhook_secret: str
) -> None:
    response = await post(tenant_client, naukri_event("evt-x", "UNKNOWN", "NK-9"))
    assert response.status_code == 202
    async with app_db.tenant_transaction(tenant_client.tenant_id) as session:
        record = (await session.scalars(select(RawSourceRecord))).one()
    assert record.job_id is None


async def test_repeated_event_is_acknowledged_once(
    tenant_client: TenantClient, app_db: Database, webhook_secret: str
) -> None:
    body = naukri_event("evt-dup", None, "NK-1")
    assert (await post(tenant_client, body)).status_code == 202
    again = await post(tenant_client, body)
    assert again.status_code == 200
    assert again.json() == {"event_id": "evt-dup", "duplicate": True}
    assert await counts(app_db, tenant_client.tenant_id) == (1, 1, 1)


@pytest.mark.parametrize(
    "case", ["wrong_secret", "no_headers", "stale", "tampered", "other_tenant"]
)
async def test_rejected_requests_store_nothing(
    tenant_client: TenantClient,
    app_db: Database,
    webhook_secret: str,
    case: str,
    make_tenant: Any,
) -> None:
    body = naukri_event("evt-r", None, "NK-1")
    tenant = None
    headers: dict[str, str] | None = None
    if case == "wrong_secret":
        headers = signed_headers("nope", int(time.time()), body)
    elif case == "no_headers":
        headers = {}
    elif case == "stale":
        headers = signed_headers(SECRET, int(time.time()) - 3600, body)
    elif case == "tampered":
        headers = signed_headers(SECRET, int(time.time()), body)
        body = body.replace(b"NK-1", b"NK-2")
    else:
        tenant = await make_tenant()  # no secret configured for this tenant
    response = await post(tenant_client, body, headers=headers, tenant=tenant)
    assert response.status_code == 401
    assert response.json()["code"] == "webhook_authentication_failed"
    assert await counts(app_db, tenant_client.tenant_id) == (0, 0, 0)


async def test_authenticated_but_malformed_body_is_400(
    tenant_client: TenantClient, app_db: Database, webhook_secret: str
) -> None:
    response = await post(tenant_client, b'{"profiles": "nope"}')
    assert response.status_code == 400
    assert response.json()["code"] == "webhook_payload_invalid"
    assert await counts(app_db, tenant_client.tenant_id) == (0, 0, 0)


async def test_linkedin_push(
    tenant_client: TenantClient, app_db: Database, webhook_secret: str
) -> None:
    body = json.dumps(
        {"id": "li-1", "type": "JOB_APPLICATION", "jobPostingUrn": None,
         "applicants": [{"id": "urn:li:person:abc", "firstName": "A", "lastName": "B"}]}
    ).encode()  # fmt: skip
    response = await post(tenant_client, body, provider="linkedin")
    assert response.status_code == 202
    async with app_db.tenant_transaction(tenant_client.tenant_id) as session:
        record = (await session.scalars(select(RawSourceRecord))).one()
    assert (record.provider, record.source_profile_id) == ("linkedin", "urn:li:person:abc")


async def test_oversized_body_is_413(tenant_client: TenantClient, webhook_secret: str) -> None:
    body = b"{" + b" " * (6 * 1024 * 1024) + b"}"
    assert (await post(tenant_client, body)).status_code == 413
