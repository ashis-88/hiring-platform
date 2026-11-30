"""In-memory partner datasets.

Each provider holds its own listing of people under its own profile identifiers. The same
:class:`Person` can be listed on both providers, which is how cross-portal duplicates are made.
Scenarios can replace a rendered profile with a raw payload (to simulate malformed data) or replace
a resume with arbitrary bytes (oversized or disguised files).
"""

import hashlib
import threading
from dataclasses import dataclass, field
from typing import Any

from fake_sources import resumes
from fake_sources.generator import Person, generate_people

NAUKRI = "naukri"
LINKEDIN = "linkedin"
PROVIDERS = (NAUKRI, LINKEDIN)


def naukri_profile_id(person: Person) -> str:
    return f"NK-{person.key[1:]}"


def linkedin_profile_id(person: Person) -> str:
    digest = hashlib.sha256(person.key.encode()).hexdigest()[:10]
    return f"urn:li:person:{digest}"


def profile_id_for(provider: str, person: Person) -> str:
    return naukri_profile_id(person) if provider == NAUKRI else linkedin_profile_id(person)


def resume_id_for(provider: str, person: Person) -> str:
    return f"R-{person.key[1:]}" if provider == NAUKRI else f"att-{person.key[1:]}"


@dataclass(frozen=True, slots=True)
class ResumeBlob:
    content: bytes
    media_type: str
    filename: str


@dataclass(slots=True)
class Listing:
    provider: str
    profile_id: str
    person: Person
    job_ref: str | None = None
    raw_override: dict[str, Any] | None = None


@dataclass
class Dataset:
    listings: dict[str, dict[str, Listing]] = field(
        default_factory=lambda: {provider: {} for provider in PROVIDERS}
    )
    resume_overrides: dict[str, ResumeBlob] = field(default_factory=dict)
    _resume_cache: dict[str, ResumeBlob] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def add(self, provider: str, person: Person, *, job_ref: str | None = None) -> Listing:
        listing = Listing(provider, profile_id_for(provider, person), person, job_ref)
        self.listings[provider][listing.profile_id] = listing
        return listing

    def get(self, provider: str, profile_id: str) -> Listing | None:
        return self.listings[provider].get(profile_id)

    def ordered(self, provider: str) -> list[Listing]:
        return sorted(self.listings[provider].values(), key=lambda listing: listing.profile_id)

    def resume(self, provider: str, resume_id: str) -> ResumeBlob | None:
        if resume_id in self.resume_overrides:
            return self.resume_overrides[resume_id]
        with self._lock:
            if resume_id in self._resume_cache:
                return self._resume_cache[resume_id]
        listing = next(
            (
                item
                for item in self.listings[provider].values()
                if resume_id_for(provider, item.person) == resume_id
            ),
            None,
        )
        if listing is None or listing.person.resume_format is None:
            return None
        fmt = listing.person.resume_format
        blob = ResumeBlob(
            content=resumes.render(listing.person, fmt),
            media_type=resumes.MEDIA_TYPES[fmt],
            filename=resumes.filename(listing.person, fmt),
        )
        with self._lock:
            self._resume_cache[resume_id] = blob
        return blob


def default_dataset(seed: int, size: int) -> Dataset:
    """60 % Naukri only, 25 % LinkedIn only, 15 % listed on both."""

    dataset = Dataset()
    for index, person in enumerate(generate_people(seed, size)):
        bucket = index % 20
        if bucket < 12:
            dataset.add(NAUKRI, person)
        elif bucket < 17:
            dataset.add(LINKEDIN, person)
        else:
            dataset.add(NAUKRI, person)
            dataset.add(LINKEDIN, person)
    return dataset
