"""Property 12: a quarantined raw record never creates or changes a candidate (Requirement 2.4)."""

from typing import Any

import httpx
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import func, select

from hiring_platform.applications.service import ApplicationService
from hiring_platform.config import Settings
from hiring_platform.ingestion.pipeline import ProcessRawRecordHandler
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import Candidate, RawSourceRecord
from hiring_platform.security.secrets import EnvironmentSecretProvider
from hiring_platform.sourcing.factory import build_sources
from hiring_platform.workers.outbox import Outbox
from tests.integration.helpers import push
from tests.properties.db import new_tenant

pytestmark = pytest.mark.integration

json_leaf = st.none() | st.booleans() | st.integers(-5, 5) | st.text(max_size=8)
json_value = st.recursive(
    json_leaf,
    lambda children: (
        st.lists(children, max_size=3) | st.dictionaries(st.text(max_size=6), children, max_size=3)
    ),
    max_leaves=6,
)
NAUKRI_KEYS = [
    "profileId",
    "name",
    "emailId",
    "mobile",
    "totalExperience",
    "keySkills",
    "resume",
    "education",
    "expectedCtc",
    "lastModified",
    "preferredLocations",
]
payloads = st.dictionaries(st.sampled_from(NAUKRI_KEYS), json_value, max_size=8)


@settings(suppress_health_check=[HealthCheck.function_scoped_fixture], deadline=None)
@given(payload=payloads)
async def test_quarantine_touches_no_candidate(
    admin_db: Database, app_db: Database, payload: dict[str, Any]
) -> None:
    tenant = await new_tenant(admin_db)
    [record_id] = await push(app_db, tenant, "naukri", [payload])
    settings_ = Settings(_env_file=None, environment="test")  # type: ignore[call-arg]

    async with httpx.AsyncClient() as client:
        sources = build_sources(settings_, EnvironmentSecretProvider(environment="test"), client)
        handler = ProcessRawRecordHandler(Outbox(app_db, owner="p"), sources, ApplicationService())
        async with app_db.tenant_transaction(tenant) as session:
            record = await session.scalar(
                select(RawSourceRecord).where(RawSourceRecord.id == record_id)
            )
            assert record is not None
            await handler.process(session, record)
    async with app_db.tenant_transaction(tenant) as session:
        status = await session.scalar(
            select(RawSourceRecord.status).where(RawSourceRecord.id == record_id)
        )
        candidates = await session.scalar(select(func.count()).select_from(Candidate))
    assert status in {"processed", "quarantined"}
    if status == "quarantined":
        assert candidates == 0
    else:
        assert candidates == 1
