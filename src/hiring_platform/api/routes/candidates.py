"""Candidate and duplicate-flag routes."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Query

from hiring_platform.api.dependencies import ContainerDep, RecruiterActor
from hiring_platform.candidates.contracts import (
    CandidateListOut,
    CandidateOut,
    DuplicateFlagListOut,
    DuplicateFlagOut,
    ResolveDuplicateIn,
)

router = APIRouter(tags=["candidates"])


@router.get("/candidates", response_model=CandidateListOut)
async def list_candidates(
    actor: RecruiterActor,
    container: ContainerDep,
    q: Annotated[str | None, Query(max_length=100)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
) -> CandidateListOut:
    return await container.candidates.list(actor, q=q, limit=limit, offset=offset)


@router.get("/candidates/{candidate_id}", response_model=CandidateOut)
async def get_candidate(
    candidate_id: UUID, actor: RecruiterActor, container: ContainerDep
) -> CandidateOut:
    return await container.candidates.get(actor, candidate_id)


@router.get("/duplicate-flags", response_model=DuplicateFlagListOut)
async def list_duplicate_flags(
    actor: RecruiterActor,
    container: ContainerDep,
    status: Literal["open", "merged", "distinct"] | None = "open",
) -> DuplicateFlagListOut:
    return await container.candidates.list_flags(actor, status=status)


@router.post("/duplicate-flags/{flag_id}/resolve", response_model=DuplicateFlagOut)
async def resolve_duplicate_flag(
    flag_id: UUID, body: ResolveDuplicateIn, actor: RecruiterActor, container: ContainerDep
) -> DuplicateFlagOut:
    return await container.candidates.resolve_flag(actor, flag_id, body)
