"""The production partner connector, driven entirely by a :class:`PartnerContract`.

It implements the existing source-provider port (search, profile fetch, CV fetch, webhook parsing
and mapping to ``sourced-candidate-v1``) plus job post sync and reconciliation listing. It knows no
partner field names: those live in the contract file. ``naukri.py`` and ``linkedin.py`` only
choose the default contract and auth scheme.
"""

from datetime import datetime
from typing import Any

import httpx

from hiring_platform.connectors import mapping as cm
from hiring_platform.connectors.contract import (
    JobPostOperation,
    LoadedContract,
    ListingSpec,
    PaginationSpec,
)
from hiring_platform.connectors.paths import get_path, set_path
from hiring_platform.connectors.ports import (
    ConnectorDescriptor,
    JobPostAction,
    JobPosting,
    JobPostResult,
    ProviderRecordPage,
    ProviderRecordRef,
    ReconciliationSubject,
)
from hiring_platform.connectors.transport import PartnerTransport
from hiring_platform.domain.enums import SourceProvider
from hiring_platform.sourcing import mapping as m
from hiring_platform.sourcing.contract import ResumeRef, SourcedCandidateV1
from hiring_platform.sourcing.errors import MappingError, ProviderRequestError, WebhookPayloadError
from hiring_platform.sourcing.ports import (
    RawProfile,
    ResumeFile,
    SearchPage,
    SourcingQuerySpec,
    WebhookBatch,
    WebhookProfile,
)


def _json(response: httpx.Response, what: str) -> Any:
    if not response.content:
        return {}
    try:
        return response.json()
    except ValueError:
        raise MappingError(f"invalid_{what}_response") from None


def _page_params(
    pagination: PaginationSpec, page_size: int, page_size_param: str | None, cursor: str | None
) -> tuple[dict[str, Any], int]:
    params: dict[str, Any] = {}
    start = 0
    if page_size_param:
        params[page_size_param] = page_size
    if pagination.kind == "cursor" and cursor and pagination.cursor_param:
        params[pagination.cursor_param] = cursor
    elif pagination.kind == "offset" and pagination.start_param and pagination.count_param:
        start = int(cursor) if cursor and cursor.isdigit() else 0
        params[pagination.start_param] = start
        params[pagination.count_param] = page_size
    return params, start


def _next_cursor(
    pagination: PaginationSpec, body: Any, start: int, received: int, page_size: int
) -> str | None:
    if pagination.kind == "cursor" and pagination.next_cursor_path:
        value = get_path(body, pagination.next_cursor_path)
        return value if isinstance(value, str) and value else None
    if pagination.kind == "offset":
        if received == 0:
            return None
        next_start = start + received
        if pagination.total_path:
            total = get_path(body, pagination.total_path)
            return str(next_start) if isinstance(total, int) and next_start < total else None
        return str(next_start) if received >= page_size else None
    return None


def _items(body: Any, path: str, what: str) -> list[Any]:
    items = get_path(body, path)
    if not isinstance(items, list):
        raise MappingError(f"invalid_{what}_response")
    return items


