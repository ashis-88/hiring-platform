"""Shared pieces for database-backed property tests."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import text

from hiring_platform.domain.enums import SourceProvider
from hiring_platform.ingestion.dedupe import IngestResult, ingest_candidate, lock_tenant_ingestion
from hiring_platform.persistence.database import Database
from hiring_platform.sourcing.contract import SourcedCandidateV1


async def new_tenant(admin_db: Database) -> UUID:
    tenant_id = uuid4()
    async with admin_db.session() as session:
        await session.execute(
            text("INSERT INTO tenants (id, name) VALUES (:id, 'property')"), {"id": tenant_id}
        )
    return tenant_id


async def raw_record(db: Database, tenant_id: UUID, provider: SourceProvider) -> UUID:
    """A minimal pulled raw record, so ingested profiles have a real record to reference."""

    record_id = uuid4()
    async with db.tenant_transaction(tenant_id) as session:
        job_id, query_id, run_id = uuid4(), uuid4(), uuid4()
        await session.execute(
            text(
                "INSERT INTO job_openings (id, tenant_id, title, jd_full_text, role_title, "
                "company_name, company_location) VALUES (:j, :t, 'T', 'JD', 'T', 'C', 'L')"
            ),
            {"j": job_id, "t": tenant_id},
        )
        await session.execute(
            text(
                "INSERT INTO sourcing_queries (id, tenant_id, job_id, provider, result_cap, "
                "interval_minutes) VALUES (:q, :t, :j, :p, 10, 60)"
            ),
            {"q": query_id, "t": tenant_id, "j": job_id, "p": provider.value},
        )
        await session.execute(
            text(
                "INSERT INTO sourcing_runs (id, tenant_id, query_id, trigger, status, ended_at) "
                "VALUES (:r, :t, :q, 'manual', 'completed', now())"
            ),
            {"r": run_id, "t": tenant_id, "q": query_id},
        )
        await session.execute(
            text(
                "INSERT INTO raw_source_records (id, tenant_id, provider, received_via, payload, "
                "payload_sha256, sourcing_run_id, correlation_id) VALUES (:id, :t, :p, 'pull', "
                "'{}', repeat('0', 64), :r, :c)"
            ),
            {"id": record_id, "t": tenant_id, "p": provider.value, "r": run_id, "c": uuid4()},
        )
    return record_id


async def ingest(
    db: Database, tenant_id: UUID, candidate: SourcedCandidateV1, record_id: UUID
) -> IngestResult:
    async with db.tenant_transaction(tenant_id) as session:
        await lock_tenant_ingestion(session, tenant_id)
        return await ingest_candidate(
            session, tenant_id=tenant_id, candidate=candidate, raw_record_id=record_id
        )


def at(minute: int) -> datetime:
    return datetime(2025, 1, 1, 9, 0, tzinfo=UTC).replace(minute=minute % 60, hour=9 + minute // 60)
