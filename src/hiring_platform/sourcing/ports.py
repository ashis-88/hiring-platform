"""The source-provider port. One adapter per partner implements it; nothing else in the service
knows a partner's URLs, parameters or field names."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol, runtime_checkable

from hiring_platform.domain.enums import SourceProvider
from hiring_platform.sourcing.contract import ResumeRef, SourcedCandidateV1

type RawProfile = dict[str, Any]


@dataclass(frozen=True, slots=True)
class SourcingQuerySpec:
    keywords: tuple[str, ...]
    locations: tuple[str, ...]
    min_years: Decimal | None
    max_years: Decimal | None


@dataclass(frozen=True, slots=True)
class SearchPage:
    profile_ids: tuple[str, ...]
    next_cursor: str | None


@dataclass(frozen=True, slots=True)
class ResumeFile:
    content: bytes
    content_type: str | None
    filename: str | None


@dataclass(frozen=True, slots=True)
class WebhookProfile:
    payload: RawProfile
    source_profile_id: str | None
    job_ref: str | None


@dataclass(frozen=True, slots=True)
class WebhookBatch:
    event_id: str
    profiles: tuple[WebhookProfile, ...]


@runtime_checkable
class SourceProviderPort(Protocol):
    provider: SourceProvider

    async def search(self, query: SourcingQuerySpec, cursor: str | None) -> SearchPage: ...

    async def get_profile(self, source_profile_id: str) -> RawProfile: ...

    async def download_resume(self, ref: ResumeRef) -> ResumeFile: ...

    def to_sourced_candidate(self, raw: RawProfile) -> SourcedCandidateV1: ...

    def source_profile_id_of(self, raw: RawProfile) -> str | None: ...

    def parse_webhook(self, body: bytes) -> WebhookBatch: ...
