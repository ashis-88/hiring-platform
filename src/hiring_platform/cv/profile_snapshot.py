"""The profile-snapshot CV (Requirement 9.2).

Used only when a job opening allows it and the candidate has no current CV. It is a plain-text
rendering of the portal profile, labelled on its first line so neither the Outreach_Service nor
a recruiter mistakes it for a document the candidate wrote. Rendering is deterministic, so the
same profile always yields the same bytes and checksum.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

SNAPSHOT_FILENAME = "profile-snapshot.txt"


@dataclass(frozen=True, slots=True)
class SnapshotFacts:
    full_name: str
    providers: Sequence[str]
    location: str | None
    preferred_locations: Sequence[str]
    total_experience_years: Decimal | None
    current_title: str | None
    current_employer: str | None
    notice_period_days: int | None
    skills: Sequence[str]
    education: Sequence[dict[str, Any]]


def render_snapshot(facts: SnapshotFacts) -> bytes:
    sources = ", ".join(sorted(set(facts.providers))) or "unknown"
    lines = [
        f"Generated from portal profile ({sources}); not a candidate-supplied CV.",
        "",
        f"Name: {facts.full_name}",
    ]
    if facts.current_title or facts.current_employer:
        role = " at ".join(part for part in (facts.current_title, facts.current_employer) if part)
        lines.append(f"Current role: {role}")
    if facts.location:
        lines.append(f"Location: {facts.location}")
    if facts.preferred_locations:
        lines.append("Preferred locations: " + ", ".join(facts.preferred_locations))
    if facts.total_experience_years is not None:
        lines.append(f"Total experience: {facts.total_experience_years} years")
    if facts.notice_period_days is not None:
        lines.append(f"Notice period: {facts.notice_period_days} days")
    if facts.skills:
        # One ``Skill: <name>`` line per skill: the Outreach_Service's local CV extractor reads
        # ``label: value`` lines and recognizes only the singular ``skill`` label.
        lines.append("Skills")
        lines.extend(f"Skill: {skill}" for skill in facts.skills)
    if facts.education:
        lines.append("Education:")
        for entry in facts.education:
            parts = [str(entry[k]) for k in ("degree", "institute", "year") if entry.get(k)]
            if parts:
                lines.append("- " + ", ".join(parts))
    return ("\n".join(lines) + "\n").encode("utf-8")
