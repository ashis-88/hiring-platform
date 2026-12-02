"""Connector ports (design §12.1).

The existing :class:`~hiring_platform.sourcing.ports.SourceProviderPort` already covers candidate
search (``search``), profile fetch (``get_profile``), CV fetch (``download_resume``) and applicant
webhook intake (``parse_webhook``); the pipeline, poller and CV fetcher keep using it unchanged.
This module adds what a production partner connector must also offer:

- :class:`JobPostSyncPort`: publish, update and close a job on the board;
- :class:`ReconciliationListingPort`: list provider-side applicants and profiles for a window;
- :class:`ConnectorDescriptor`: what the adapter is (``partner`` or ``fake``) and which contract
  version it speaks, so the selector can refuse fakes in staging and production.

Every failure is a :class:`~hiring_platform.sourcing.errors.ProviderError` whose ``error_class``
is ``retryable``, ``permanent``, ``quota`` or ``auth``.
"""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Literal, Protocol, runtime_checkable
from uuid import UUID

from hiring_platform.domain.enums import SourceProvider
from hiring_platform.sourcing.ports import SourceProviderPort

type ConnectorKind = Literal["partner", "fake"]
type CertificationStatus = Literal["uncertified", "certified"]


@dataclass(frozen=True, slots=True)
class ConnectorDescriptor:
    provider: SourceProvider
    #: ``partner``: an official partner API adapter. ``fake``: talks to Fake_Sources (the interim
    #: contract) and is refused in staging and production.
    kind: ConnectorKind
    name: str
    contract_id: str
    contract_version: str
    certification: CertificationStatus


@runtime_checkable
class DescribedConnector(Protocol):
    descriptor: ConnectorDescriptor


class JobPostAction(StrEnum):
    PUBLISH = "publish"
    UPDATE = "update"
    CLOSE = "close"


@dataclass(frozen=True, slots=True)
class JobPosting:
    """A job opening in provider-neutral terms. The adapter maps it to the partner's fields."""

    job_id: UUID
    #: Our stable reference sent to the board (``hp-{job_id}``); boards echo it back.
    external_id: str
    title: str
    description: str
    company_name: str
    location: str
    seniority: str | None
    provider_job_ref: str | None = None


@dataclass(frozen=True, slots=True)
class JobPostResult:
    action: JobPostAction
    #: The board's identifier for the posting, when it returned one.
    provider_job_ref: str | None
    #: The board's own status word, verbatim (``202``, ``LISTED``, ``CLOSED``...), for the operator.
    provider_status: str | None
    #: Boards such as LinkedIn accept the job asynchronously and return a task to poll.
    accepted_async: bool


@runtime_checkable
class JobPostSyncPort(Protocol):
    async def publish_job(self, posting: JobPosting) -> JobPostResult: ...

    async def update_job(self, posting: JobPosting) -> JobPostResult: ...

    async def close_job(self, posting: JobPosting) -> JobPostResult: ...


class ReconciliationSubject(StrEnum):
    APPLICANT = "applicant"
    PROFILE = "profile"


@dataclass(frozen=True, slots=True)
class ProviderRecordRef:
    """One provider-side record seen during reconciliation: identifiers and timestamps only."""

    source_profile_id: str
    provider_job_ref: str | None
    last_modified: datetime | None


@dataclass(frozen=True, slots=True)
class ProviderRecordPage:
    items: tuple[ProviderRecordRef, ...]
    next_cursor: str | None


@runtime_checkable
class ReconciliationListingPort(Protocol):
    def supports_listing(self, subject: ReconciliationSubject) -> bool: ...

    async def list_records(
        self,
        subject: ReconciliationSubject,
        window_start: datetime,
        window_end: datetime,
        cursor: str | None,
    ) -> ProviderRecordPage: ...


@runtime_checkable
class PartnerConnectorPort(
    SourceProviderPort, JobPostSyncPort, ReconciliationListingPort, Protocol
):
    """Everything a production job-board connector implements."""

    descriptor: ConnectorDescriptor


__all__ = [
    "CertificationStatus",
    "ConnectorDescriptor",
    "ConnectorKind",
    "DescribedConnector",
    "JobPostAction",
    "JobPostResult",
    "JobPostSyncPort",
    "JobPosting",
    "PartnerConnectorPort",
    "ProviderRecordPage",
    "ProviderRecordRef",
    "ReconciliationListingPort",
    "ReconciliationSubject",
]
