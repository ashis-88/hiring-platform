"""The match filter (Requirement 8): a deterministic first cut before any contact.

It is deliberately simple. Evidence-based skill evaluation is the Outreach_Service's job; this
filter only keeps obviously unsuitable candidates from being contacted at all. Every rule is
reported, configured or not, with the values it compared, so an exclusion explains itself.

A value the candidate has not supplied (unknown experience or location) does not fail a rule;
readiness reports it as missing instead, and the filter runs again when it arrives.
"""

from collections.abc import Sequence
from dataclasses import asdict, dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Any

from hiring_platform.ingestion.skills_aliases import canonical_skills, skill_key


class Rule(StrEnum):
    MIN_EXPERIENCE = "min_experience"
    MAX_EXPERIENCE = "max_experience"
    LOCATION = "location"
    REQUIRED_SKILLS = "required_skills"


@dataclass(frozen=True, slots=True)
class RuleResult:
    rule: Rule
    configured: bool
    passed: bool
    expected: Any
    actual: Any


@dataclass(frozen=True, slots=True)
class MatchResult:
    passed: bool
    rules: tuple[RuleResult, ...]

    def failing(self) -> list[str]:
        return [r.rule.value for r in self.rules if not r.passed]

    def to_json(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "rules": [
                {**asdict(r), "rule": r.rule.value, "expected": _json(r.expected),
                 "actual": _json(r.actual)}
                for r in self.rules
            ],
        }  # fmt: skip


@dataclass(frozen=True, slots=True)
class CandidateFacts:
    total_experience_years: Decimal | None
    location: str | None
    preferred_locations: Sequence[str]
    skills: Sequence[str]


@dataclass(frozen=True, slots=True)
class MatchSettings:
    min_years: Decimal | None
    max_years: Decimal | None
    locations: Sequence[str]
    min_required_skills: int
    required_skill_names: Sequence[str]


def _json(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, tuple | list):
        return [_json(v) for v in value]
    return value


def _location_matches(candidate: CandidateFacts, wanted: Sequence[str]) -> bool | None:
    places = [p for p in (candidate.location, *candidate.preferred_locations) if p]
    if not places:
        return None
    lowered = [p.casefold() for p in places]
    return any(w.casefold() in place for w in wanted for place in lowered)


def evaluate(candidate: CandidateFacts, settings: MatchSettings) -> MatchResult:
    years = candidate.total_experience_years
    results: list[RuleResult] = []

    if settings.min_years is None:
        results.append(RuleResult(Rule.MIN_EXPERIENCE, False, True, None, years))
    else:
        ok = years is None or years >= settings.min_years
        results.append(RuleResult(Rule.MIN_EXPERIENCE, True, ok, settings.min_years, years))

    if settings.max_years is None:
        results.append(RuleResult(Rule.MAX_EXPERIENCE, False, True, None, years))
    else:
        ok = years is None or years <= settings.max_years
        results.append(RuleResult(Rule.MAX_EXPERIENCE, True, ok, settings.max_years, years))

    actual_places = [p for p in (candidate.location, *candidate.preferred_locations) if p]
    if not settings.locations:
        results.append(RuleResult(Rule.LOCATION, False, True, [], actual_places))
    else:
        matched = _location_matches(candidate, settings.locations)
        results.append(
            RuleResult(
                Rule.LOCATION, True, matched is None or matched, list(settings.locations),
                actual_places,
            )
        )  # fmt: skip

    have = {skill_key(s) for s in canonical_skills(list(candidate.skills))}
    required = canonical_skills(list(settings.required_skill_names))
    present = [name for name in required if skill_key(name) in have]
    results.append(
        RuleResult(
            Rule.REQUIRED_SKILLS,
            settings.min_required_skills > 0,
            len(present) >= settings.min_required_skills,
            settings.min_required_skills,
            present,
        )
    )
    return MatchResult(all(r.passed for r in results), tuple(results))
