"""Named scenarios: small datasets with one deliberate property each.

Every scenario profile carries an ``expectation`` describing what the Hiring Platform should do
with it, so an end-to-end test can assert outcomes without hard-coding identifiers. All scenario
people are Java backend engineers in Bengaluru with 4 to 8 years of experience, matching the demo
job opening, so the only reason a profile fails is the defect the scenario adds.
"""

from collections.abc import Callable
from dataclasses import dataclass, field

from fake_sources.dataset import (
    LINKEDIN,
    NAUKRI,
    Dataset,
    ResumeBlob,
    profile_id_for,
    resume_id_for,
)
from fake_sources.generator import Person, PersonGenerator
from fake_sources.state import FaultConfig

OVERSIZED_BYTES = 11 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class Expectation:
    provider: str
    profile_id: str
    expectation: str


@dataclass
class Scenario:
    name: str
    description: str
    dataset: Dataset
    expectations: list[Expectation] = field(default_factory=list)
    faults: FaultConfig | None = None

    def expect(self, provider: str, person: Person, expectation: str) -> None:
        self.dataset.add(provider, person)
        self.expectations.append(
            Expectation(provider, profile_id_for(provider, person), expectation)
        )


class _People:
    def __init__(self, seed: int) -> None:
        self._generator = PersonGenerator(seed)
        self._step = 0

    def next(self) -> Person:
        self._step += 1
        return self._generator.person(
            family="java_backend",
            city="Bengaluru",
            experience_months=48 + (self._step * 7) % 48,
        )


def happy_path(seed: int) -> Scenario:
    scenario = Scenario("happy_path", "Complete candidates on both partners.", Dataset())
    people = _People(seed)
    for _ in range(3):
        scenario.expect(NAUKRI, people.next(), "ready")
    for _ in range(2):
        scenario.expect(LINKEDIN, people.next(), "ready")
    return scenario


def missing_email(seed: int) -> Scenario:
    scenario = Scenario("missing_email", "A Naukri profile with no email.", Dataset())
    scenario.expect(NAUKRI, _People(seed).next().with_changes(email=None), "incomplete:email")
    return scenario


def missing_phone(seed: int) -> Scenario:
    scenario = Scenario("missing_phone", "A LinkedIn profile with no phone.", Dataset())
    scenario.expect(LINKEDIN, _People(seed).next().with_changes(mobile=None), "incomplete:phone")
    return scenario


def missing_resume(seed: int) -> Scenario:
    scenario = Scenario("missing_resume", "A Naukri profile with no resume.", Dataset())
    scenario.expect(NAUKRI, _People(seed).next().with_changes(resume_format=None), "incomplete:cv")
    return scenario


def cross_source_duplicate(seed: int) -> Scenario:
    scenario = Scenario(
        "cross_source_duplicate",
        "The same person on both partners with the same email and phone.",
        Dataset(),
    )
    person = _People(seed).next()
    scenario.expect(NAUKRI, person, "merged:one_candidate")
    scenario.expect(LINKEDIN, person, "merged:one_candidate")
    return scenario


def conflicting_contacts(seed: int) -> Scenario:
    scenario = Scenario(
        "conflicting_contacts",
        "A third profile has the first person's email and the second person's phone.",
        Dataset(),
    )
    people = _People(seed)
    first, second = people.next(), people.next()
    third = people.next().with_changes(email=first.email, mobile=second.mobile)
    scenario.expect(NAUKRI, first, "ready")
    scenario.expect(LINKEDIN, second, "ready")
    scenario.expect(NAUKRI, third, "duplicate_flag")
    return scenario


def malformed_payload(seed: int) -> Scenario:
    scenario = Scenario("malformed_payload", "A Naukri profile with broken fields.", Dataset())
    person = _People(seed).next()
    listing = scenario.dataset.add(NAUKRI, person)
    listing.raw_override = {
        "profileId": listing.profile_id,
        "totalExperience": "lots",
        "keySkills": 42,
        "emailId": ["not", "a", "string"],
    }
    scenario.expectations.append(Expectation(NAUKRI, listing.profile_id, "quarantined"))
    return scenario


def oversized_resume(seed: int) -> Scenario:
    scenario = Scenario("oversized_resume", "An 11 MB resume.", Dataset())
    person = _People(seed).next().with_changes(resume_format="pdf")
    scenario.expect(NAUKRI, person, "cv_rejected:too_large")
    scenario.dataset.resume_overrides[resume_id_for(NAUKRI, person)] = ResumeBlob(
        content=b"%PDF-1.7\n" + b"0" * OVERSIZED_BYTES,
        media_type="application/pdf",
        filename="huge.pdf",
    )
    return scenario


def disguised_resume(seed: int) -> Scenario:
    scenario = Scenario(
        "disguised_resume", "A resume declared as PDF that is a Windows executable.", Dataset()
    )
    person = _People(seed).next().with_changes(resume_format="pdf")
    scenario.expect(NAUKRI, person, "cv_rejected:type_mismatch")
    scenario.dataset.resume_overrides[resume_id_for(NAUKRI, person)] = ResumeBlob(
        content=b"MZ\x90\x00\x03\x00\x00\x00" + b"\x00" * 512,
        media_type="application/pdf",
        filename="resume.pdf",
    )
    return scenario


def rate_limit_burst(seed: int) -> Scenario:
    scenario = happy_path(seed)
    scenario.name = "rate_limit_burst"
    scenario.description = "The happy path behind three 429 responses with Retry-After: 1."
    scenario.faults = FaultConfig(burst_429=3, retry_after_seconds=1)
    return scenario


SCENARIOS: dict[str, Callable[[int], Scenario]] = {
    "happy_path": happy_path,
    "missing_email": missing_email,
    "missing_phone": missing_phone,
    "missing_resume": missing_resume,
    "cross_source_duplicate": cross_source_duplicate,
    "conflicting_contacts": conflicting_contacts,
    "malformed_payload": malformed_payload,
    "oversized_resume": oversized_resume,
    "disguised_resume": disguised_resume,
    "rate_limit_burst": rate_limit_burst,
}
