"""LinkedIn adapter for the interim partner contract served by Fake_Sources. Local and test only.

The production LinkedIn connector is ``hiring_platform.connectors.linkedin``. LinkedIn profiles
carry no total-experience field, so the adapter passes positions through and normalization derives
experience from their date ranges.
"""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from hiring_platform.connectors.ports import ConnectorDescriptor
from hiring_platform.domain.enums import SourceProvider
from hiring_platform.security.secrets import SecretProviderPort
from hiring_platform.sourcing import mapping as m
from hiring_platform.sourcing.contract import (
    Education,
    Position,
    ResumeRef,
    SourcedCandidateV1,
    YearMonth,
)
from hiring_platform.sourcing.errors import MappingError, WebhookPayloadError
from hiring_platform.sourcing.http import ProviderHttp
from hiring_platform.sourcing.ports import (
    RawProfile,
    ResumeFile,
    SearchPage,
    SourcingQuerySpec,
    WebhookBatch,
    WebhookProfile,
)

PAGE_SIZE = 25


def _year_month(raw: dict[str, Any] | None, key: str) -> YearMonth | None:
    if raw is None:
        return None
    year = m.integer(raw, "year")
    if year is None:
        raise MappingError(f"missing_field:{key}.year")
    month = m.integer(raw, "month") or 1
    return m.build(lambda: YearMonth(year=year, month=month))


def _position(entry: dict[str, Any], start: YearMonth, end: YearMonth | None) -> Position:
    title, employer = m.text(entry, "title"), m.text(entry, "companyName")
    return m.build(lambda: Position(title=title, employer=employer, start=start, end=end))


def _education(entry: dict[str, Any]) -> Education:
    degree, institute = m.text(entry, "degreeName"), m.text(entry, "schoolName")
    year = m.integer(entry, "endYear")
    return m.build(lambda: Education(degree=degree, institute=institute, year=year))


