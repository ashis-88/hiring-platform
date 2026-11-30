"""Property 1: normalization is idempotent (Requirement 5.5)."""

from hypothesis import given

from hiring_platform.ingestion.normalize import normalize
from hiring_platform.sourcing.contract import SourcedCandidateV1
from tests.properties.strategies import TODAY, sourced_candidates


@given(sourced_candidates())
def test_normalize_is_idempotent(candidate: SourcedCandidateV1) -> None:
    once = normalize(candidate, today=TODAY)
    assert normalize(once, today=TODAY) == once


@given(sourced_candidates())
def test_normalized_output_is_still_a_valid_contract(candidate: SourcedCandidateV1) -> None:
    once = normalize(candidate, today=TODAY)
    assert SourcedCandidateV1.model_validate(once.model_dump()) == once
