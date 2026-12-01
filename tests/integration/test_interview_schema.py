"""Migration 0003: applies to a fresh database, downgrades and re-applies; the outbox command-type
constraint; RLS and the one-active-interview index on the new tables."""

import os
from collections.abc import Iterator
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import Interview, OutreachStatusEvent
from tests.conftest import PostgresUrls
from tests.integration.conftest import TenantFactory
from tests.integration.interviews_support import (
    handoff_document,
    seed_application,
    status_event_body,
)
from tests.integration.test_interview_api import schedule

pytestmark = pytest.mark.integration

SCRATCH = "hiring_platform_migration_check"


def _dsn(url: str, database: str | None = None) -> str:
    parts = urlsplit(url.replace("postgresql+psycopg://", "postgresql://"))
    if database is not None:
        parts = parts._replace(path=f"/{database}")
    return urlunsplit(parts)


@pytest.fixture
def scratch_url(postgres_urls: PostgresUrls) -> Iterator[str]:
    with psycopg.connect(_dsn(postgres_urls.admin), autocommit=True) as connection:
        connection.execute(f"DROP DATABASE IF EXISTS {SCRATCH}")
        connection.execute(f"CREATE DATABASE {SCRATCH}")
    parts = urlsplit(postgres_urls.admin)
    yield urlunsplit(parts._replace(path=f"/{SCRATCH}"))
    with psycopg.connect(_dsn(postgres_urls.admin), autocommit=True) as connection:
        connection.execute(f"DROP DATABASE IF EXISTS {SCRATCH} WITH (FORCE)")


def _alembic(url: str, action: str, revision: str) -> None:
    previous = os.environ.get("HIRING_PLATFORM_MIGRATION_DATABASE_URL")
    os.environ["HIRING_PLATFORM_MIGRATION_DATABASE_URL"] = url
    try:
        getattr(command, action)(Config("alembic.ini"), revision)
    finally:
        if previous is None:
            os.environ.pop("HIRING_PLATFORM_MIGRATION_DATABASE_URL", None)
        else:
            os.environ["HIRING_PLATFORM_MIGRATION_DATABASE_URL"] = previous


def _state(url: str) -> tuple[str, set[str], str]:
    with psycopg.connect(_dsn(url)) as connection:
        revision = connection.execute("SELECT version_num FROM alembic_version").fetchone()
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
            )
        }
        check = connection.execute(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conname = 'outbox_commands_command_type_check'"
        ).fetchone()
    assert revision is not None and check is not None
    return revision[0], tables, check[0]


def test_0003_applies_downgrades_and_reapplies_on_a_fresh_database(scratch_url: str) -> None:
    _alembic(scratch_url, "upgrade", "0002_ingestion")
    revision, tables, check = _state(scratch_url)
    assert revision == "0002_ingestion" and "interviews" not in tables
    assert "process_outreach_event" not in check

    _alembic(scratch_url, "upgrade", "head")
    revision, tables, check = _state(scratch_url)
    assert revision == "0003_interview_orchestration"
    assert {"interviews", "outreach_status_events"} <= tables
    assert "process_outreach_event" in check and "forward_application" in check

    _alembic(scratch_url, "downgrade", "0002_ingestion")
    revision, tables, check = _state(scratch_url)
    assert revision == "0002_ingestion"
    assert not {"interviews", "outreach_status_events"} & tables
    assert "process_outreach_event" not in check
    with psycopg.connect(_dsn(scratch_url)) as connection:
        leftover = connection.execute(
            "SELECT 1 FROM pg_constraint WHERE conname = 'uq_applications_tenant_id'"
        ).fetchone()
    assert leftover is None

    _alembic(scratch_url, "upgrade", "head")
    assert _state(scratch_url)[0] == "0003_interview_orchestration"


