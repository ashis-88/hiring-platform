"""Property 6: merging is deterministic (Requirement 6.4).

Ingesting the same set of linked partner profiles in any order yields the same candidate fields.
"""

from decimal import Decimal

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import select

from hiring_platform.domain.enums import SourceProvider
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import Candidate
from hiring_platform.sourcing.contract import SourcedCandidateV1
from tests.properties.db import at, ingest, new_tenant, raw_record

pytestmark = pytest.mark.integration

maybe_text = st.none() | st.sampled_from(["Bengaluru", "Pune", "Chennai", "Hyderabad"])


@st.composite
def linked_profiles(draw: st.DrawFn) -> list[SourcedCandidateV1]:
    count = draw(st.integers(2, 5))
    minutes = draw(st.lists(st.integers(0, 600), min_size=count, max_size=count, unique=True))
    result = []
    for index in range(count):
        result.append(
            SourcedCandidateV1(
                provider=draw(st.sampled_from(list(SourceProvider))),
                source_profile_id=f"P-{index}",
                full_name=draw(st.sampled_from(["Asha Rao", "Asha R.", "A. Rao"])),
                emails=("shared@example.in",),
                current_location=draw(maybe_text),
                current_title=draw(st.none() | st.sampled_from(["SDE", "SDE II", "Lead"])),
                total_experience_years=draw(
                    st.none() | st.sampled_from([Decimal("3.00"), Decimal("4.50"), Decimal("6.25")])
                ),
                skills=tuple(
                    draw(st.lists(st.sampled_from(["Java", "AWS", "Go"]), max_size=3, unique=True))
                ),
                last_modified=draw(st.none() | st.just(at(minutes[index]))),
            )
        )
    return result


FIELDS = ("full_name", "location", "current_title", "total_experience_years", "skills")


async def merged(
    admin_db: Database, app_db: Database, profiles: list[SourcedCandidateV1]
) -> tuple[object, ...]:
    tenant = await new_tenant(admin_db)
    record = await raw_record(app_db, tenant, SourceProvider.NAUKRI)
    for profile in profiles:
        await ingest(app_db, tenant, profile, record)
    async with app_db.tenant_transaction(tenant) as session:
        [candidate] = (await session.scalars(select(Candidate))).all()
    return tuple(getattr(candidate, name) for name in FIELDS)


@settings(
    suppress_health_check=[HealthCheck.function_scoped_fixture], deadline=None, max_examples=50
)
@given(profiles=linked_profiles(), order=st.randoms())
async def test_any_order_gives_the_same_candidate(
    admin_db: Database, app_db: Database, profiles: list[SourcedCandidateV1], order: object
) -> None:
    shuffled = list(profiles)
    order.shuffle(shuffled)  # type: ignore[attr-defined]
    assert await merged(admin_db, app_db, profiles) == await merged(admin_db, app_db, shuffled)
