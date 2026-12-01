from decimal import Decimal

from hiring_platform.applications.match_filter import (
    CandidateFacts,
    MatchSettings,
    Rule,
    evaluate,
)
from hiring_platform.applications.readiness import Missing, ReadinessFacts, missing_items
from hiring_platform.cv.profile_snapshot import SnapshotFacts, render_snapshot
from hiring_platform.domain.enums import JobStatus

JAVA_JOB = MatchSettings(
    min_years=Decimal(3),
    max_years=Decimal(10),
    locations=("Bengaluru", "Pune"),
    min_required_skills=1,
    required_skill_names=("Java", "Spring Boot"),
)


def candidate(**overrides: object) -> CandidateFacts:
    values: dict[str, object] = {
        "total_experience_years": Decimal("5.25"),
        "location": "Bengaluru, Karnataka",
        "preferred_locations": (),
        "skills": ("core java", "AWS"),
    }
    values.update(overrides)
    return CandidateFacts(**values)  # type: ignore[arg-type]


def test_matching_candidate_passes_every_rule() -> None:
    result = evaluate(candidate(), JAVA_JOB)
    assert result.passed
    assert [r.rule for r in result.rules] == list(Rule)
    skills = next(r for r in result.rules if r.rule is Rule.REQUIRED_SKILLS)
    assert skills.actual == ["Java"]


def test_each_rule_can_fail() -> None:
    assert evaluate(candidate(total_experience_years=Decimal(2)), JAVA_JOB).failing() == [
        "min_experience"
    ]
    assert evaluate(candidate(total_experience_years=Decimal(12)), JAVA_JOB).failing() == [
        "max_experience"
    ]
    assert evaluate(candidate(location="Chennai"), JAVA_JOB).failing() == ["location"]
    assert evaluate(candidate(skills=("Go",)), JAVA_JOB).failing() == ["required_skills"]


def test_preferred_location_counts() -> None:
    assert evaluate(candidate(location="Chennai", preferred_locations=("Pune",)), JAVA_JOB).passed


def test_unknown_values_do_not_fail_the_filter() -> None:
    result = evaluate(candidate(total_experience_years=None, location=None), JAVA_JOB)
    assert result.passed


def test_unconfigured_rules_pass_and_are_reported() -> None:
    open_job = MatchSettings(None, None, (), 0, ("Java",))
    result = evaluate(candidate(skills=()), open_job)
    assert result.passed
    assert all(not r.configured for r in result.rules)
    assert len(result.rules) == 4


def test_match_result_is_json_ready() -> None:
    data = evaluate(candidate(), JAVA_JOB).to_json()
    assert data["rules"][0] == {
        "rule": "min_experience",
        "configured": True,
        "passed": True,
        "expected": "3",
        "actual": "5.25",
    }


def facts(**overrides: object) -> ReadinessFacts:
    values: dict[str, object] = {
        "has_email": True,
        "has_phone": True,
        "total_experience_years": Decimal(5),
        "location": "Pune",
        "has_current_cv": True,
        "snapshot_cv_allowed": False,
        "job_status": JobStatus.OPEN,
        "future_slots": 2,
    }
    values.update(overrides)
    return ReadinessFacts(**values)  # type: ignore[arg-type]


def test_complete_application_is_ready() -> None:
    assert missing_items(facts()) == []


def test_every_missing_item_is_listed() -> None:
    result = missing_items(
        facts(
            has_email=False,
            has_phone=False,
            total_experience_years=None,
            location=None,
            has_current_cv=False,
            job_status=JobStatus.CLOSED,
            future_slots=0,
            required_skills=0,
        )
    )
    assert set(result) == set(Missing)


def test_snapshot_allowed_satisfies_cv() -> None:
    assert missing_items(facts(has_current_cv=False, snapshot_cv_allowed=True)) == []


def test_snapshot_is_labelled_and_deterministic() -> None:
    snapshot = SnapshotFacts(
        full_name="Priya Sharma",
        providers=("naukri", "linkedin", "naukri"),
        location="Bengaluru",
        preferred_locations=("Pune",),
        total_experience_years=Decimal("5.25"),
        current_title="Senior Engineer",
        current_employer="Acme",
        notice_period_days=30,
        skills=("Java", "AWS"),
        education=({"degree": "B.Tech", "institute": "VIT", "year": 2018},),
    )
    first = render_snapshot(snapshot)
    assert first == render_snapshot(snapshot)
    text = first.decode()
    assert text.splitlines()[0] == (
        "Generated from portal profile (linkedin, naukri); not a candidate-supplied CV."
    )
    assert "Skills: Java, AWS" not in text and "B.Tech, VIT, 2018" in text
    assert [line for line in text.splitlines() if line.startswith("Skill:")] == [
        "Skill: Java",
        "Skill: AWS",
    ]
