"""Outreach_Service status events: the receiver (Requirement 1, Properties 1 and 2) and the
``process_outreach_event`` handler (Requirements 2-4, Properties 3 and 4)."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import update

from hiring_platform.container import ApplicationContainer
from hiring_platform.domain.enums import InterviewState
from hiring_platform.forwarding.client import InMemoryOutreachClient
from hiring_platform.interviews.events import status_event_secret_name
from hiring_platform.interviews.handoff_client import HandoffResponse, InMemoryOutreachHandoffClient
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import Interview
from hiring_platform.security.secrets import environment_variable_for
from hiring_platform.workers.runtime import build_worker
from hiring_platform.workers.supervisor import Worker
from tests.integration.conftest import TenantClient, TenantFactory
from tests.integration.interviews_support import (
    STATUS_SECRET,
    Seeded,
    commands,
    handoff_document,
    interviews,
    iso_signed_headers,
    make_commands_due,
    post_status_event,
    seed_application,
    status_event_body,
    status_events,
)

pytestmark = pytest.mark.integration


@dataclass
class Flow:
    client: TenantClient
    seeded: Seeded
    handoffs: InMemoryOutreachHandoffClient
    worker: Worker
    db: Database

    async def send(self, body: bytes) -> Any:
        response = await post_status_event(self.client.http, self.client.tenant_id, body)
        assert response.status_code == 202, response.text
        return response.json()

    async def scheduled(self, document: dict[str, Any]) -> None:
        self.handoffs.handoffs[self.seeded.outreach_record_id] = document
        await self.send(status_event_body(self.seeded.outreach_record_id))
        await self.worker.drain()


@pytest.fixture
def status_secret(tenant_client: TenantClient, monkeypatch: pytest.MonkeyPatch) -> str:
    name = status_event_secret_name(tenant_client.tenant_id)
    monkeypatch.setenv(environment_variable_for(name), STATUS_SECRET)
    return STATUS_SECRET


@pytest.fixture
async def flow(
    tenant_client: TenantClient,
    app_db: Database,
    status_secret: str,
    container_factory: Callable[..., ApplicationContainer],
) -> Flow:
    seeded = await seed_application(app_db, tenant_client.tenant_id)
    handoffs = InMemoryOutreachHandoffClient()
    container = container_factory(
        outreach_handoff_client=handoffs, outreach_client=InMemoryOutreachClient()
    )
    worker = build_worker(
        container, owner="events-test", only_tenants=frozenset({tenant_client.tenant_id})
    )
    return Flow(tenant_client, seeded, handoffs, worker, app_db)


# ----- receiver -----


async def test_signed_event_with_iso_timestamp_is_stored_with_its_command(
    tenant_client: TenantClient, app_db: Database, status_secret: str
) -> None:
    record, event_id = uuid4(), uuid4()
    body = status_event_body(record, event_id=event_id)
    response = await post_status_event(tenant_client.http, tenant_client.tenant_id, body)
    assert response.status_code == 202
    assert response.json() == {"event_id": str(event_id), "accepted": True}

    [event] = await status_events(app_db, tenant_client.tenant_id)
    assert (event.event_id, event.status, event.outreach_record_id) == (
        event_id, "received", record
    )  # fmt: skip
    assert event.processed_at is None and len(event.body_sha256) == 64
    [command] = await commands(app_db, tenant_client.tenant_id)
    assert command.command_type == "process_outreach_event"
    assert command.payload == {"event_id": str(event_id)}
    assert command.idempotency_key == f"process_outreach_event:{event_id}"


async def test_duplicate_event_id_is_200_and_changes_nothing(
    tenant_client: TenantClient, app_db: Database, status_secret: str
) -> None:
    body = status_event_body(uuid4())
    first = await post_status_event(tenant_client.http, tenant_client.tenant_id, body)
    again = await post_status_event(tenant_client.http, tenant_client.tenant_id, body)
    assert (first.status_code, again.status_code) == (202, 200)
    assert again.json()["duplicate"] is True
    assert len(await status_events(app_db, tenant_client.tenant_id)) == 1
    assert len(await commands(app_db, tenant_client.tenant_id)) == 1


@pytest.mark.parametrize("case", ["stale", "future", "wrong_secret", "tampered", "no_headers",
                                  "unix_timestamp", "unknown_tenant_secret"])  # fmt: skip
async def test_unauthenticated_events_are_401_and_store_nothing(
    tenant_client: TenantClient,
    app_db: Database,
    status_secret: str,
    make_tenant: TenantFactory,
    case: str,
) -> None:
    body = status_event_body(uuid4())
    tenant = tenant_client.tenant_id
    now = datetime.now(UTC)
    headers: dict[str, str]
    if case == "stale":
        headers = iso_signed_headers(body, sent_at=now - timedelta(minutes=10))
    elif case == "future":
        headers = iso_signed_headers(body, sent_at=now + timedelta(minutes=10))
    elif case == "wrong_secret":
        headers = iso_signed_headers(body, secret="not-the-secret")
    elif case == "tampered":
        headers = iso_signed_headers(body)
        body = body.replace(b"interview.scheduled", b"interview.unscheduled")
    elif case == "no_headers":
        headers = {"content-type": "application/json"}
    elif case == "unix_timestamp":
        headers = iso_signed_headers(body)
        headers["x-webhook-timestamp"] = str(int(now.timestamp()))
    else:
        tenant = await make_tenant()  # no signing secret configured for this tenant
        headers = iso_signed_headers(body)
    response = await post_status_event(tenant_client.http, tenant, body, headers=headers)
    assert response.status_code == 401
    assert response.json()["code"] == "webhook_authentication_failed"
    assert await status_events(app_db, tenant_client.tenant_id) == []
    assert await commands(app_db, tenant_client.tenant_id) == []


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b'{"schema_version": "downstream-status-v1"}',
        status_event_body(uuid4()).replace(b"downstream-status-v1", b"downstream-status-v2"),
        status_event_body(uuid4()).replace(b'"event_type"', b'"extra":1,"event_type"'),
        status_event_body(uuid4()).replace(b'"event_type":"interview.scheduled"',
                                           b'"event_type":"Bad Type"'),
    ],
)  # fmt: skip
async def test_authenticated_invalid_body_is_400(
    tenant_client: TenantClient, app_db: Database, status_secret: str, body: bytes
) -> None:
    response = await post_status_event(tenant_client.http, tenant_client.tenant_id, body)
    assert response.status_code == 400
    assert response.json()["code"] == "status_event_invalid"
    assert await status_events(app_db, tenant_client.tenant_id) == []


# ----- processing -----


async def test_scheduled_event_creates_interview_from_handoff(flow: Flow) -> None:
    document = handoff_document(flow.seeded.outreach_record_id)
    await flow.scheduled(document)

    [created] = await interviews(flow.db, flow.client.tenant_id)
    assert created.state == InterviewState.SCHEDULED.value
    assert created.application_id == flow.seeded.application_id
    assert created.job_id == flow.seeded.job_id
    assert created.candidate_id == flow.seeded.candidate_id
    assert str(created.confirmed_slot_id) == document["slot"]["confirmed_slot_id"]
    assert created.meet_url == document["meet_url"]
    assert created.next_action_at == created.starts_at - timedelta(minutes=10)
    [event] = await status_events(flow.db, flow.client.tenant_id)
    assert (event.status, event.application_id) == ("processed", flow.seeded.application_id)
    assert flow.handoffs.calls == [flow.seeded.outreach_record_id]


async def test_handoff_403_retries_then_succeeds(flow: Flow) -> None:
    await flow.send(status_event_body(flow.seeded.outreach_record_id))
    await flow.worker.drain()  # no handoff stored: the in-memory client answers 403
    assert await interviews(flow.db, flow.client.tenant_id) == []
    [command] = await commands(flow.db, flow.client.tenant_id)
    assert (command.status, command.attempts) == ("pending", 1)
    assert "handoff_refused_403" in (command.last_error or "")
    [event] = await status_events(flow.db, flow.client.tenant_id)
    assert event.status == "received"

    flow.handoffs.handoffs[flow.seeded.outreach_record_id] = handoff_document(
        flow.seeded.outreach_record_id
    )
    await make_commands_due(flow.db, flow.client.tenant_id)
    await flow.worker.drain()
    assert len(await interviews(flow.db, flow.client.tenant_id)) == 1
    [command] = await commands(flow.db, flow.client.tenant_id)
    assert command.status == "completed"


async def test_invalid_handoff_dead_letters_without_an_interview(flow: Flow) -> None:
    flow.handoffs.scripted.append(HandoffResponse(200, {"unexpected": True}))
    await flow.send(status_event_body(flow.seeded.outreach_record_id))
    await flow.worker.drain()
    assert await interviews(flow.db, flow.client.tenant_id) == []
    process = [c for c in await commands(flow.db, flow.client.tenant_id)
               if c.command_type == "process_outreach_event"]  # fmt: skip
    assert [c.status for c in process] == ["dead_lettered"]


async def test_reschedule_with_new_event_and_slot_supersedes(flow: Flow) -> None:
    """Requirement 4 / Property 4: a second ``interview.scheduled`` for the same outreach record,
    with a new event id and a new confirmed slot, replaces the pending interview."""

    first_doc = handoff_document(flow.seeded.outreach_record_id)
    await flow.scheduled(first_doc)
    later = datetime.now(UTC).replace(microsecond=0) + timedelta(days=3)
    second_doc = handoff_document(flow.seeded.outreach_record_id, starts_at=later)
    await flow.scheduled(second_doc)

    first, second = await interviews(flow.db, flow.client.tenant_id)
    assert first.state == InterviewState.SUPERSEDED.value
    assert first.superseded_by == second.id and first.next_action_at is None
    assert second.state == InterviewState.SCHEDULED.value
    assert str(second.confirmed_slot_id) == second_doc["slot"]["confirmed_slot_id"]
    assert second.starts_at == later
    events = await status_events(flow.db, flow.client.tenant_id)
    assert [e.status for e in events] == ["processed", "processed"]
    assert len({e.event_id for e in events}) == 2


async def test_repeated_scheduled_event_for_same_slot_changes_nothing(flow: Flow) -> None:
    document = handoff_document(flow.seeded.outreach_record_id)
    await flow.scheduled(document)
    await flow.scheduled(document)  # new event id, same confirmed slot
    [only] = await interviews(flow.db, flow.client.tenant_id)
    assert only.state == InterviewState.SCHEDULED.value and only.version == 1


async def test_reschedule_of_a_running_interview_is_refused(flow: Flow) -> None:
    await flow.scheduled(handoff_document(flow.seeded.outreach_record_id))
    [current] = await interviews(flow.db, flow.client.tenant_id)
    async with flow.db.tenant_transaction(flow.client.tenant_id) as session:
        await session.execute(
            update(Interview)
            .where(Interview.id == current.id)
            .values(state="in_progress", agent_session_id="s-1")
        )
    await flow.scheduled(handoff_document(flow.seeded.outreach_record_id))
    [still] = await interviews(flow.db, flow.client.tenant_id)
    assert still.id == current.id and still.state == "in_progress"
    notices = [c for c in await commands(flow.db, flow.client.tenant_id)
               if c.command_type == "notify_operator"]  # fmt: skip
    assert any(
        c.payload.get("category") == "interview_reschedule_while_running" for c in notices
    ), [c.payload for c in notices]


async def test_unscheduled_cancels_a_not_started_interview(flow: Flow) -> None:
    await flow.scheduled(handoff_document(flow.seeded.outreach_record_id))
    await flow.send(
        status_event_body(
            flow.seeded.outreach_record_id,
            event_type="interview.unscheduled",
            interview_status="cancelled",
        )
    )
    await flow.worker.drain()
    [cancelled] = await interviews(flow.db, flow.client.tenant_id)
    assert cancelled.state == InterviewState.CANCELLED.value
    assert cancelled.cancelled_at is not None and cancelled.next_action_at is None
    assert [e.status for e in await status_events(flow.db, flow.client.tenant_id)] == [
        "processed",
        "processed",
    ]


async def test_unmatched_outreach_record_is_marked_and_notified(flow: Flow) -> None:
    stranger = uuid4()
    flow.handoffs.handoffs[stranger] = handoff_document(stranger)
    await flow.send(status_event_body(stranger))
    await flow.worker.drain()
    assert await interviews(flow.db, flow.client.tenant_id) == []
    [event] = await status_events(flow.db, flow.client.tenant_id)
    assert (event.status, event.application_id) == ("unmatched", None)
    notices = [c for c in await commands(flow.db, flow.client.tenant_id)
               if c.command_type == "notify_operator"]  # fmt: skip
    assert [c.payload.get("category") for c in notices] == ["outreach_event_unmatched"]


async def test_other_event_types_are_ignored(flow: Flow) -> None:
    await flow.send(
        status_event_body(
            flow.seeded.outreach_record_id,
            event_type="interview.awaiting_human_review",
            interview_status="awaiting_human_review",
        )
    )
    await flow.worker.drain()
    [event] = await status_events(flow.db, flow.client.tenant_id)
    assert event.status == "ignored"
    assert flow.handoffs.calls == []
