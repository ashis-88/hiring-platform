"""Adapter contract tests against Fake_Sources (Requirements 2.4, 3.3-3.6)."""

from decimal import Decimal

import pytest

from fake_sources.dataset import LINKEDIN, NAUKRI
from fake_sources.providers import linkedin as fake_linkedin
from fake_sources.providers import naukri as fake_naukri
from fake_sources.scenarios import SCENARIOS
from fake_sources.state import FaultConfig
from hiring_platform.domain.enums import SourceProvider
from hiring_platform.ingestion.normalize import normalize
from hiring_platform.sourcing.contract import SourcedCandidateV1
from hiring_platform.sourcing.errors import (
    MappingError,
    ProviderAuthError,
    ProviderNotFoundError,
    ProviderUnavailableError,
    WebhookPayloadError,
)
from hiring_platform.sourcing.ports import SourcingQuerySpec
from tests.contract.conftest import Adapters

EVERYTHING = SourcingQuerySpec(keywords=(), locations=(), min_years=None, max_years=None)


async def collect(
    adapters: Adapters, provider: SourceProvider, query: SourcingQuerySpec
) -> list[str]:
    adapter = adapters.adapter(provider)
    ids: list[str] = []
    cursor: str | None = None
    for _ in range(100):
        page = await adapter.search(query, cursor)
        ids.extend(page.profile_ids)
        cursor = page.next_cursor
        if cursor is None:
            return ids
    raise AssertionError("paging did not terminate")


@pytest.mark.parametrize("provider", list(SourceProvider))
async def test_paging_returns_each_listing_once(
    adapters: Adapters, provider: SourceProvider
) -> None:
    ids = await collect(adapters, provider, EVERYTHING)
    assert sorted(ids) == sorted(adapters.state.dataset.listings[provider.value])
    assert len(ids) == len(set(ids))


@pytest.mark.parametrize("provider", list(SourceProvider))
async def test_search_filters_are_sent(adapters: Adapters, provider: SourceProvider) -> None:
    query = SourcingQuerySpec(
        keywords=("java",), locations=("Bengaluru",), min_years=Decimal(3), max_years=Decimal(10)
    )
    ids = await collect(adapters, provider, query)
    for profile_id in ids:
        person = adapters.state.dataset.get(provider.value, profile_id).person  # type: ignore[union-attr]
        assert person.city == "Bengaluru"
        assert 3 <= person.experience_months / 12 <= 10


@pytest.mark.parametrize("provider", list(SourceProvider))
async def test_every_listing_maps_to_the_contract(
    adapters: Adapters, provider: SourceProvider
) -> None:
    adapter = adapters.adapter(provider)
    for profile_id in sorted(adapters.state.dataset.listings[provider.value]):
        raw = await adapter.get_profile(profile_id)
        candidate = adapter.to_sourced_candidate(raw)
        assert isinstance(candidate, SourcedCandidateV1)
        assert candidate.source_profile_id == profile_id == adapter.source_profile_id_of(raw)
        normalized = normalize(candidate)
        person = adapters.state.dataset.get(provider.value, profile_id).person  # type: ignore[union-attr]
        assert normalized.full_name == person.full_name
        assert normalized.emails == (person.email,)
        assert normalized.phones == (f"+91{person.mobile}",)
        assert normalized.current_location == person.city
        assert normalized.total_experience_years is not None


async def test_naukri_experience_comes_from_years_and_months(adapters: Adapters) -> None:
    profile_id = sorted(adapters.state.dataset.listings[NAUKRI])[0]
    person = adapters.state.dataset.get(NAUKRI, profile_id).person  # type: ignore[union-attr]
    candidate = adapters.naukri.to_sourced_candidate(await adapters.naukri.get_profile(profile_id))
    expected = (Decimal(person.experience_months) / 12).quantize(Decimal("0.01"))
    assert normalize(candidate).total_experience_years == expected


