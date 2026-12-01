"""End to end, Phase B (Task 6.4): a partner candidate all the way to a stored interview report.

Three real services talk HTTP to each other:

- the Hiring Platform, served by uvicorn on a real port in this process, with its worker running
  in the background against the test database;
- the Outreach_Service, a subprocess on its own migrated database with its embedded worker and
  local Bolna, Resend and Google Calendar clients (``scripts/e2e/outreach_local.py``), which signs
  status events with the real downstream webhook client;
- the Interview Agent's real HTTP app with fake vendors, a subprocess
  (``ai-interview-agent_Service/scripts/e2e_fake_agent.py``) that also plays the meeting bot.

The flow is driven only through HTTP APIs, signed webhooks and review decisions:

1. Fake_Sources pushes a signed Naukri webhook; the recruiter approves the application (manual
   forwarding) and the Hiring Platform forwards it to the Outreach_Service.
2. The Outreach_Service pipeline runs (contact permission by ``upstream_attestation``); a reviewer
   approves whatever it routes to review, until the first call is placed.
3. A native Bolna completion (interested, offered slot 1) books the slot; the calendar event and
   the confirmation email follow, and a signed ``interview.scheduled`` event reaches the Hiring
   Platform's status-event route through the downstream subscription the launcher registered.
4. The Hiring Platform pulls the handoff, creates the interview, prepares the agent session a
   minute before the slot (a few minutes ahead), starts it at the slot, polls it to completion and
   stores the report, which the recruiter API returns.

The only reads outside the APIs are read-only: the Bolna execution id (the provider would know it
from its dashboard; the local Bolna client exposes none over HTTP) and timestamps for the timeline.
"""

import asyncio
import json
import math
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import psycopg
import pytest
import uvicorn
from sqlalchemy import select, text

from fake_sources.app import create_app as create_fake
from fake_sources.config import FakeSettings
from fake_sources.dataset import NAUKRI, Dataset
from fake_sources.scenarios import SCENARIOS
from fake_sources.state import FakeState
from hiring_platform.app import create_app
from hiring_platform.config import Settings
from hiring_platform.container import ApplicationContainer
from hiring_platform.cv.storage import InMemoryObjectStorage
from hiring_platform.domain.enums import Role
from hiring_platform.interviews.events import status_event_secret_name
from hiring_platform.persistence.api_keys import issue_api_key
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import OutreachStatusEvent
from hiring_platform.security.secrets import environment_variable_for
from hiring_platform.sourcing.factory import build_sources
from hiring_platform.workers.runtime import build_worker
from tests.e2e.conftest import FakeAgent, OutreachChain
from tests.factories import job_body

pytestmark = [pytest.mark.integration, pytest.mark.e2e]

ZONE = "Asia/Kolkata"
SLOT_AHEAD = timedelta(seconds=120)
NAUKRI_WEBHOOK_SECRET = "fake-naukri-webhook-secret"


class Timeline:
    def __init__(self) -> None:
        self.started = datetime.now(UTC)
        self.marks: list[tuple[datetime, str]] = []

    def mark(self, label: str, at: datetime | None = None) -> None:
        self.marks.append((at or datetime.now(UTC), label))

    def render(self) -> str:
        lines = []
        for at, label in sorted(self.marks):
            offset = (at - self.started).total_seconds()
            lines.append(f"  T+{offset:7.1f}s  {at.strftime('%H:%M:%S.%f')[:-3]}Z  {label}")
        return "\n".join(lines)


class Chain:
    def __init__(
        self,
        http: httpx.AsyncClient,
        outreach: httpx.AsyncClient,
        fake: FakeState,
        keys: dict[Role, str],
        chain: OutreachChain,
        agent: FakeAgent,
        app_db: Database,
        fake_app: Any,
    ) -> None:
        self.fake_app = fake_app
        self.http, self.outreach, self.fake, self.keys = http, outreach, fake, keys
        self.chain, self.agent, self.app_db = chain, agent, app_db
        self.tenant = chain.tenant_id
        self.timeline = Timeline()

    async def call(self, method: str, url: str, role: Role = Role.RECRUITER, **kw: Any) -> Any:
        headers = {"Authorization": f"Bearer {self.keys[role]}"}
        response = await self.http.request(method, url, headers=headers, **kw)
        assert response.status_code < 300, (url, response.status_code, response.text)
        return response.json()

    async def reviewer(self, method: str, url: str, **kw: Any) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self.chain.reviewer_token}"}
        return await self.outreach.request(method, url, headers=headers, **kw)


