"""Naukri-style partner API (interim shape until the partner contract is agreed).

- Auth: ``X-Api-Key`` header.
- Search: ``GET /naukri/v1/search`` with ``keywords``, ``location``, ``minExp``, ``maxExp``,
  ``cursor`` and ``pageSize``; returns ``results`` and an opaque ``nextCursor``.
- Profile: ``GET /naukri/v1/profiles/{profileId}``.
- Resume: ``GET /naukri/v1/resumes/{resumeId}``.
- Push: ``{"eventId", "eventType", "jobRef", "profiles": [...]}``.
"""

import base64
import hmac
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response

from fake_sources import resumes
from fake_sources.dataset import NAUKRI, Listing, resume_id_for
from fake_sources.faults import apply_faults
from fake_sources.providers.search import filtered
from fake_sources.state import FakeState, get_state

router = APIRouter(prefix="/naukri/v1", tags=["naukri"])


def render_profile(listing: Listing, base_url: str) -> dict[str, Any]:
    if listing.raw_override is not None:
        return listing.raw_override
    p = listing.person
    years, months = divmod(p.experience_months, 12)
    profile: dict[str, Any] = {
        "profileId": listing.profile_id,
        "name": p.full_name,
        "emailId": p.email,
        "mobile": f"{p.mobile[:5]} {p.mobile[5:]}" if p.mobile else None,
        "currentLocation": p.city,
        "preferredLocations": list(p.preferred_cities),
        "totalExperience": {"years": years, "months": months},
        "currentDesignation": p.title,
        "currentEmployer": p.employer,
        "keySkills": ", ".join(p.skills),
        "noticePeriod": "Immediate" if p.notice_days == 0 else f"{p.notice_days} Days",
        "expectedCtc": {"amount": p.expected_ctc, "currency": "INR"},
        "education": [
            {"degree": degree, "institute": institute, "year": year}
            for degree, institute, year in p.education
        ],
        "resume": None,
        "lastModified": p.last_modified.isoformat().replace("+00:00", "Z"),
        "profileUrl": f"{base_url}/naukri/profile/{listing.profile_id}",
    }
    if p.resume_format is not None:
        profile["resume"] = {
            "fileName": resumes.filename(p, p.resume_format),
            "mimeType": resumes.MEDIA_TYPES[p.resume_format],
            "resumeId": resume_id_for(NAUKRI, p),
        }
    if listing.job_ref is not None:
        profile["jobRef"] = listing.job_ref
    return profile


def summary(listing: Listing) -> dict[str, Any]:
    p = listing.person
    years, months = divmod(p.experience_months, 12)
    return {
        "profileId": listing.profile_id,
        "name": p.full_name,
        "currentDesignation": p.title,
        "currentLocation": p.city,
        "totalExperience": {"years": years, "months": months},
    }


def webhook_body(
    event_id: str, job_ref: str | None, profiles: list[dict[str, Any]]
) -> dict[str, Any]:
    return {
        "eventId": event_id,
        "eventType": "application.created",
        "jobRef": job_ref,
        "profiles": profiles,
    }


async def authorize(
    state: Annotated[FakeState, Depends(get_state)],
    x_api_key: Annotated[str | None, Header(alias="X-Api-Key")] = None,
) -> FakeState:
    await apply_faults(state, NAUKRI)
    if x_api_key is None or not hmac.compare_digest(x_api_key, state.settings.naukri_api_key):
        raise HTTPException(status_code=401, detail={"error": "INVALID_API_KEY"})
    return state


Authorized = Annotated[FakeState, Depends(authorize)]


def _encode(offset: int) -> str:
    return base64.urlsafe_b64encode(f"o:{offset}".encode()).decode()


def _decode(cursor: str | None) -> int:
    if not cursor:
        return 0
    try:
        text = base64.urlsafe_b64decode(cursor.encode()).decode()
        if not text.startswith("o:"):
            raise ValueError(cursor)
        return int(text[2:])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"error": "INVALID_CURSOR"}) from exc


@router.get("/search")
async def search(
    state: Authorized,
    keywords: str | None = None,
    location: str | None = None,
    min_exp: Annotated[Decimal | None, Query(alias="minExp", ge=0, le=70)] = None,
    max_exp: Annotated[Decimal | None, Query(alias="maxExp", ge=0, le=70)] = None,
    cursor: str | None = None,
    page_size: Annotated[int, Query(alias="pageSize", ge=1, le=100)] = 20,
) -> dict[str, Any]:
    results = filtered(
        state.dataset.ordered(NAUKRI),
        keywords=keywords,
        locations=location,
        min_years=min_exp,
        max_years=max_exp,
    )
    offset = _decode(cursor)
    page = results[offset : offset + page_size]
    next_offset = offset + len(page)
    return {
        "results": [summary(item) for item in page],
        "nextCursor": _encode(next_offset) if next_offset < len(results) else None,
        "total": len(results),
    }


@router.get("/profiles/{profile_id}")
async def profile(profile_id: str, state: Authorized) -> dict[str, Any]:
    listing = state.dataset.get(NAUKRI, profile_id)
    if listing is None:
        raise HTTPException(status_code=404, detail={"error": "PROFILE_NOT_FOUND"})
    return render_profile(listing, state.settings.public_base_url)


@router.get("/resumes/{resume_id}")
async def resume(resume_id: str, state: Authorized) -> Response:
    blob = state.dataset.resume(NAUKRI, resume_id)
    if blob is None:
        raise HTTPException(status_code=404, detail={"error": "RESUME_NOT_FOUND"})
    return Response(
        content=blob.content,
        media_type=blob.media_type,
        headers={"Content-Disposition": f'attachment; filename="{blob.filename}"'},
    )
