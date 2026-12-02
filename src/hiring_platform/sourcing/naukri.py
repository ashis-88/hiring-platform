"""Naukri adapter for the interim partner contract served by Fake_Sources. Local and test only.

The production Naukri connector is ``hiring_platform.connectors.naukri``, driven by a partner
contract file; this adapter and ``fake_sources/providers/naukri.py`` stay as the local fake.
"""

from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from typing import Any

from hiring_platform.connectors.ports import ConnectorDescriptor
from hiring_platform.domain.enums import SourceProvider
from hiring_platform.security.secrets import SecretProviderPort
from hiring_platform.sourcing import mapping as m
from hiring_platform.sourcing.contract import (
    Compensation,
    Education,
    ResumeRef,
    SourcedCandidateV1,
    YearsMonths,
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

PAGE_SIZE = 20


def _parse_iso(value: str | None, key: str) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise MappingError(f"invalid_value:{key}") from exc
    if parsed.tzinfo is None:
        raise MappingError(f"invalid_value:{key}")
    return parsed


class NaukriAdapter:
    provider = SourceProvider.NAUKRI
    # The Fake_Sources interim contract: the selector refuses it in staging and production.
    descriptor = ConnectorDescriptor(
        provider=SourceProvider.NAUKRI,
        kind="fake",
        name="naukri-interim-fake-sources",
        contract_id="naukri.interim",
        contract_version="interim",
        certification="uncertified",
    )

    def __init__(
        self,
        http: ProviderHttp,
        *,
        base_url: str,
        secrets: SecretProviderPort,
        api_key_secret: str,
    ) -> None:
        self._http = http
        self._base = base_url.rstrip("/")
        self._api_key: Callable[[], str] = lambda: secrets.get(api_key_secret).reveal()

    def _headers(self) -> dict[str, str]:
        return {"X-Api-Key": self._api_key(), "Accept": "application/json"}

    async def search(self, query: SourcingQuerySpec, cursor: str | None) -> SearchPage:
        params: dict[str, Any] = {"pageSize": PAGE_SIZE}
        if query.keywords:
            params["keywords"] = ",".join(query.keywords)
        if query.locations:
            params["location"] = ",".join(query.locations)
        if query.min_years is not None:
            params["minExp"] = str(query.min_years)
        if query.max_years is not None:
            params["maxExp"] = str(query.max_years)
        if cursor:
            params["cursor"] = cursor
        response = await self._http.request(
            "GET", f"{self._base}/search", params=params, headers=self._headers()
        )
        body = response.json()
        results = body.get("results") if isinstance(body, dict) else None
        if not isinstance(results, list):
            raise MappingError("invalid_search_response")
        ids = tuple(
            item["profileId"]
            for item in results
            if isinstance(item, dict) and isinstance(item.get("profileId"), str)
        )
        next_cursor = body.get("nextCursor")
        return SearchPage(ids, next_cursor if isinstance(next_cursor, str) else None)

    async def get_profile(self, source_profile_id: str) -> RawProfile:
        response = await self._http.request(
            "GET", f"{self._base}/profiles/{source_profile_id}", headers=self._headers()
        )
        body = response.json()
        if not isinstance(body, dict):
            raise MappingError("invalid_profile_response")
        return body

    async def download_resume(self, ref: ResumeRef) -> ResumeFile:
        response = await self._http.request(
            "GET",
            f"{self._base}/resumes/{ref.provider_resume_id}",
            headers={"X-Api-Key": self._api_key()},
        )
        content_type = response.headers.get("content-type", "").split(";")[0].strip() or None
        return ResumeFile(response.content, content_type, ref.filename)

    def source_profile_id_of(self, raw: RawProfile) -> str | None:
        value = raw.get("profileId")
        return value if isinstance(value, str) and value.strip() else None

    def to_sourced_candidate(self, raw: RawProfile) -> SourcedCandidateV1:
        experience = m.obj(raw, "totalExperience")
        years_months = None
        if experience is not None:
            years = m.integer(experience, "years") or 0
            months = m.integer(experience, "months") or 0
            years, months = years + months // 12, months % 12
            years_months = m.build(lambda: YearsMonths(years=years, months=months))

        skills_text = m.text(raw, "keySkills")
        skills = tuple(s.strip() for s in (skills_text or "").split(",") if s.strip())

        ctc = m.obj(raw, "expectedCtc")
        compensation = None
        if ctc is not None and m.number(ctc, "amount") is not None:
            amount, currency = m.number(ctc, "amount"), m.text(ctc, "currency") or "INR"
            compensation = m.build(
                lambda: Compensation(amount=Decimal(str(amount)), currency=currency)
            )

        education = tuple(_education(entry) for entry in m.objects(raw, "education"))

        resume_obj = m.obj(raw, "resume")
        resume = None
        if resume_obj is not None:
            resume_id = m.text(resume_obj, "resumeId", required=True)
            resume = m.build(
                lambda: ResumeRef(
                    provider_resume_id=resume_id or "",
                    filename=m.text(resume_obj, "fileName"),
                    declared_media_type=m.text(resume_obj, "mimeType"),
                )
            )

        email = m.text(raw, "emailId")
        mobile = m.text(raw, "mobile")
        profile_id = m.text(raw, "profileId", required=True)
        name = m.text(raw, "name", required=True)
        return m.build(
            lambda: SourcedCandidateV1(
                provider=self.provider,
                source_profile_id=profile_id or "",
                full_name=name or "",
                profile_url=m.text(raw, "profileUrl"),
                emails=(email,) if email else (),
                phones=(mobile,) if mobile else (),
                current_location=m.text(raw, "currentLocation"),
                preferred_locations=tuple(m.strings(raw, "preferredLocations")),
                experience_years_months=years_months,
                current_title=m.text(raw, "currentDesignation"),
                current_employer=m.text(raw, "currentEmployer"),
                skills=skills,
                education=education,
                notice_period_text=m.text(raw, "noticePeriod"),
                expected_compensation=compensation,
                resume=resume,
                provider_job_ref=m.text(raw, "jobRef"),
                last_modified=_parse_iso(m.text(raw, "lastModified"), "lastModified"),
            )
        )

    def parse_webhook(self, body: bytes) -> WebhookBatch:
        payload = m.load_json_object(body)
        event_id = payload.get("eventId")
        profiles = payload.get("profiles")
        batch_ref = payload.get("jobRef")
        if not isinstance(event_id, str) or not event_id.strip() or len(event_id) > 255:
            raise WebhookPayloadError("eventId is missing")
        if not isinstance(profiles, list) or not all(isinstance(p, dict) for p in profiles):
            raise WebhookPayloadError("profiles must be a list of objects")
        if batch_ref is not None and not isinstance(batch_ref, str):
            raise WebhookPayloadError("jobRef must be a string")
        return WebhookBatch(
            event_id=event_id,
            profiles=tuple(
                WebhookProfile(
                    payload=profile,
                    source_profile_id=self.source_profile_id_of(profile),
                    job_ref=_job_ref(profile.get("jobRef")) or batch_ref,
                )
                for profile in profiles
            ),
        )


def _education(entry: dict[str, Any]) -> Education:
    degree, institute = m.text(entry, "degree"), m.text(entry, "institute")
    year = m.integer(entry, "year")
    return m.build(lambda: Education(degree=degree, institute=institute, year=year))


def _job_ref(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() else None
