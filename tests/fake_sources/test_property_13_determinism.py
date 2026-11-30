"""Property 13: fake data is deterministic (Requirement 11.2)."""

import hashlib

import phonenumbers
from hypothesis import given, settings
from hypothesis import strategies as st

from fake_sources import resumes
from fake_sources.dataset import default_dataset
from fake_sources.generator import generate_people


@settings(max_examples=100)
@given(seed=st.integers(0, 2**31), count=st.integers(0, 15))
def test_same_seed_same_people(seed: int, count: int) -> None:
    assert generate_people(seed, count) == generate_people(seed, count)


@settings(max_examples=20)
@given(seed=st.integers(0, 2**31))
def test_same_seed_same_resume_bytes(seed: int) -> None:
    person = generate_people(seed, 1)[0]
    for fmt in ("pdf", "docx", "txt"):
        first = hashlib.sha256(resumes.render(person, fmt)).hexdigest()
        second = hashlib.sha256(resumes.render(person, fmt)).hexdigest()
        assert first == second, fmt


@settings(max_examples=30)
@given(seed=st.integers(0, 2**31))
def test_people_are_synthetic_and_contactable(seed: int) -> None:
    people = generate_people(seed, 20)
    emails = [p.email for p in people]
    phones = [p.mobile for p in people]
    assert len(set(emails)) == len(emails)
    assert len(set(phones)) == len(phones)
    for person in people:
        assert person.email is not None and person.email.endswith("@example.in")
        assert person.mobile is not None
        assert phonenumbers.is_valid_number(phonenumbers.parse(person.mobile, "IN"))


def test_dataset_split_is_stable() -> None:
    first, second = default_dataset(3, 40), default_dataset(3, 40)
    assert first.listings.keys() == second.listings.keys()
    for provider in first.listings:
        assert sorted(first.listings[provider]) == sorted(second.listings[provider])
