"""LinkedIn-style partner API (interim shape until the partner contract is agreed).

- Auth: ``Authorization: Bearer <token>``.
- Search: ``GET /linkedin/v2/talentSearch`` with ``keywords``, ``locations``, ``minYears``,
  ``maxYears``, ``start`` and ``count``; offset paging with ``paging.total``.
- Profile: ``GET /linkedin/v2/people/{id}``. There is no total-experience field; consumers derive
  it from ``positions``.
- Attachment: ``GET /linkedin/v2/attachments/{attachmentId}``.
- Push: ``{"id", "type": "JOB_APPLICATION", "jobPostingUrn", "applicants": [...]}``.
"""

import hmac
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response

from fake_sources import resumes
from fake_sources.dataset import LINKEDIN, Listing, resume_id_for
from fake_sources.faults import apply_faults
from fake_sources.providers.search import filtered
from fake_sources.state import FakeState, get_state

router = APIRouter(prefix="/linkedin/v2", tags=["linkedin"])


def _ym(value: tuple[int, int] | None) -> dict[str, int] | None:
    return None if value is None else {"year": value[0], "month": value[1]}


def render_profile(listing: Listing, base_url: str) -> dict[str, Any]:
    if listing.raw_override is not None:
        return listing.raw_override
    p = listing.person
    profile: dict[str, Any] = {
        "id": listing.profile_id,
        "firstName": p.first_name,
        "lastName": p.last_name,
        "emailAddress": p.email,
        "phoneNumbers": (
            [{"type": "MOBILE", "number": f"+91 {p.mobile[:5]} {p.mobile[5:]}"}] if p.mobile else []
        ),
        "location": {"city": p.city, "country": "IN"},
        "headline": f"{p.title} at {p.employer}",
        "positions": [
            {
                "title": job.title,
                "companyName": job.company,
                "startDate": _ym(job.start),
                "endDate": _ym(job.end),
            }
            for job in p.jobs
        ],
        "skills": [{"name": skill} for skill in p.skills],
        "educations": [
            {"schoolName": institute, "degreeName": degree, "endYear": year}
            for degree, institute, year in p.education
        ],
        "resumeAttachment": None,
        "lastModifiedAt": int(p.last_modified.timestamp() * 1000),
        "publicProfileUrl": f"{base_url}/linkedin/in/{p.key.lower()}",
    }
    if p.resume_format is not None:
        profile["resumeAttachment"] = {
            "attachmentId": resume_id_for(LINKEDIN, p),
            "fileName": resumes.filename(p, p.resume_format),
            "mimeType": resumes.MEDIA_TYPES[p.resume_format],
        }
    if listing.job_ref is not None:
        profile["jobPostingUrn"] = listing.job_ref
    return profile


def summary(listing: Listing) -> dict[str, Any]:
    p = listing.person
    return {
        "id": listing.profile_id,
        "firstName": p.first_name,
        "lastName": p.last_name,
        "headline": f"{p.title} at {p.employer}",
    }


def webhook_body(
    event_id: str, job_ref: str | None, profiles: list[dict[str, Any]]
) -> dict[str, Any]:
    return {
        "id": event_id,
        "type": "JOB_APPLICATION",
        "jobPostingUrn": job_ref,
        "applicants": profiles,
    }


async def authorize(
    state: Annotated[FakeState, Depends(get_state)],
    authorization: Annotated[str | None, Header()] = None,
) -> FakeState:
    await apply_faults(state, LINKEDIN)
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(
        token, state.settings.linkedin_api_token
    ):
        raise HTTPException(
            status_code=401, detail={"serviceErrorCode": 65600, "message": "Invalid access token"}
        )
    return state


Authorized = Annotated[FakeState, Depends(authorize)]


@router.get("/talentSearch")
async def search(
    state: Authorized,
    keywords: str | None = None,
    locations: str | None = None,
    min_years: Annotated[Decimal | None, Query(alias="minYears", ge=0, le=70)] = None,
    max_years: Annotated[Decimal | None, Query(alias="maxYears", ge=0, le=70)] = None,
    start: Annotated[int, Query(ge=0, le=100_000)] = 0,
    count: Annotated[int, Query(ge=1, le=100)] = 25,
) -> dict[str, Any]:
    results = filtered(
        state.dataset.ordered(LINKEDIN),
        keywords=keywords,
        locations=locations,
        min_years=min_years,
        max_years=max_years,
    )
    page = results[start : start + count]
    return {
        "elements": [summary(item) for item in page],
        "paging": {"start": start, "count": len(page), "total": len(results)},
    }


@router.get("/people/{person_id}")
async def person(person_id: str, state: Authorized) -> dict[str, Any]:
    listing = state.dataset.get(LINKEDIN, person_id)
    if listing is None:
        raise HTTPException(
            status_code=404, detail={"serviceErrorCode": 404, "message": "Not found"}
        )
    return render_profile(listing, state.settings.public_base_url)


@router.get("/attachments/{attachment_id}")
async def attachment(attachment_id: str, state: Authorized) -> Response:
    blob = state.dataset.resume(LINKEDIN, attachment_id)
    if blob is None:
        raise HTTPException(
            status_code=404, detail={"serviceErrorCode": 404, "message": "Not found"}
        )
    return Response(
        content=blob.content,
        media_type=blob.media_type,
        headers={"Content-Disposition": f'attachment; filename="{blob.filename}"'},
    )
