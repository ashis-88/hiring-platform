"""Hypothesis strategies for candidate data."""

from datetime import UTC, date, datetime
from decimal import Decimal

from hypothesis import strategies as st

from hiring_platform.domain.enums import SourceProvider
from hiring_platform.ingestion.skills_aliases import ALIASES
from hiring_platform.sourcing.contract import (
    Position,
    SourcedCandidateV1,
    YearMonth,
    YearsMonths,
)

text255 = st.text(
    alphabet=st.characters(codec="utf-8", exclude_categories=("Cs", "Cc")), min_size=1, max_size=40
).filter(lambda s: s.strip() != "")

year_months = st.builds(YearMonth, year=st.integers(1990, 2030), month=st.integers(1, 12))
positions = st.builds(Position, start=year_months, end=st.none() | year_months)

indian_mobile = st.from_regex(r"[6-9][0-9]{9}", fullmatch=True)
phone_formats = st.one_of(
    indian_mobile,
    indian_mobile.map(lambda n: f"+91 {n[:5]} {n[5:]}"),
    indian_mobile.map(lambda n: f"0{n}"),
    indian_mobile.map(lambda n: f"+91-{n[:5]}-{n[5:]}"),
    st.from_regex(r"\+?[0-9 ()-]{3,20}", fullmatch=True),
)

emails = st.one_of(st.emails().map(lambda e: e if len(e) <= 255 else "x@y.co"), text255)

skill_names = st.one_of(st.sampled_from(sorted(ALIASES)), text255)

experience_text = st.one_of(
    st.builds(lambda y, m: f"{y} Yrs {m} Mos", st.integers(0, 40), st.integers(0, 11)),
    st.builds(lambda y: f"{y} years", st.decimals(0, 60, places=1)),
    st.sampled_from(["Fresher", "10+ years", "lots", "6 months"]),
)


@st.composite
def sourced_candidates(draw: st.DrawFn) -> SourcedCandidateV1:
    return SourcedCandidateV1(
        provider=draw(st.sampled_from(list(SourceProvider))),
        source_profile_id=draw(st.from_regex(r"[A-Za-z0-9-]{1,20}", fullmatch=True)),
        full_name=draw(text255),
        emails=tuple(draw(st.lists(emails, max_size=3))),
        phones=tuple(draw(st.lists(phone_formats, max_size=3))),
        current_location=draw(st.none() | text255),
        preferred_locations=tuple(draw(st.lists(text255, max_size=3))),
        total_experience_years=draw(
            st.none() | st.decimals(min_value=0, max_value=70, places=2).map(Decimal)
        ),
        experience_years_months=draw(
            st.none() | st.builds(YearsMonths, years=st.integers(0, 70), months=st.integers(0, 11))
        ),
        experience_text=draw(st.none() | experience_text),
        positions=tuple(draw(st.lists(positions, max_size=4))),
        current_title=draw(st.none() | text255),
        skills=tuple(draw(st.lists(skill_names, max_size=8))),
        notice_period_text=draw(
            st.none() | st.sampled_from(["30 Days", "2 Months", "Immediate", "whenever"])
        ),
        last_modified=draw(
            st.none()
            | st.datetimes(min_value=datetime(2015, 1, 1), max_value=datetime(2030, 1, 1)).map(
                lambda d: d.replace(tzinfo=UTC)
            )
        ),
    )


TODAY = date(2025, 8, 15)