async def eventually[T](
    probe: Callable[[], Awaitable[T | None]], *, within: float, what: str, interval: float = 0.5
) -> T:
    deadline = asyncio.get_running_loop().time() + within
    while True:
        value = await probe()
        if value is not None:
            return value
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"timed out after {within:.0f}s waiting for {what}")
        await asyncio.sleep(interval)


@pytest.fixture
async def chain(
    fake_agent: FakeAgent,
    outreach_chain: OutreachChain,
    admin_db: Database,
    app_db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[Chain]:
    fake_agent.wait_ready()
    tenant = outreach_chain.tenant_id
    keys: dict[Role, str] = {}
    async with admin_db.session() as session:
        await session.execute(
            text("INSERT INTO tenants (id, name) VALUES (:id, 'e2e-chain') ON CONFLICT DO NOTHING"),
            {"id": tenant},
        )
        for role in (Role.ADMIN, Role.RECRUITER):
            _, keys[role] = await issue_api_key(
                session, tenant_id=tenant, role=role, label=f"e2e-chain-{role.value}"
            )
    # Both sides of every credential: the Outreach launcher got the other halves.
    for name, value in {
        "naukri-api-key": "fake-naukri-key",
        "linkedin-api-token": "fake-linkedin-token",
        f"webhook-naukri-{tenant}": NAUKRI_WEBHOOK_SECRET,
        "outreach-api-token": outreach_chain.upstream_token,
        "outreach-downstream-token": outreach_chain.downstream_token,
        status_event_secret_name(tenant): outreach_chain.status_secret,
        "interview-agent-api-key": fake_agent.api_key,
    }.items():
        monkeypatch.setenv(environment_variable_for(name), value)

    fake = create_fake(FakeSettings(dataset_size=0, seed=41))
    partner_http = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fake), base_url="http://fake"
    )
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        environment="test",
        log_level="WARNING",
        naukri_base_url="http://fake/naukri/v1",
        linkedin_base_url="http://fake/linkedin/v2",
        outreach_base_url=outreach_chain.base_url,
        provider_backoff_base_seconds=0,
        provider_backoff_cap_seconds=0,
        interview_agent_backend="injected",
        interview_agent_base_url=fake_agent.base_url,
        interview_prepare_lead_minutes=1,
        interview_status_poll_seconds=1,
        interview_report_poll_seconds=1,
        interview_retry_base_seconds=1,
        interview_retry_cap_seconds=5,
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
    worker = build_worker(container, owner="e2e-chain", only_tenants=frozenset({tenant}))
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(container=container),
            host="127.0.0.1",
            port=outreach_chain.hiring_platform_port,
            lifespan="off",
            log_level="warning",
        )
    )
    serving = asyncio.create_task(server.serve())
    while not server.started:
        assert not serving.done(), "the Hiring Platform server did not start"
        await asyncio.sleep(0.05)
    stop = asyncio.Event()
    working = asyncio.create_task(worker.run_forever(stop, 0.5))
    base = f"http://127.0.0.1:{outreach_chain.hiring_platform_port}"
    async with (
        httpx.AsyncClient(base_url=base, timeout=30) as http,
        httpx.AsyncClient(base_url=outreach_chain.base_url, timeout=30) as outreach,
    ):
        fake.state.fake.push_client = http
        yield Chain(http, outreach, fake.state.fake, keys, outreach_chain, fake_agent, app_db, fake)
    stop.set()
    await working
    server.should_exit = True
    await serving
    await container.close()
    await probe.close()