class LinkedInAdapter:
    provider = SourceProvider.LINKEDIN
    # The Fake_Sources interim contract: the selector refuses it in staging and production.
    descriptor = ConnectorDescriptor(
        provider=SourceProvider.LINKEDIN,
        kind="fake",
        name="linkedin-interim-fake-sources",
        contract_id="linkedin.interim",
        contract_version="interim",
        certification="uncertified",
    )

    def __init__(
        self,
        http: ProviderHttp,
        *,
        base_url: str,
        secrets: SecretProviderPort,
        api_token_secret: str,
    ) -> None:
        self._http = http
        self._base = base_url.rstrip("/")
        self._token: Callable[[], str] = lambda: secrets.get(api_token_secret).reveal()

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token()}", "Accept": "application/json"}

    async def search(self, query: SourcingQuerySpec, cursor: str | None) -> SearchPage:
        start = int(cursor) if cursor and cursor.isdigit() else 0
        params: dict[str, Any] = {"start": start, "count": PAGE_SIZE}
        if query.keywords:
            params["keywords"] = ",".join(query.keywords)
        if query.locations:
            params["locations"] = ",".join(query.locations)
        if query.min_years is not None:
            params["minYears"] = str(query.min_years)
        if query.max_years is not None:
            params["maxYears"] = str(query.max_years)
        response = await self._http.request(
            "GET", f"{self._base}/talentSearch", params=params, headers=self._headers()
        )
        body = response.json()
        elements = body.get("elements") if isinstance(body, dict) else None
        paging = body.get("paging") if isinstance(body, dict) else None
        if not isinstance(elements, list) or not isinstance(paging, dict):
            raise MappingError("invalid_search_response")
        ids = tuple(
            item["id"]
            for item in elements
            if isinstance(item, dict) and isinstance(item.get("id"), str)
        )
        total = paging.get("total")
        next_start = start + len(elements)
        has_more = isinstance(total, int) and next_start < total and len(elements) > 0
        return SearchPage(ids, str(next_start) if has_more else None)

    async def get_profile(self, source_profile_id: str) -> RawProfile:
        response = await self._http.request(
            "GET", f"{self._base}/people/{source_profile_id}", headers=self._headers()
        )
        body = response.json()
        if not isinstance(body, dict):
            raise MappingError("invalid_profile_response")
        return body

    async def download_resume(self, ref: ResumeRef) -> ResumeFile:
        response = await self._http.request(
            "GET",
            f"{self._base}/attachments/{ref.provider_resume_id}",
            headers={"Authorization": f"Bearer {self._token()}"},
        )
        content_type = response.headers.get("content-type", "").split(";")[0].strip() or None
        return ResumeFile(response.content, content_type, ref.filename)

    def source_profile_id_of(self, raw: RawProfile) -> str | None:
        value = raw.get("id")
        return value if isinstance(value, str) and value.strip() else None

    def to_sourced_candidate(self, raw: RawProfile) -> SourcedCandidateV1:
        profile_id = m.text(raw, "id", required=True)
        first = m.text(raw, "firstName") or ""
        last = m.text(raw, "lastName") or ""
        full_name = f"{first} {last}".strip()
        if not full_name:
            raise MappingError("missing_field:firstName")

        positions: list[Position] = []
        for entry in m.objects(raw, "positions"):
            start = _year_month(m.obj(entry, "startDate"), "startDate")
            if start is None:
                continue
            end = _year_month(m.obj(entry, "endDate"), "endDate")
            positions.append(_position(entry, start, end))
        current = next((p for p in positions if p.end is None), positions[0] if positions else None)

        phones = tuple(
            number
            for entry in m.objects(raw, "phoneNumbers")
            if (number := m.text(entry, "number")) is not None
        )
        location = m.obj(raw, "location")
        education = tuple(_education(entry) for entry in m.objects(raw, "educations"))
        skills = tuple(
            name for entry in m.objects(raw, "skills") if (name := m.text(entry, "name"))
        )

        attachment = m.obj(raw, "resumeAttachment")
        resume = None
        if attachment is not None:
            attachment_id = m.text(attachment, "attachmentId", required=True)
            resume = m.build(
                lambda: ResumeRef(
                    provider_resume_id=attachment_id or "",
                    filename=m.text(attachment, "fileName"),
                    declared_media_type=m.text(attachment, "mimeType"),
                )
            )

        modified_ms = m.integer(raw, "lastModifiedAt")
        last_modified = (
            datetime.fromtimestamp(modified_ms / 1000, UTC) if modified_ms is not None else None
        )
        email = m.text(raw, "emailAddress")
        return m.build(
            lambda: SourcedCandidateV1(
                provider=self.provider,
                source_profile_id=profile_id or "",
                full_name=full_name,
                profile_url=m.text(raw, "publicProfileUrl"),
                emails=(email,) if email else (),
                phones=phones,
                current_location=m.text(location, "city") if location else None,
                positions=tuple(positions),
                current_title=current.title if current else None,
                current_employer=current.employer if current else None,
                skills=skills,
                education=education,
                resume=resume,
                provider_job_ref=m.text(raw, "jobPostingUrn"),
                last_modified=last_modified,
            )
        )

    def parse_webhook(self, body: bytes) -> WebhookBatch:
        payload = m.load_json_object(body)
        event_id = payload.get("id")
        applicants = payload.get("applicants")
        batch_ref = payload.get("jobPostingUrn")
        if not isinstance(event_id, str) or not event_id.strip() or len(event_id) > 255:
            raise WebhookPayloadError("id is missing")
        if not isinstance(applicants, list) or not all(isinstance(a, dict) for a in applicants):
            raise WebhookPayloadError("applicants must be a list of objects")
        if batch_ref is not None and not isinstance(batch_ref, str):
            raise WebhookPayloadError("jobPostingUrn must be a string")
        return WebhookBatch(
            event_id=event_id,
            profiles=tuple(
                WebhookProfile(
                    payload=applicant,
                    source_profile_id=self.source_profile_id_of(applicant),
                    job_ref=(
                        ref
                        if isinstance(ref := applicant.get("jobPostingUrn"), str) and ref.strip()
                        else batch_ref
                    ),
                )
                for applicant in applicants
            ),
        )
