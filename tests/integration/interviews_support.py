"""Shared helpers for the interview-orchestration integration tests: a forwarded Application
seeded directly, signed Outreach_Service status events, and handoff documents."""

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
from sqlalchemy import select, text, update

from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import Interview, OutboxCommand, OutreachStatusEvent
from hiring_platform.security.webhook_auth import (
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    compute_iso_signature,
)

STATUS_SECRET = "outreach-status-secret"


@dataclass(frozen=True)
class Seeded:
    tenant_id: UUID
    job_id: UUID
    candidate_id: UUID
    application_id: UUID
    outreach_record_id: UUID


async def seed_application(
    db: Database, tenant_id: UUID, *, skills: tuple[str, ...] = ("Java", "Spring Boot")
) -> Seeded:
    """A job, a candidate and an Application already forwarded to the Outreach_Service."""

    job, candidate, application, record = uuid4(), uuid4(), uuid4(), uuid4()
    async with db.tenant_transaction(tenant_id) as session:
        await session.execute(
            text(
                "INSERT INTO job_openings (id, tenant_id, status, title, jd_full_text, role_title,"
                " company_name, company_location) VALUES (:id, :t, 'open', 'Java Dev',"
                " 'Build payment services in Java.', 'Java Developer', 'Acme', 'Pune')"
            ),
            {"id": job, "t": tenant_id},
        )
        await session.execute(
            text(
                "INSERT INTO candidates (id, tenant_id, full_name, location, skills)"
                " VALUES (:id, :t, 'Asha Rao', 'Pune', :skills)"
            ),
            {"id": candidate, "t": tenant_id, "skills": list(skills)},
        )
        await session.execute(
            text(
                "INSERT INTO applications (id, tenant_id, job_id, candidate_id, status,"
                " outreach_record_id, forwarded_at, correlation_id)"
                " VALUES (:id, :t, :j, :c, 'forwarded', :r, now(), :corr)"
            ),
            {"id": application, "t": tenant_id, "j": job, "c": candidate, "r": record,
             "corr": uuid4()},
        )  # fmt: skip
    return Seeded(tenant_id, job, candidate, application, record)


def handoff_document(
    record: UUID,
    *,
    slot_id: UUID | None = None,
    starts_at: datetime | None = None,
    meet_url: str = "https://meet.example/abc-defg-hij",
    **overrides: Any,
) -> dict[str, Any]:
    start = starts_at or (datetime.now(UTC) + timedelta(days=2)).replace(microsecond=0)
    document: dict[str, Any] = {
        "outreach_record_id": str(record),
        "interview_status": "scheduled",
        "candidate": {
            "candidate_id": str(uuid4()),
            "full_name": "Asha Rao",
            "email": "asha@example.in",
            "phone": "+919800000001",
        },
        "role_title": "Java Developer",
        "role_summary": "Payments services",
        "job_description_reference": "hiring-platform:job",
        "slot": {
            "confirmed_slot_id": str(slot_id or uuid4()),
            "starts_at": start.astimezone(UTC).isoformat(),
            "local_datetime": start.strftime("%Y-%m-%dT%H:%M"),
            "timezone_name": "UTC",
            "duration_minutes": 45,
        },
        "skill_match": {"java": "met"},
        "calendar_event_id": f"cal-{uuid4().hex[:8]}",
        "meet_url": meet_url,
        "downstream_owns_execution": True,
        "downstream_owns_results": True,
    }
    document.update(overrides)
    return document


def status_event_body(
    record: UUID,
    *,
    event_type: str = "interview.scheduled",
    interview_status: str = "scheduled",
    event_id: UUID | None = None,
) -> bytes:
    """Serialized the way the Outreach_Service does (sorted keys, compact separators)."""

    document = {
        "schema_version": "downstream-status-v1",
        "event_id": str(event_id or uuid4()),
        "event_type": event_type,
        "outreach_record_id": str(record),
        "interview_status": interview_status,
        "occurred_at": datetime.now(UTC).isoformat(),
        "correlation_id": str(uuid4()),
    }
    return json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")


def iso_signed_headers(
    body: bytes, *, secret: str = STATUS_SECRET, sent_at: datetime | None = None
) -> dict[str, str]:
    timestamp = (sent_at or datetime.now(UTC)).isoformat()
    return {
        SIGNATURE_HEADER: compute_iso_signature(secret, timestamp, body),
        TIMESTAMP_HEADER: timestamp,
        "content-type": "application/json",
    }


async def post_status_event(
    http: httpx.AsyncClient,
    tenant_id: UUID,
    body: bytes,
    *,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    return await http.post(
        f"/v1/tenants/{tenant_id}/outreach/status-events",
        content=body,
        headers=headers if headers is not None else iso_signed_headers(body),
    )


async def make_commands_due(db: Database, tenant_id: UUID) -> None:
    async with db.tenant_transaction(tenant_id) as session:
        await session.execute(
            update(OutboxCommand)
            .where(OutboxCommand.status == "pending")
            .values(next_attempt_at=datetime.now(UTC) - timedelta(seconds=1))
        )


async def interviews(db: Database, tenant_id: UUID) -> list[Interview]:
    async with db.tenant_transaction(tenant_id) as session:
        return list((await session.scalars(select(Interview).order_by(Interview.created_at))).all())


async def interview(db: Database, tenant_id: UUID, interview_id: UUID) -> Interview:
    async with db.tenant_transaction(tenant_id) as session:
        row = await session.scalar(select(Interview).where(Interview.id == interview_id))
    assert row is not None
    return row


async def status_events(db: Database, tenant_id: UUID) -> list[OutreachStatusEvent]:
    async with db.tenant_transaction(tenant_id) as session:
        return list(
            (
                await session.scalars(
                    select(OutreachStatusEvent).order_by(OutreachStatusEvent.received_at)
                )
            ).all()
        )


async def commands(db: Database, tenant_id: UUID) -> list[OutboxCommand]:
    async with db.tenant_transaction(tenant_id) as session:
        return list(
            (await session.scalars(select(OutboxCommand).order_by(OutboxCommand.created_at))).all()
        )