def outreach_rows(chain: OutreachChain, sql: str, **params: Any) -> list[tuple[Any, ...]]:
    """Read-only access to the Outreach_Service database."""

    with psycopg.connect(chain.dsn) as connection:
        connection.read_only = True
        return connection.execute(sql, {"tenant": chain.tenant_id, **params}).fetchall()


def near_slot() -> datetime:
    """A slot start on a whole minute, at least ``SLOT_AHEAD`` from now."""

    moment = datetime.now(UTC) + SLOT_AHEAD
    return datetime.fromtimestamp(math.ceil(moment.timestamp() / 60) * 60, UTC)


def bolna_completed(execution_id: str, slot_index: int) -> bytes:
    return json.dumps(
        {
            "id": execution_id,
            "status": "completed",
            "conversation_duration": 80,
            "transcript": "assistant: Which slot suits you? user: The first one, please.",
            "extracted_data": {
                "outreach": {
                    "outcome": {"objective": "interested"},
                    "selected_slot_index": {"objective": slot_index},
                    "ai_disclosed": {"objective": True},
                }
            },
        }
    ).encode()


async def approve_reviews(chain: Chain, record_id: str) -> list[str]:
    listed = await chain.reviewer(
        "GET",
        "/review-items",
        params=[("outreach_record_id", record_id), ("status", "open"), ("status", "claimed")],
    )
    assert listed.status_code == 200, listed.text
    reasons = []
    for item in listed.json()["items"]:
        if item["status"] == "open":
            claimed = await chain.reviewer("POST", f"/review-items/{item['review_item_id']}/claim")
            assert claimed.status_code == 200, claimed.text
        approved = await chain.reviewer(
            "POST",
            f"/review-items/{item['review_item_id']}/approve",
            json={"rationale": "checked by the e2e reviewer"},
        )
        assert approved.status_code == 200, approved.text
        reasons.append(item["reason"])
    return reasons


AGENT_LINE = re.compile(r"^(\S+) fake-agent (\w+)")


def agent_marks(agent: FakeAgent) -> list[tuple[datetime, str]]:
    marks = []
    for line in agent.log.read_text(encoding="utf-8", errors="replace").splitlines():
        found = AGENT_LINE.match(line)
        if found and found.group(2) != "listening":
            marks.append((datetime.fromisoformat(found.group(1)), f"agent: {found.group(2)}"))
    return marks


