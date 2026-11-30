"""Property 9: built requests conform (Requirements 10.3, 10.4), and the second half of
Property 8: an application readiness calls ``ready`` always builds a request the Outreach_Service
accepts, and one that does not build is never ``ready``."""

from decimal import Decimal

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import select

from hiring_platform.applications.service import ApplicationService
from hiring_platform.cv.storage import InMemoryObjectStorage
from hiring_platform.forwarding.builder import RequestBuildError, build_request
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import Application
from tests.outreach_contract import outreach_errors
from tests.properties.db import new_tenant
from tests.properties.forwarding_db import PDF, Scenario, seed

pytestmark = pytest.mark.integration

names = st.sampled_from(["Java", "Spring Boot", "AWS", "Kafka", "SQL", "React"])

scenarios = st.builds(
    Scenario,
    email=st.booleans(),
    phone=st.booleans(),
    experience=st.none() | st.sampled_from([Decimal("0.50"), Decimal("4.25"), Decimal("12.00")]),
    location=st.none() | st.sampled_from(["Pune", "Bengaluru"]),
    cv=st.none() | st.just(PDF),
    snapshot_allowed=st.booleans(),
    required=st.lists(names, max_size=3, unique=True),
    preferred=st.lists(names, max_size=2, unique=True),
    slot_offsets_days=st.lists(st.integers(-5, 20).filter(lambda d: d != 0), max_size=4),
    skills=st.lists(names, max_size=4, unique=True),
)


@settings(
    suppress_health_check=[HealthCheck.function_scoped_fixture], deadline=None, max_examples=100
)
@given(scenario=scenarios)
async def test_ready_means_buildable_and_accepted(
    admin_db: Database, app_db: Database, scenario: Scenario
) -> None:
    preferred = [p for p in scenario.preferred if p not in scenario.required]
    scenario = Scenario(**{**scenario.__dict__, "preferred": preferred})
    tenant = await new_tenant(admin_db)
    storage = InMemoryObjectStorage()
    seeded = await seed(app_db, tenant, storage, scenario)
    async with app_db.tenant_transaction(tenant) as session:
        application = await ApplicationService().evaluate(
            session, seeded.application_id, force=True
        )
        status = application.status
        fresh = await session.scalar(
            select(Application).where(Application.id == seeded.application_id)
        )
        assert fresh is not None
        try:
            built = await build_request(session, storage, fresh)
        except RequestBuildError:
            built = None

    if status == "ready":
        assert built is not None, "a ready application must build"
        assert outreach_errors(built.payload) == []
        assert built.payload["allowed_slots"], "only future slots, and at least one"
    if built is not None:
        # Anything that builds passed our validation; it must satisfy the Outreach_Service too.
        assert outreach_errors(built.payload) == []
        assert len(built.payload["allowed_slots"]) == len(
            {d for d in scenario.slot_offsets_days if d > 0}
        )
    if not scenario.required:
        assert built is None
