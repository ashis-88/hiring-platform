"""Job-opening routes. Updates require ``If-Match`` with the version from the ``ETag``."""

import re
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Header, Query, Response

from hiring_platform.api.dependencies import ContainerDep, RecruiterActor
from hiring_platform.domain.enums import JobStatus
from hiring_platform.errors import DomainError
from hiring_platform.jobs.contracts import JobCreate, JobListOut, JobOut, JobUpdate, ProviderRefsIn

router = APIRouter(prefix="/jobs", tags=["jobs"])

_ETAG = re.compile(r'^(?:W/)?"?(\d{1,9})"?$')

IfMatch = Annotated[str | None, Header(alias="If-Match")]


def _etag(job: JobOut, response: Response) -> JobOut:
    response.headers["ETag"] = f'"{job.version}"'
    return job


def _parse_if_match(value: str | None, *, required: bool) -> int | None:
    if value is None:
        if required:
            raise DomainError(
                code="precondition_required",
                message="Send If-Match with the job opening's current ETag.",
                status_code=428,
            )
        return None
    match = _ETAG.fullmatch(value.strip())
    if match is None:
        raise DomainError(
            code="invalid_if_match", message="If-Match must be a job version ETag.", status_code=400
        )
    return int(match.group(1))


@router.post("", status_code=201, response_model=JobOut)
async def create_job(
    body: JobCreate, actor: RecruiterActor, container: ContainerDep, response: Response
) -> JobOut:
    job = await container.jobs.create(actor, body)
    response.headers["Location"] = f"{container.settings.api_v1_prefix}/jobs/{job.id}"
    return _etag(job, response)


@router.get("", response_model=JobListOut)
async def list_jobs(
    actor: RecruiterActor,
    container: ContainerDep,
    status: JobStatus | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
) -> JobListOut:
    return await container.jobs.list(actor, status=status, limit=limit, offset=offset)


@router.get("/{job_id}", response_model=JobOut)
async def get_job(
    job_id: UUID, actor: RecruiterActor, container: ContainerDep, response: Response
) -> JobOut:
    return _etag(await container.jobs.get(actor, job_id), response)


@router.patch("/{job_id}", response_model=JobOut)
async def update_job(
    job_id: UUID,
    body: JobUpdate,
    actor: RecruiterActor,
    container: ContainerDep,
    response: Response,
    if_match: IfMatch = None,
) -> JobOut:
    version = _parse_if_match(if_match, required=True)
    assert version is not None
    return _etag(await container.jobs.update(actor, job_id, version, body), response)


@router.post("/{job_id}/open", response_model=JobOut)
async def open_job(
    job_id: UUID,
    actor: RecruiterActor,
    container: ContainerDep,
    response: Response,
    if_match: IfMatch = None,
) -> JobOut:
    version = _parse_if_match(if_match, required=False)
    return _etag(await container.jobs.open(actor, job_id, version), response)


@router.post("/{job_id}/close", response_model=JobOut)
async def close_job(
    job_id: UUID,
    actor: RecruiterActor,
    container: ContainerDep,
    response: Response,
    if_match: IfMatch = None,
) -> JobOut:
    version = _parse_if_match(if_match, required=False)
    return _etag(await container.jobs.close(actor, job_id, version), response)


@router.put("/{job_id}/provider-refs", response_model=JobOut)
async def set_provider_refs(
    job_id: UUID,
    body: ProviderRefsIn,
    actor: RecruiterActor,
    container: ContainerDep,
    response: Response,
) -> JobOut:
    return _etag(await container.jobs.set_provider_refs(actor, job_id, body.refs), response)
