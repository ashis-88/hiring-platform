"""End to end: Fake_Sources partners -> Hiring Platform -> a real Outreach_Service (Task 8.2).

The Hiring Platform runs in-process against the test database, talks HTTP to an in-process
Fake_Sources, and forwards over real HTTP to an Outreach_Service subprocess on its own migrated
database. Assertions read both sides: application status here, intake attempts and outreach
records there.
"""

import json
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import httpx
import psycopg
import pytest
from sqlalchemy import select, text

from fake_sources.app import create_app as create_fake
from fake_sources.config import FakeSettings
from fake_sources.dataset import Listing
from fake_sources.providers import naukri as fake_naukri
from fake_sources.scenarios import SCENARIOS
from fake_sources.state import FakeState
from hiring_platform.app import create_app
from hiring_platform.config import Settings
from hiring_platform.container import ApplicationContainer
from hiring_platform.cv.storage import InMemoryObjectStorage
from hiring_platform.domain.enums import Role
from hiring_platform.forwarding.builder import request_object_key
from hiring_platform.forwarding.service import idempotency_key
from hiring_platform.persistence.api_keys import issue_api_key
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import Application, RawSourceRecord
from hiring_platform.protection.objects import read_object
from hiring_platform.protection.session import committed_cipher
from hiring_platform.security.secrets import environment_variable_for
from hiring_platform.sourcing.factory import build_sources
from hiring_platform.workers.runtime import build_worker
from hiring_platform.workers.supervisor import Worker
from tests.e2e.conftest import Outreach
from tests.factories import job_body

pytestmark = [pytest.mark.integration, pytest.mark.e2e]


class Stack:
    def __init__(
        self,
        api: httpx.AsyncClient,
        worker: Worker,
        fake: FakeState,
        key: str,
        tenant: UUID,
        container: ApplicationContainer,
        fake_app: Any,
    ) -> None:
        self.api, self.worker, self.fake, self.key = api, worker, fake, key
        self.tenant, self.container, self.fake_app = tenant, container, fake_app

    async def call(self, method: str, url: str, **kwargs: Any) -> Any:
        response = await self.api.request(
            method, url, headers={"Authorization": f"Bearer {self.key}"}, **kwargs
        )
        assert response.status_code < 300, (url, response.status_code, response.text)
        return response.json()

    async def settle(self, rounds: int = 3) -> None:
        for _ in range(rounds):
            await self.worker.tick()
            await self.worker.drain()


@pytest.fixture
async def stack(
    outreach: Outreach, admin_db: Database, app_db: Database, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Stack]:
    tenant = outreach.tenant_id
    async with admin_db.session() as session:
        await session.execute(
            text("INSERT INTO tenants (id, name) VALUES (:id, 'e2e') ON CONFLICT DO NOTHING"),
            {"id": tenant},
        )
        _, key = await issue_api_key(session, tenant_id=tenant, role=Role.ADMIN, label="e2e")
    for name, value in {
        "naukri-api-key": "fake-naukri-key",
        "linkedin-api-token": "fake-linkedin-token",
        "outreach-api-token": outreach.token,
        f"webhook-naukri-{tenant}": "fake-naukri-webhook-secret",
    }.items():
        monkeypatch.setenv(environment_variable_for(name), value)

    fake = create_fake(FakeSettings(dataset_size=0, seed=99))
    partner_http = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fake), base_url="http://fake"
    )
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        environment="test",
        naukri_base_url="http://fake/naukri/v1",
        linkedin_base_url="http://fake/linkedin/v2",
        outreach_base_url=outreach.base_url,
        provider_backoff_base_seconds=0,
        provider_backoff_cap_seconds=0,
    )
    storage = InMemoryObjectStorage()
    probe = ApplicationContainer(settings=settings, database=app_db, object_storage=storage)
    container = ApplicationContainer(
        settings=settings,
        database=app_db,
        object_storage=storage,
        http_client=partner_http,
        source_adapters=build_sources(settings, probe.secrets, partner_http),
    )
    worker = build_worker(container, owner="e2e", only_tenants=frozenset({tenant}))
    api = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(container=container)), base_url="http://hp"
    )
    yield Stack(api, worker, fake.state.fake, key, tenant, container, fake)
    await api.aclose()
    await partner_http.aclose()


def outreach_rows(outreach: Outreach, sql: str) -> list[tuple[Any, ...]]:
    with psycopg.connect(outreach.dsn) as connection:
        return connection.execute(sql, {"tenant": outreach.tenant_id}).fetchall()


