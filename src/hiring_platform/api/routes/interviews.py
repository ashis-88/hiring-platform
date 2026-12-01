"""Recruiter interview routes."""

from uuid import UUID

from fastapi import APIRouter

from hiring_platform.api.dependencies import ContainerDep, RecruiterActor
from hiring_platform.domain.enums import InterviewState
from hiring_platform.interviews.contracts import InterviewListOut, InterviewOut

router = APIRouter(tags=["interviews"])


@router.get("/jobs/{job_id}/interviews", response_model=InterviewListOut)
async def list_job_interviews(
    job_id: UUID,
    actor: RecruiterActor,
    container: ContainerDep,
    state: InterviewState | None = None,
) -> InterviewListOut:
    return await container.interviews.list_for_job(actor, job_id, state=state)


@router.get("/candidates/{candidate_id}/interviews", response_model=InterviewListOut)
async def list_candidate_interviews(
    candidate_id: UUID, actor: RecruiterActor, container: ContainerDep
) -> InterviewListOut:
    return await container.interviews.list_for_candidate(actor, candidate_id)


@router.get("/interviews/{interview_id}", response_model=InterviewOut)
async def get_interview(
    interview_id: UUID, actor: RecruiterActor, container: ContainerDep
) -> InterviewOut:
    return await container.interviews.get(actor, interview_id)
