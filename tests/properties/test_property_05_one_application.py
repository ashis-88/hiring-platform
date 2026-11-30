"""Property 5: one candidate and one application per person and job, under any interleaving of
concurrent ingestions (Requirements 6.5, 10.10)."""

import asyncio
from uuid import uuid4

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import func, select, text

from hiring_platform.applications.service import ApplicationService
from hiring_platform.domain.enums import SourceProvider
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import Application, Candidate
from hiring_platform.sourcing.contract import SourcedCandidateV1
from tests.properties.db import ingest, new_tenant, raw_record

pytestmark = pytest.mark.integration


@settings(
    suppress_health_check=[HealthCheck.function_scoped_fixture], deadline=None, max_examples=40
)
@given(
    copies=st.integers(2, 6),
    providers=st.lists(st.sampled_from(list(SourceProvider)), min_size=2, max_size=6),
)
async def test_concurrent_ingestion_yields_one_candidate_and_application(
    admin_db: Database, app_db: Database, copies: int, providers: list[SourceProvider]
) -> None:
    tenant = await new_tenant(admin_db)
    record = await raw_record(app_db, tenant, SourceProvider.NAUKRI)
    async with app_db.tenant_transaction(tenant) as session:
        job_id = await session.scalar(text("SELECT id FROM job_openings LIMIT 1"))
        await session.execute(text("UPDATE job_openings SET status = 'open'"))
    applications = ApplicationService()

    async def one(index: int, provider: SourceProvider) -> None:
        candidate = SourcedCandidateV1(
            provider=provider,
            source_profile_id=f"{provider.value}-same",
            full_name="Same Person",
            emails=("same@example.in",),
            phones=("+919845012345",),
        )
        result = await ingest(app_db, tenant, candidate, record)
        async with app_db.tenant_transaction(tenant) as session:
            await applications.ensure(
                session,
                tenant_id=tenant,
                job_id=job_id,
                candidate_id=result.candidate_id,
                correlation_id=uuid4(),
            )

    await asyncio.gather(*(one(i, providers[i % len(providers)]) for i in range(copies)))
    async with app_db.tenant_transaction(tenant) as session:
        candidates = await session.scalar(
            select(func.count()).select_from(Candidate).where(Candidate.merged_into.is_(None))
        )
        apps = await session.scalar(select(func.count()).select_from(Application))
    assert (candidates, apps) == (1, 1)