def outreach_marks(chain: OutreachChain, record_id: str) -> list[tuple[datetime, str]]:
    """Outreach_Service milestones from its own rows (read-only)."""

    queries = {
        "outreach: candidate materialized": (
            "SELECT min(created_at) FROM candidates WHERE tenant_id = %(tenant)s"
        ),
        "outreach: CV extraction run": (
            "SELECT min(generated_at) FROM extraction_runs WHERE tenant_id = %(tenant)s"
        ),
        "outreach: skill match result": (
            "SELECT min(generated_at) FROM skill_match_results WHERE tenant_id = %(tenant)s"
        ),
        "outreach: role summary": (
            "SELECT min(created_at) FROM role_summary_revisions WHERE tenant_id = %(tenant)s"
        ),
        "outreach: contact permission recorded": (
            "SELECT min(created_at) FROM consent_record_revisions WHERE tenant_id = %(tenant)s"
        ),
        "outreach: first call placed (local Bolna)": (
            "SELECT min(coalesce(started_at, scheduled_at)) FROM call_attempts"
            " WHERE tenant_id = %(tenant)s AND outreach_record_id = %(record)s"
        ),
        "outreach: Bolna callback received": (
            "SELECT min(received_at) FROM webhook_inbox"
            " WHERE tenant_id = %(tenant)s AND provider = 'bolna'"
        ),
        "outreach: call completed (callback projected)": (
            "SELECT min(completed_at) FROM call_attempts"
            " WHERE tenant_id = %(tenant)s AND outreach_record_id = %(record)s"
        ),
        "outreach: slot confirmed (first)": (
            "SELECT min(confirmed_at) FROM confirmed_slots WHERE tenant_id = %(tenant)s"
        ),
        "outreach: slot confirmed (reschedule)": (
            "SELECT max(confirmed_at) FROM confirmed_slots WHERE tenant_id = %(tenant)s"
            " HAVING count(*) > 1"
        ),
        "outreach: calendar event created (local Google)": (
            "SELECT min(created_at) FROM calendar_resources WHERE tenant_id = %(tenant)s"
        ),
        "outreach: confirmation email submitted (local Resend)": (
            "SELECT min(submitted_at) FROM deliveries WHERE tenant_id = %(tenant)s"
        ),
        "outreach: signed status webhook delivered (2xx)": (
            "SELECT min(delivered_at) FROM downstream_deliveries"
            " WHERE tenant_id = %(tenant)s AND event_type = 'interview.scheduled'"
        ),
        "outreach: second calendar event (reschedule)": (
            "SELECT max(created_at) FROM calendar_resources WHERE tenant_id = %(tenant)s"
            " HAVING count(*) > 1"
        ),
        "outreach: second confirmation email (reschedule)": (
            "SELECT max(submitted_at) FROM deliveries WHERE tenant_id = %(tenant)s"
            " HAVING count(*) > 1"
        ),
        "outreach: second signed status webhook delivered (reschedule)": (
            "SELECT max(delivered_at) FROM downstream_deliveries"
            " WHERE tenant_id = %(tenant)s AND event_type = 'interview.scheduled'"
            " HAVING count(*) > 1"
        ),
    }
    marks = []
    for label, sql in queries.items():
        try:
            rows = outreach_rows(chain, sql, record=record_id)
        except psycopg.Error as exc:  # a schema difference must not hide the result
            marks.append((datetime.now(UTC), f"{label}: unavailable ({type(exc).__name__})"))
            continue
        if rows and rows[0][0] is not None:
            marks.append((rows[0][0], label))
    return marks