async def test_linkedin_experience_comes_from_positions(adapters: Adapters) -> None:
    profile_id = sorted(adapters.state.dataset.listings[LINKEDIN])[0]
    candidate = adapters.linkedin.to_sourced_candidate(
        await adapters.linkedin.get_profile(profile_id)
    )
    assert candidate.experience_years_months is None and candidate.positions
    assert normalize(candidate).total_experience_years is not None


@pytest.mark.parametrize("provider", list(SourceProvider))
async def test_resume_download(adapters: Adapters, provider: SourceProvider) -> None:
    adapter = adapters.adapter(provider)
    for profile_id in sorted(adapters.state.dataset.listings[provider.value]):
        candidate = adapter.to_sourced_candidate(await adapter.get_profile(profile_id))
        if candidate.resume is None:
            continue
        resume = await adapter.download_resume(candidate.resume)
        assert resume.content
        assert resume.content_type == candidate.resume.declared_media_type
        return
    pytest.fail("no listing had a resume")


async def test_retries_honour_retry_after(adapters: Adapters) -> None:
    adapters.state.faults = FaultConfig(burst_429=3, retry_after_seconds=2)
    page = await adapters.naukri.search(EVERYTHING, None)
    assert page.profile_ids
    assert adapters.sleeps.delays == [2.0, 2.0, 2.0]


async def test_persistent_5xx_becomes_unavailable(adapters: Adapters) -> None:
    adapters.state.faults = FaultConfig(error_rate=1.0)
    with pytest.raises(ProviderUnavailableError):
        await adapters.linkedin.search(EVERYTHING, None)
    assert len(adapters.sleeps.delays) == 3  # four attempts, three waits
    assert all(0 < d <= 4 * 1.25 for d in adapters.sleeps.delays)


async def test_auth_failure_is_not_retried(adapters: Adapters) -> None:
    adapters.state.faults = FaultConfig(auth_fail=True)
    before = adapters.state.requests_served
    with pytest.raises(ProviderAuthError):
        await adapters.naukri.search(EVERYTHING, None)
    assert adapters.state.requests_served - before == 1
    assert adapters.sleeps.delays == []


async def test_missing_profile_is_not_found(adapters: Adapters) -> None:
    with pytest.raises(ProviderNotFoundError):
        await adapters.naukri.get_profile("NK-404404")


async def test_malformed_payload_raises_mapping_error_without_values(adapters: Adapters) -> None:
    scenario = SCENARIOS["malformed_payload"](11)
    adapters.state.dataset = scenario.dataset
    profile_id = scenario.expectations[0].profile_id
    raw = await adapters.naukri.get_profile(profile_id)
    with pytest.raises(MappingError) as info:
        adapters.naukri.to_sourced_candidate(raw)
    assert info.value.reason.startswith(("invalid_type:", "missing_field:"))
    assert "lots" not in info.value.reason


def test_webhook_parsing_matches_fake_push_shape(adapters: Adapters) -> None:
    import json

    naukri_body = fake_naukri.webhook_body(
        "e1", "JOB-1", [{"profileId": "NK-1"}, {"profileId": "NK-2", "jobRef": "JOB-2"}]
    )
    batch = adapters.naukri.parse_webhook(json.dumps(naukri_body).encode())
    assert batch.event_id == "e1"
    assert [(p.source_profile_id, p.job_ref) for p in batch.profiles] == [
        ("NK-1", "JOB-1"),
        ("NK-2", "JOB-2"),
    ]
    linkedin_body = fake_linkedin.webhook_body("e2", None, [{"id": "urn:li:person:x"}])
    batch = adapters.linkedin.parse_webhook(json.dumps(linkedin_body).encode())
    assert [(p.source_profile_id, p.job_ref) for p in batch.profiles] == [("urn:li:person:x", None)]


@pytest.mark.parametrize(
    "body", [b"not json", b"[]", b'{"eventId": ""}', b'{"eventId": "x", "profiles": [1]}']
)
def test_bad_webhook_bodies(adapters: Adapters, body: bytes) -> None:
    with pytest.raises(WebhookPayloadError):
        adapters.naukri.parse_webhook(body)
