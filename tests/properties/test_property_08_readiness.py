"""Property 8: readiness lists every missing item, and only those (Requirements 9.1, 9.3).

Each fact maps to exactly one missing item, so the list is empty exactly when every fact needed by
``outreach-request-v1`` is present. Task 7.3 adds the other half: a request built for an
application with no missing items always validates against the Outreach_Service schema.
"""

from decimal import Decimal

from hypothesis import given
from hypothesis import strategies as st

from hiring_platform.applications.readiness import Missing, ReadinessFacts, missing_items
from hiring_platform.domain.enums import JobStatus

facts = st.builds(
    ReadinessFacts,
    has_email=st.booleans(),
    has_phone=st.booleans(),
    total_experience_years=st.none() | st.just(Decimal("4.5")),
    location=st.none() | st.just("") | st.just("Pune"),
    has_current_cv=st.booleans(),
    snapshot_cv_allowed=st.booleans(),
    job_status=st.sampled_from(list(JobStatus)),
    future_slots=st.integers(0, 3),
    required_skills=st.integers(0, 2),
)


@given(facts)
def test_missing_items_correspond_exactly_to_absent_facts(f: ReadinessFacts) -> None:
    expected = {
        Missing.EMAIL: not f.has_email,
        Missing.PHONE: not f.has_phone,
        Missing.EXPERIENCE: f.total_experience_years is None,
        Missing.LOCATION: not f.location,
        Missing.CV: not f.has_current_cv and not f.snapshot_cv_allowed,
        Missing.JOB_NOT_OPEN: f.job_status is not JobStatus.OPEN,
        Missing.FUTURE_SLOT: f.future_slots == 0,
        Missing.JOB_REQUIRED_SKILLS: f.required_skills == 0,
    }
    result = missing_items(f)
    assert len(result) == len(set(result))
    assert set(result) == {item for item, absent in expected.items() if absent}
