"""Property 7: the match filter is pure and reports every rule (Requirement 8.2)."""

from decimal import Decimal

from hypothesis import given
from hypothesis import strategies as st

from hiring_platform.applications.match_filter import (
    CandidateFacts,
    MatchSettings,
    Rule,
    evaluate,
)
from hiring_platform.ingestion.skills_aliases import ALIASES

years = st.none() | st.decimals(0, 70, places=2).map(Decimal)
places = st.sampled_from(["Bengaluru", "Pune", "Chennai", "Mumbai", "Remote"])
skills = st.sampled_from(sorted(ALIASES)) | st.text(min_size=1, max_size=10)

candidates = st.builds(
    CandidateFacts,
    total_experience_years=years,
    location=st.none() | places,
    preferred_locations=st.lists(places, max_size=3).map(tuple),
    skills=st.lists(skills, max_size=8).map(tuple),
)


@st.composite
def settings_(draw: st.DrawFn) -> MatchSettings:
    low, high = draw(years), draw(years)
    if low is not None and high is not None and low > high:
        low, high = high, low
    return MatchSettings(
        min_years=low,
        max_years=high,
        locations=tuple(draw(st.lists(places, max_size=3))),
        min_required_skills=draw(st.integers(0, 4)),
        required_skill_names=tuple(draw(st.lists(skills, max_size=5))),
    )


@given(candidates, settings_())
def test_same_inputs_same_result_and_every_rule_reported(
    candidate: CandidateFacts, settings: MatchSettings
) -> None:
    first, second = evaluate(candidate, settings), evaluate(candidate, settings)
    assert first == second
    assert first.to_json() == second.to_json()
    assert [r.rule for r in first.rules] == list(Rule)
    assert first.passed == all(r.passed for r in first.rules)
    assert set(first.failing()) == {r.rule.value for r in first.rules if not r.passed}


@given(candidates, settings_())
def test_unconfigured_rules_never_fail(candidate: CandidateFacts, settings: MatchSettings) -> None:
    for rule in evaluate(candidate, settings).rules:
        if not rule.configured:
            assert rule.passed