def _identifier(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return None


class PartnerConnector:
    def __init__(
        self, *, provider: SourceProvider, loaded: LoadedContract, transport: PartnerTransport
    ) -> None:
        contract = loaded.contract
        if contract.provider is not provider:
            raise ValueError("contract provider does not match the connector")
        self.provider = provider
        self.loaded = loaded
        self.contract = contract
        self.transport = transport
        self.descriptor = ConnectorDescriptor(
            provider=provider,
            kind="partner",
            name=f"{provider.value}-partner",
            contract_id=contract.contract_id,
            contract_version=contract.version,
            certification=contract.certification.status,
        )

    # --- candidate search -------------------------------------------------------------------

    async def search(self, query: SourcingQuerySpec, cursor: str | None) -> SearchPage:
        spec = self.contract.search
        if spec is None:
            raise ProviderRequestError(
                f"{self.provider.value} contract has no search operation",
                code="operation_not_in_contract",
            )
        params, start = _page_params(spec.pagination, spec.page_size, spec.page_size_param, cursor)
        sep = spec.list_separator
        names = spec.params
        if names.keywords and query.keywords:
            params[names.keywords] = sep.join(query.keywords)
        if names.locations and query.locations:
            params[names.locations] = sep.join(query.locations)
        if names.min_years and query.min_years is not None:
            params[names.min_years] = str(query.min_years)
        if names.max_years and query.max_years is not None:
            params[names.max_years] = str(query.max_years)
        response = await self.transport.call("search", spec.endpoint, params=params)
        body = _json(response, "search")
        items = _items(body, spec.items_path, "search")
        ids = tuple(
            identifier
            for item in items
            if (identifier := _identifier(get_path(item, spec.id_path))) is not None
        )
        return SearchPage(
            ids, _next_cursor(spec.pagination, body, start, len(items), spec.page_size)
        )

    # --- profile and CV fetch ---------------------------------------------------------------

    async def get_profile(self, source_profile_id: str) -> RawProfile:
        spec = self.contract.profile
        response = await self.transport.call(
            "profile", spec.endpoint, path_values={"profile_id": source_profile_id}
        )
        body = _json(response, "profile")
        profile = get_path(body, spec.envelope_path) if spec.envelope_path else body
        if not isinstance(profile, dict):
            raise MappingError("invalid_profile_response")
        return profile

    async def download_resume(self, ref: ResumeRef) -> ResumeFile:
        spec = self.contract.cv
        if spec is None:
            raise ProviderRequestError(
                f"{self.provider.value} contract has no CV operation",
                code="operation_not_in_contract",
            )
        response = await self.transport.call(
            "cv", spec.endpoint, path_values={"resume_id": ref.provider_resume_id}, accept="*/*"
        )
        content_type = response.headers.get("content-type", "").split(";")[0].strip() or None
        return ResumeFile(response.content, content_type, ref.filename)

    # --- mapping ----------------------------------------------------------------------------

    def source_profile_id_of(self, raw: RawProfile) -> str | None:
        return _identifier(get_path(raw, self.contract.profile.fields.source_profile_id))

    def to_sourced_candidate(self, raw: RawProfile) -> SourcedCandidateV1:
        return cm.to_sourced_candidate(self.provider, self.contract.profile.fields, raw)

    # --- applicant webhook intake -----------------------------------------------------------

    def parse_webhook(self, body: bytes) -> WebhookBatch:
        spec = self.contract.webhook
        if spec is None:
            raise WebhookPayloadError(f"{self.provider.value} contract defines no webhook")
        payload = m.load_json_object(body)
        event_id = _identifier(get_path(payload, spec.event_id_path))
        if event_id is None or len(event_id) > 255:
            raise WebhookPayloadError("event id is missing")
        items = get_path(payload, spec.items_path)
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise WebhookPayloadError("applicants must be a list of objects")
        batch_ref = get_path(payload, spec.batch_job_ref_path) if spec.batch_job_ref_path else None
        if batch_ref is not None and not isinstance(batch_ref, str):
            raise WebhookPayloadError("the batch job reference must be a string")
        profiles: list[WebhookProfile] = []
        for item in items:
            profile = get_path(item, spec.item_profile_path) if spec.item_profile_path else item
            if not isinstance(profile, dict):
                raise WebhookPayloadError("an applicant has no profile object")
            item_ref = get_path(item, spec.item_job_ref_path) if spec.item_job_ref_path else None
            job_ref = item_ref if isinstance(item_ref, str) and item_ref.strip() else batch_ref
            profiles.append(
                WebhookProfile(
                    payload=profile,
                    source_profile_id=self.source_profile_id_of(profile),
                    job_ref=job_ref,
                )
            )
        return WebhookBatch(event_id=event_id, profiles=tuple(profiles))

    # --- job post sync ----------------------------------------------------------------------

    async def publish_job(self, posting: JobPosting) -> JobPostResult:
        return await self._job_operation(JobPostAction.PUBLISH, posting)

    async def update_job(self, posting: JobPosting) -> JobPostResult:
        return await self._job_operation(JobPostAction.UPDATE, posting)

    async def close_job(self, posting: JobPosting) -> JobPostResult:
        return await self._job_operation(JobPostAction.CLOSE, posting)

    def supports_job_action(self, action: JobPostAction) -> bool:
        return self._job_spec(action) is not None

    def _job_spec(self, action: JobPostAction) -> JobPostOperation | None:
        spec = self.contract.job_posts
        if spec is None:
            return None
        return {
            JobPostAction.PUBLISH: spec.create,
            JobPostAction.UPDATE: spec.update,
            JobPostAction.CLOSE: spec.close,
        }[action]

    async def _job_operation(self, action: JobPostAction, posting: JobPosting) -> JobPostResult:
        spec = self.contract.job_posts
        operation = self._job_spec(action)
        if spec is None or operation is None:
            raise ProviderRequestError(
                f"{self.provider.value} contract has no job {action.value} operation",
                code="operation_not_in_contract",
            )
        body: dict[str, Any] = {}
        for field_name, path in spec.fields.items():
            value = getattr(posting, field_name)
            if value is not None:
                set_path(body, path, value)
        for path, value in operation.constants.items():
            set_path(body, path, value)
        path_values = {"external_id": posting.external_id}
        if posting.provider_job_ref:
            path_values["provider_job_ref"] = posting.provider_job_ref
        response = await self.transport.call(
            f"job_post_{action.value}",
            operation.endpoint,
            path_values=path_values,
            json_body=body if operation.endpoint.method != "GET" else None,
        )
        result = _json(response, "job_post")
        status_value = get_path(result, spec.status_path) if spec.status_path else None
        status = None if status_value is None else str(status_value)[:64]
        if status is not None and status in spec.error_statuses:
            raise ProviderRequestError(
                f"{self.provider.value} rejected the job {action.value}",
                code=f"job_post_rejected_{status}"[:64],
            )
        provider_ref = (
            _identifier(get_path(result, spec.provider_ref_path))
            if spec.provider_ref_path
            else None
        )
        return JobPostResult(
            action=action,
            provider_job_ref=provider_ref or posting.provider_job_ref,
            provider_status=status,
            accepted_async=status is not None and status in spec.async_statuses,
        )

    # --- reconciliation listing -------------------------------------------------------------

    def supports_listing(self, subject: ReconciliationSubject) -> bool:
        return subject.value in self.contract.listings

    async def list_records(
        self,
        subject: ReconciliationSubject,
        window_start: datetime,
        window_end: datetime,
        cursor: str | None,
    ) -> ProviderRecordPage:
        spec: ListingSpec | None = next(
            (found for key, found in self.contract.listings.items() if key == subject.value), None
        )
        if spec is None:
            raise ProviderRequestError(
                f"{self.provider.value} contract cannot list {subject.value} records",
                code="operation_not_in_contract",
            )
        params, start = _page_params(spec.pagination, spec.page_size, spec.page_size_param, cursor)
        params[spec.window_start_param] = cm.format_timestamp(window_start, spec.time_format)
        if spec.window_end_param:
            params[spec.window_end_param] = cm.format_timestamp(window_end, spec.time_format)
        response = await self.transport.call(f"list_{subject.value}", spec.endpoint, params=params)
        body = _json(response, "listing")
        items = _items(body, spec.items_path, "listing")
        refs: list[ProviderRecordRef] = []
        for item in items:
            identifier = _identifier(get_path(item, spec.id_path))
            if identifier is None:
                raise MappingError("missing_field:listing.id")
            job_ref = get_path(item, spec.job_ref_path) if spec.job_ref_path else None
            modified = (
                cm.timestamp(
                    get_path(item, spec.last_modified_path),
                    spec.last_modified_format,
                    "listing.last_modified",
                )
                if spec.last_modified_path
                else None
            )
            refs.append(
                ProviderRecordRef(
                    source_profile_id=identifier[:255],
                    provider_job_ref=_identifier(job_ref),
                    last_modified=modified,
                )
            )
        return ProviderRecordPage(
            tuple(refs), _next_cursor(spec.pagination, body, start, len(items), spec.page_size)
        )
