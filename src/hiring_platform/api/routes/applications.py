"""Application routes."""

from uuid import UUID

from fastapi import APIRouter

from hiring_platform.api.dependencies import ContainerDep, RecruiterActor
from hiring_platform.applications.contracts import (
    ApplicationListOut,
    ApplicationOut,
    ApproveIn,
    ApproveResultOut,
    AttachIn,
    OverrideIn,
)
from hiring_platform.domain.enums import ApplicationStatus

router = APIRouter(tags=["applications"])


@router.get("/jobs/{job_id}/applications", response_model=ApplicationListOut)
async def list_applications(
    job_id: UUID,
    actor: RecruiterActor,
    container: ContainerDep,
    status: ApplicationStatus | None = None,
) -> ApplicationListOut:
    return await container.applications.list(actor, job_id, status=status)


@router.post("/jobs/{job_id}/applications", status_code=201, response_model=ApplicationOut)
async def attach_candidate(
    job_id: UUID, body: AttachIn, actor: RecruiterActor, container: ContainerDep
) -> ApplicationOut:
    return await container.applications.attach(actor, job_id, body.candidate_id)


@router.get("/applications/{application_id}", response_model=ApplicationOut)
async def get_application(
    application_id: UUID, actor: RecruiterActor, container: ContainerDep
) -> ApplicationOut:
    return await container.applications.get(actor, application_id)


@router.post("/applications/approve", response_model=ApproveResultOut)
async def approve_applications(
    body: ApproveIn, actor: RecruiterActor, container: ContainerDep
) -> ApproveResultOut:
    return await container.forwarding.approve(actor, body.application_ids)


@router.post("/applications/{application_id}/retry", response_model=ApplicationOut)
async def retry_forward(
    application_id: UUID, actor: RecruiterActor, container: ContainerDep
) -> ApplicationOut:
    return await container.forwarding.retry(actor, application_id)


@router.post("/applications/{application_id}/override-match", response_model=ApplicationOut)
async def override_match(
    application_id: UUID, body: OverrideIn, actor: RecruiterActor, container: ContainerDep
) -> ApplicationOut:
    return await container.applications.override_match(actor, application_id, body.reason)