async def test_partners_to_outreach(stack: Stack, outreach: Outreach, app_db: Database) -> None:
    # The job: auto forwarding, partner refs for pushes, one sourcing query per partner.
    job = await stack.call("POST", "/v1/jobs", json=job_body(forwarding_mode="auto"))
    refs = {"refs": [{"provider": "naukri", "external_job_ref": "NKJOB-E2E"}]}
    await stack.call("PUT", f"/v1/jobs/{job['id']}/provider-refs", json=refs)
    await stack.call("POST", f"/v1/jobs/{job['id']}/open")
    for provider in ("naukri", "linkedin"):
        await stack.call(
            "POST",
            f"/v1/jobs/{job['id']}/sourcing-queries",
            json={"provider": provider, "keywords": ["java"], "locations": ["Bengaluru"]},
        )

    # Pull: the happy-path scenario behind a 429 burst.
    scenario = SCENARIOS["rate_limit_burst"](7)
    stack.fake.dataset, stack.fake.faults = scenario.dataset, scenario.faults
    stack.fake.faults = stack.fake.faults.model_copy(update={"retry_after_seconds": 0})
    await stack.settle()

    applications = (await stack.call("GET", f"/v1/jobs/{job['id']}/applications"))["items"]
    assert len(applications) == len(scenario.expectations) == 5
    assert {a["status"] for a in applications} == {"forwarded"}, [
        (a["status"], a["missing_items"], a["last_forward_error"]) for a in applications
    ]

    accepted = outreach_rows(
        outreach,
        "SELECT idempotency_key, status, outreach_record_id FROM intake_attempts "
        "WHERE tenant_id = %(tenant)s",
    )
    assert sorted(k for k, _, _ in accepted) == sorted(
        idempotency_key(UUID(a["id"]), 1) for a in applications
    )
    assert {status for _, status, _ in accepted} == {"accepted"}
    assert {str(r) for _, _, r in accepted} == {a["outreach_record_id"] for a in applications}
    [(records,)] = outreach_rows(
        outreach, "SELECT count(*) FROM outreach_records WHERE tenant_id = %(tenant)s"
    )
    assert records == 5

    # Resending the stored bytes under the same key is replayed, not duplicated.
    first = applications[0]
    # The stored request is sealed (V2 task 12); open it to resend the exact bytes.
    cipher = await committed_cipher(app_db, stack.tenant)
    body = await read_object(
        stack.container.storage, cipher, request_object_key(stack.tenant, UUID(first["id"]), 1)
    )
    replay = await stack.container.outreach.submit(
        body, idempotency_key=idempotency_key(UUID(first["id"]), 1), correlation_id=UUID(int=7)
    )
    assert replay.status_code == 201
    assert replay.body is not None
    assert replay.body["outreach_record_id"] == first["outreach_record_id"]
    [(records,)] = outreach_rows(
        outreach, "SELECT count(*) FROM outreach_records WHERE tenant_id = %(tenant)s"
    )
    assert records == 5

    # Correlation: raw record -> application -> forwarding attempt share one ID.
    async with app_db.tenant_transaction(stack.tenant) as session:
        pairs = (
            await session.execute(
                select(RawSourceRecord.correlation_id, Application.correlation_id)
                .join(Application, Application.job_id == RawSourceRecord.job_id)
                .where(Application.id == UUID(first["id"]))
            )
        ).all()
    assert any(raw == app for raw, app in pairs)

    # Push: a profile with no email waits as incomplete; a malformed one is quarantined.
    negative = SCENARIOS["missing_email"](8).dataset.ordered("naukri")[0]
    # Scenario generators number people from 1, so give this profile its own partner ID.
    unseen = {**fake_naukri.render_profile(negative, "http://fake"), "profileId": "NK-NEW-1"}
    broken = {"profileId": "NK-BROKEN", "totalExperience": "lots"}
    for payload in (unseen, broken):
        listing = Listing("naukri", payload["profileId"], negative.person, raw_override=payload)
        stack.fake.dataset.listings["naukri"][listing.profile_id] = listing
    # Deliver through Fake_Sources' signed push into the real webhook route.
    stack.fake.push_client = stack.api
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=stack.fake_app), base_url="http://fake"
    ) as fake_admin:
        pushed = await fake_admin.post(
            "/admin/push",
            json={
                "provider": "naukri",
                "target_url": f"http://hp/v1/tenants/{stack.tenant}/sources/naukri/webhooks",
                "profile_ids": ["NK-NEW-1", "NK-BROKEN"],
                "job_ref": "NKJOB-E2E",
            },
        )
    assert pushed.json()["status_code"] == 202, pushed.json()
    await stack.settle(rounds=2)
    forwarded_ids = {a["id"] for a in applications}
    [incomplete] = [
        a
        for a in (await stack.call("GET", f"/v1/jobs/{job['id']}/applications"))["items"]
        if a["id"] not in forwarded_ids
    ]
    assert (incomplete["status"], incomplete["missing_items"]) == ("incomplete", ["email"])
    quarantine = (await stack.call("GET", "/v1/operator/quarantine"))["items"]
    assert [q["source_profile_id"] for q in quarantine] == ["NK-BROKEN"]
    [(records,)] = outreach_rows(
        outreach, "SELECT count(*) FROM outreach_records WHERE tenant_id = %(tenant)s"
    )
    assert records == 5
    assert json.loads(body)["contract_version"] == "outreach-request-v1"
