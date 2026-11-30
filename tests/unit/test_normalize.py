from datetime import date
from decimal import Decimal

import pytest

from hiring_platform.domain.enums import SourceProvider
from hiring_platform.ingestion.normalize import (
    experience_from_positions,
    normalize,
    normalize_email,
    normalize_phone,
    parse_experience_text,
    parse_notice_period,
)
from hiring_platform.ingestion.skills_aliases import canonical_skill, canonical_skills
from hiring_platform.sourcing.contract import Position, SourcedCandidateV1, YearMonth, YearsMonths

TODAY = date(2025, 8, 15)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("  Priya.Sharma@Example.IN ", "priya.sharma@example.in"),
        ("a@b.co", "a@b.co"),
        ("not-an-email", None),
        ("a@@b.co", None),
        ("", None),
    ],
)
def test_email(raw: str, expected: str | None) -> None:
    assert normalize_email(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("98450 12345", "+919845012345"),
        ("+91-98450-12345", "+919845012345"),
        ("098450 12345", "+919845012345"),
        ("(+91) 9845012345", "+919845012345"),
        ("+1 415 555 2671", "+14155552671"),
        ("12345", None),
        ("call me", None),
    ],
)
def test_phone(raw: str, expected: str | None) -> None:
    assert normalize_phone(raw) == expected


@pytest.mark.parametrize(
    ("text", "years"),
    [
        ("5 Yrs 3 Mos", "5.25"),
        ("5.5 years", "5.50"),
        ("10+ years", "10.00"),
        ("6 months", "0.50"),
        ("2 Year(s) 6 Month(s)", "2.50"),
        ("Fresher", "0.00"),
        ("7", "7.00"),
        ("100 years", None),
        ("lots", None),
    ],
)
def test_experience_text(text: str, years: str | None) -> None:
    expected = Decimal(years) if years is not None else None
    assert parse_experience_text(text) == expected


def test_positions_count_overlaps_once() -> None:
    positions = [
        Position(start=YearMonth(year=2018, month=1), end=YearMonth(year=2020, month=1)),
        Position(start=YearMonth(year=2019, month=1), end=YearMonth(year=2021, month=1)),
        Position(start=YearMonth(year=2022, month=1), end=None),
    ]
    # 2018-01..2021-01 is 36 months, 2022-01..2025-08 is 43 months.
    assert experience_from_positions(positions, TODAY) == Decimal("6.58")


def test_positions_ending_before_start_are_ignored() -> None:
    backwards = [Position(start=YearMonth(year=2020, month=5), end=YearMonth(year=2019, month=1))]
    assert experience_from_positions(backwards, TODAY) is None


@pytest.mark.parametrize(
    ("text", "days"),
    [
        ("30 Days", 30),
        ("2 Months", 60),
        ("1 week", 7),
        ("Immediate Joiner", 0),
        ("Serving notice period", 0),
        ("15 days or less", 15),
        ("negotiable", None),
    ],
)
def test_notice_period(text: str, days: int | None) -> None:
    assert parse_notice_period(text) == days


def test_skill_aliases() -> None:
    assert canonical_skill("ReactJS") == "React"
    assert canonical_skill("react.js") == "React"
    assert canonical_skill(" spring-boot ") == "Spring Boot"
    assert canonical_skill("k8s") == "Kubernetes"
    assert canonical_skill("C++") == "C++"
    assert canonical_skill("C#") == "C#"
    assert canonical_skill("  Quantum   Basket Weaving ") == "Quantum Basket Weaving"
    assert canonical_skill("   ") is None
    assert canonical_skills(["Java", "core java", "JAVA", "AWS", "amazon web services"]) == (
        "Java",
        "AWS",
    )


def test_normalize_full_candidate() -> None:
    raw = SourcedCandidateV1(
        provider=SourceProvider.NAUKRI,
        source_profile_id="NK-1",
        full_name="  Priya   Sharma ",
        emails=("Priya@Example.in", "priya@example.in", "junk"),
        phones=("98450 12345", "+91 98450 12345", "000"),
        current_location=" Bengaluru ",
        preferred_locations=("Pune", "pune", "Bengaluru"),
        experience_years_months=YearsMonths(years=5, months=3),
        experience_text="ignored because years-months wins",
        skills=("java", "Spring-Boot", "springboot", "Microservices"),
        notice_period_text="30 Days",
    )
    result = normalize(raw, today=TODAY)
    assert result.full_name == "Priya Sharma"
    assert result.emails == ("priya@example.in",)
    assert result.phones == ("+919845012345",)
    assert result.current_location == "Bengaluru"
    assert result.preferred_locations == ("Pune", "Bengaluru")
    assert result.total_experience_years == Decimal("5.25")
    assert result.experience_years_months is None
    assert result.experience_text is None
    assert result.skills == ("Java", "Spring Boot", "Microservices")
    assert result.notice_period_days == 30
    assert result.notice_period_text is None
    assert normalize(result, today=TODAY) == result