async def test_outbox_accepts_process_outreach_event_only_among_new_types(
    app_db: Database, make_tenant: TenantFactory
) -> None:
    tenant = await make_tenant()
    insert = text(
        "INSERT INTO outbox_commands (id, tenant_id, command_type, payload, idempotency_key,"
        " correlation_id) VALUES (:id, :t, :type, '{}', :key, :corr)"
    )
    async with app_db.tenant_transaction(tenant) as session:
        await session.execute(
            insert, {"id": uuid4(), "t": tenant, "type": "process_outreach_event",
                     "key": "k1", "corr": uuid4()},
        )  # fmt: skip
    with pytest.raises(IntegrityError):
        async with app_db.tenant_transaction(tenant) as session:
            await session.execute(
                insert, {"id": uuid4(), "t": tenant, "type": "start_interview",
                         "key": "k2", "corr": uuid4()},
            )  # fmt: skip


async def test_new_tables_are_tenant_isolated(app_db: Database, make_tenant: TenantFactory) -> None:
    tenant_a, tenant_b = await make_tenant(), await make_tenant()
    seeded = await seed_application(app_db, tenant_a)
    await schedule(app_db, seeded)
    body = status_event_body(seeded.outreach_record_id)
    async with app_db.tenant_transaction(tenant_a) as session:
        await session.execute(
            text(
                "INSERT INTO outreach_status_events (tenant_id, event_id, schema_version,"
                " event_type, outreach_record_id, interview_status, occurred_at,"
                " sender_correlation_id, document, body_sha256, correlation_id) VALUES (:t, :e,"
                " 'downstream-status-v1', 'interview.scheduled', :r, 'scheduled', now(), :c,"
                " CAST(:d AS jsonb), :h, :c)"
            ),
            {"t": tenant_a, "e": uuid4(), "r": seeded.outreach_record_id, "c": uuid4(),
             "d": body.decode(), "h": "0" * 64},
        )  # fmt: skip

    async with app_db.tenant_transaction(tenant_b) as session:
        assert (await session.scalars(select(Interview))).all() == []
        assert (await session.scalars(select(OutreachStatusEvent))).all() == []
    async with app_db.tenant_transaction(tenant_a) as session:
        assert len((await session.scalars(select(Interview))).all()) == 1
        assert len((await session.scalars(select(OutreachStatusEvent))).all()) == 1

    # Another tenant cannot touch the row, and the owner cannot move it to another tenant.
    async with app_db.tenant_transaction(tenant_b) as session:
        moved = await session.execute(
            text("UPDATE interviews SET tenant_id = :b WHERE tenant_id = :a RETURNING id"),
            {"a": tenant_a, "b": tenant_b},
        )
        assert moved.all() == []
    with pytest.raises(DBAPIError, match="row-level security"):
        async with app_db.tenant_transaction(tenant_a) as session:
            await session.execute(
                text("UPDATE outreach_status_events SET tenant_id = :b"), {"b": tenant_b}
            )


async def test_one_active_interview_per_outreach_record(
    app_db: Database, make_tenant: TenantFactory
) -> None:
    """Property 3 at the schema level: a second non-terminal row for a record is refused."""

    tenant = await make_tenant()
    seeded = await seed_application(app_db, tenant)
    await schedule(app_db, seeded)
    document = handoff_document(seeded.outreach_record_id)
    with pytest.raises(IntegrityError):
        async with app_db.tenant_transaction(tenant) as session:
            await session.execute(
                text(
                    "INSERT INTO interviews (id, tenant_id, application_id, job_id, candidate_id,"
                    " outreach_record_id, confirmed_slot_id, starts_at, local_datetime,"
                    " timezone_name, duration_minutes, meet_url, calendar_event_id, handoff,"
                    " state, next_action_at, correlation_id) VALUES (:id, :t, :a, :j, :c, :r,"
                    " :s, now() + interval '1 day', '2030-01-01T10:00', 'UTC', 30, 'https://m',"
                    " 'cal', '{}', 'scheduled', now(), :corr)"
                ),
                {"id": uuid4(), "t": tenant, "a": seeded.application_id, "j": seeded.job_id,
                 "c": seeded.candidate_id, "r": seeded.outreach_record_id,
                 "s": document["slot"]["confirmed_slot_id"], "corr": uuid4()},
            )  # fmt: skip
