"""Sourcing-query routes under a job opening."""

from uuid import UUID

from fastapi import APIRouter

from hiring_platform.api.dependencies import ContainerDep, RecruiterActor
from hiring_platform.sourcing.queries import (
    SourcingQueryIn,
    SourcingQueryListOut,
    SourcingQueryOut,
    SourcingQueryUpdate,
    SourcingRunListOut,
)

router = APIRouter(prefix="/jobs/{job_id}/sourcing-queries", tags=["sourcing"])


@router.post("", status_code=201, response_model=SourcingQueryOut)
async def create_query(
    job_id: UUID, body: SourcingQueryIn, actor: RecruiterActor, container: ContainerDep
) -> SourcingQueryOut:
    return await container.sourcing_queries.create(actor, job_id, body)


@router.get("", response_model=SourcingQueryListOut)
async def list_queries(
    job_id: UUID, actor: RecruiterActor, container: ContainerDep
) -> SourcingQueryListOut:
    return await container.sourcing_queries.list(actor, job_id)


@router.patch("/{query_id}", response_model=SourcingQueryOut)
async def update_query(
    job_id: UUID,
    query_id: UUID,
    body: SourcingQueryUpdate,
    actor: RecruiterActor,
    container: ContainerDep,
) -> SourcingQueryOut:
    return await container.sourcing_queries.update(actor, job_id, query_id, body)


@router.post("/{query_id}/run", status_code=202, response_model=SourcingQueryOut)
async def run_query(
    job_id: UUID, query_id: UUID, actor: RecruiterActor, container: ContainerDep
) -> SourcingQueryOut:
    return await container.sourcing_queries.request_run(actor, job_id, query_id)


@router.get("/{query_id}/runs", response_model=SourcingRunListOut)
async def list_runs(
    job_id: UUID, query_id: UUID, actor: RecruiterActor, container: ContainerDep
) -> SourcingRunListOut:
    return await container.sourcing_queries.runs(actor, job_id, query_id)