async def test_partner_candidate_to_stored_interview_report(chain: Chain) -> None:
    timeline = chain.timeline
    tenant = chain.tenant

    # ----- 1. Hiring Platform: job, partner push, recruiter approval, forwarding -----
    # Offered slots: 1 (booked by the call) and 2 (one minute later, the reschedule target) are a
    # few minutes ahead; 3 is tomorrow.
    first_start = near_slot()
    second_start = first_start + timedelta(minutes=1)

    def offered(start: datetime) -> dict[str, Any]:
        local = start.astimezone(ZoneInfo(ZONE)).strftime("%Y-%m-%dT%H:%M")
        return {"local_start": local, "timezone_name": ZONE, "duration_minutes": 30}

    job = await chain.call(
        "POST",
        "/v1/jobs",
        role=Role.ADMIN,
        json=job_body(
            forwarding_mode="manual_approval",
            slots=[
                offered(first_start),
                offered(second_start),
                offered(first_start + timedelta(days=1)),
            ],
        ),
    )
    refs = {"refs": [{"provider": "naukri", "external_job_ref": "NKJOB-CHAIN"}]}
    await chain.call("PUT", f"/v1/jobs/{job['id']}/provider-refs", role=Role.ADMIN, json=refs)
    await chain.call("POST", f"/v1/jobs/{job['id']}/open", role=Role.ADMIN)
    timeline.mark(
        f"job opened; slot 1 {first_start.isoformat()}, slot 2 {second_start.isoformat()}"
    )

    person = SCENARIOS["happy_path"](41).dataset.ordered(NAUKRI)[0].person
    person = person.with_changes(resume_format="txt")
    chain.fake.dataset = Dataset()
    listing = chain.fake.dataset.add(NAUKRI, person, job_ref="NKJOB-CHAIN")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=chain.fake_app), base_url="http://fake"
    ) as fake_admin:
        pushed = await fake_admin.post(
            "/admin/push",
            json={
                "provider": "naukri",
                "target_url": f"{chain.http.base_url}/v1/tenants/{tenant}/sources/naukri/webhooks",
                "profile_ids": [listing.profile_id],
                "job_ref": "NKJOB-CHAIN",
            },
        )
    assert pushed.json()["status_code"] == 202, pushed.json()
    timeline.mark("partner webhook accepted (202)")

    async def application(status: str) -> dict[str, Any] | None:
        items = (await chain.call("GET", f"/v1/jobs/{job['id']}/applications"))["items"]
        matching = [a for a in items if a["status"] == status]
        return matching[0] if matching else None

    ready = await eventually(lambda: application("ready"), within=60, what="a ready application")
    timeline.mark("application ready (awaiting manual approval)")
    approved = await chain.call(
        "POST", "/v1/applications/approve", json={"application_ids": [ready["id"]]}
    )
    assert [a["id"] if isinstance(a, dict) else str(a) for a in approved["approved"]] == [
        ready["id"]
    ], approved
    timeline.mark("recruiter approved the application")
    forwarded = await eventually(
        lambda: application("forwarded"), within=60, what="the forward to Outreach"
    )
    record_id = forwarded["outreach_record_id"]
    assert record_id
    timeline.mark(f"forwarded; outreach record {record_id}")

    # ----- 2. Outreach_Service pipeline until the first call -----
    reviewed: list[str] = []

    async def placed_call() -> str | None:
        rows = outreach_rows(
            chain.chain,
            "SELECT bolna_execution_id FROM call_attempts WHERE tenant_id = %(tenant)s"
            " AND outreach_record_id = %(record)s AND bolna_execution_id IS NOT NULL",
            record=record_id,
        )
        if rows:
            return str(rows[0][0])
        reviewed.extend(await approve_reviews(chain, record_id))
        return None

    execution_id = await eventually(placed_call, within=180, what="the first call", interval=1)
    timeline.mark(f"first call placed: {execution_id}; reviews approved: {reviewed}")
    assert "consent_state_contradictory" not in reviewed  # upstream attestation, no consent review

    # ----- 3. Native Bolna completion: interested, offered slot 1 -----
    completed = await chain.outreach.post(
        f"/providers/bolna/{tenant}/webhooks",
        content=bolna_completed(execution_id, slot_index=1),
        headers={
            "x-bolna-webhook-token": chain.chain.bolna_token,
            "content-type": "application/json",
        },
    )
    assert completed.status_code == 202, completed.text
    timeline.mark("native Bolna completion accepted (202)")

    # ----- 4. Signed status event -> handoff -> interview -----
    async def interviews() -> list[dict[str, Any]]:
        listed = await chain.call("GET", f"/v1/jobs/{job['id']}/interviews")
        return list(listed["items"])

    async def interview_for(start: datetime) -> dict[str, Any] | None:
        return next(
            (
                i
                for i in await interviews()
                if datetime.fromisoformat(i["slot"]["starts_at"]) == start
            ),
            None,
        )

    booked = await eventually(
        lambda: interview_for(first_start), within=120, what="the interview", interval=1
    )
    timeline.mark(f"interview created for slot 1 ({booked['state']})")
    assert booked["outreach_record_id"] == record_id and booked["state"] == "scheduled"

    # ----- 4b. Reschedule: the candidate moves to slot 2 through the Outreach API -----
    moved = await chain.outreach.post(
        f"/outreach-records/{record_id}/slot-selection",
        json={"start_at": second_start.isoformat(), "duration_minutes": 30},
        headers={"Authorization": f"Bearer {chain.chain.upstream_token}"},
    )
    assert moved.status_code == 200 and moved.json()["confirmed"] is True, moved.text
    timeline.mark("slot 2 selected through Outreach slot-selection")
    created = await eventually(
        lambda: interview_for(second_start), within=120, what="the rescheduled interview"
    )
    timeline.mark(f"interview created for slot 2 ({created['state']})")
    superseded = await chain.call("GET", f"/v1/interviews/{booked['id']}")
    assert superseded["state"] == "superseded", superseded
    assert superseded["superseded_by"] == created["id"]
    slot_start = second_start

    # ----- 5. Scheduler: prepare at slot - 1 min, start at the slot, poll, report -----
    seen_states: list[str] = []

    async def finished() -> dict[str, Any] | None:
        detail = await chain.call("GET", f"/v1/interviews/{created['id']}")
        if not seen_states or seen_states[-1] != detail["state"]:
            seen_states.append(detail["state"])
            timeline.mark(f"recruiter API: interview {detail['state']}")
        return detail if detail["state"] in ("completed", "failed", "cancelled") else None

    wait = (slot_start - datetime.now(UTC)).total_seconds() + 120
    detail = await eventually(finished, within=max(wait, 120), what="a finished interview")

    # ----- 6. The recruiter sees the completed interview with the stored report -----
    assert detail["state"] == "completed", detail
    assert detail["has_report"] is True and detail["failure_code"] is None
    assert detail["meet_url"].startswith("https://meet.google.com/")
    assert detail["agent_session_id"] and detail["agent_bot_id"]
    report = detail["report"]
    assert report["session_id"] == detail["agent_session_id"]
    assert [s["dimension"] for s in report["scores"]] == ["Java", "Spring Boot"]
    assert report["transcript"]["answers"][0]["answer_text"]
    prepared_at = datetime.fromisoformat(detail["prepared_at"])
    started_at = datetime.fromisoformat(detail["start_requested_at"])
    assert prepared_at >= slot_start - timedelta(minutes=1)
    assert started_at >= slot_start

    # Each booking was one signed event, received once and processed; the handoff is pullable.
    async with chain.app_db.tenant_transaction(tenant) as session:
        events = (
            await session.scalars(
                select(OutreachStatusEvent)
                .where(OutreachStatusEvent.tenant_id == tenant)
                .order_by(OutreachStatusEvent.received_at)
            )
        ).all()
    scheduled = [e for e in events if e.event_type == "interview.scheduled"]
    assert len(scheduled) == 2, [(e.event_type, e.status) for e in events]
    assert {str(e.outreach_record_id) for e in scheduled} == {record_id}
    assert {e.status for e in scheduled} == {"processed"}
    handoff = await chain.outreach.get(
        f"/outreach-records/{record_id}/handoff",
        headers={"Authorization": f"Bearer {chain.chain.downstream_token}"},
    )
    assert handoff.status_code == 200, handoff.text
    assert handoff.json()["slot"]["confirmed_slot_id"] == detail["slot"]["confirmed_slot_id"]
    # The Outreach_Service side effects behind the bookings: a calendar event per confirmed slot,
    # confirmation emails submitted through the (local) Resend client, a 2xx delivery per event.
    [(calendars,)] = outreach_rows(
        chain.chain, "SELECT count(*) FROM calendar_resources WHERE tenant_id = %(tenant)s"
    )
    [(emails,)] = outreach_rows(
        chain.chain, "SELECT count(*) FROM deliveries WHERE tenant_id = %(tenant)s"
    )
    [(delivered,)] = outreach_rows(
        chain.chain,
        "SELECT count(*) FROM downstream_deliveries WHERE tenant_id = %(tenant)s"
        " AND event_type = 'interview.scheduled' AND delivered_at IS NOT NULL",
    )
    assert (calendars, delivered) == (2, 2) and emails >= 2, (calendars, emails, delivered)

    # ----- Timeline -----
    for event in events:
        timeline.mark(f"hp: {event.event_type} event received", event.received_at)
        if event.processed_at is not None:
            timeline.mark(f"hp: {event.event_type} event {event.status}", event.processed_at)
    for field in (
        "created_at",
        "prepared_at",
        "start_requested_at",
        "started_at",
        "agent_completed_at",
        "completed_at",
    ):
        if detail.get(field):
            timeline.mark(f"hp interview.{field}", datetime.fromisoformat(detail[field]))
    for at, label in outreach_marks(chain.chain, record_id) + agent_marks(chain.agent):
        timeline.mark(label, at)
    print("\nFull-chain timeline:\n" + timeline.render())
