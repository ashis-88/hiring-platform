"""Connector routes: operator health, quota, reconciliation, and recruiter job post sync."""

from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Query
from pydantic import BaseModel, ConfigDict

from hiring_platform.api.dependencies import ContainerDep, OperatorActor, RecruiterActor, StaffActor
from hiring_platform.connectors.health import (
    ConnectorHealthListOut,
    DiscrepancyListOut,
    DiscrepancyOut,
    DiscrepancyResolveIn,
    QuotaOverrideIn,
)
from hiring_platform.connectors.job_posts import JobPostListOut, JobPostOut
from hiring_platform.connectors.ports import JobPostAction, ReconciliationSubject
from hiring_platform.domain.enums import SourceProvider
from hiring_platform.errors import DomainError

router = APIRouter(tags=["connectors"])


class ReconcileOut(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: UUID
    status: str
    discrepancies: int


class JobPostIn(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    action: JobPostAction


@router.get("/operator/connectors/health", response_model=ConnectorHealthListOut)
async def connector_health(actor: OperatorActor, container: ContainerDep) -> ConnectorHealthListOut:
    return await container.connector_operations.health(actor)


@router.put("/operator/connectors/{provider}/quota", response_model=ConnectorHealthListOut)
async def set_connector_quota(
    provider: SourceProvider,
    body: QuotaOverrideIn,
    actor: OperatorActor,
    container: ContainerDep,
) -> ConnectorHealthListOut:
    return await container.connector_operations.set_quota(actor, provider, body)


@router.get("/operator/connectors/discrepancies", response_model=DiscrepancyListOut)
async def list_discrepancies(
    actor: OperatorActor,
    container: ContainerDep,
    status: Literal["open", "acknowledged", "resolved"] | None = "open",
    provider: SourceProvider | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> DiscrepancyListOut:
    return await container.connector_operations.discrepancies(
        actor, status=status, provider=provider, limit=limit
    )


@router.post(
    "/operator/connectors/discrepancies/{discrepancy_id}/resolve", response_model=DiscrepancyOut
)
async def resolve_discrepancy(
    discrepancy_id: UUID,
    body: DiscrepancyResolveIn,
    actor: OperatorActor,
    container: ContainerDep,
) -> DiscrepancyOut:
    return await container.connector_operations.resolve_discrepancy(actor, discrepancy_id, body)


@router.post("/operator/connectors/{provider}/reconcile", response_model=ReconcileOut)
async def reconcile_now(
    provider: SourceProvider,
    actor: OperatorActor,
    container: ContainerDep,
    subject: ReconciliationSubject = ReconciliationSubject.APPLICANT,
) -> ReconcileOut:
    reconciler = container.reconciler
    adapter = dict(reconciler.listable()).get(provider)
    if adapter is None or not adapter.supports_listing(subject):
        raise DomainError(
            code="reconciliation_not_supported",
            message=f"The {provider.value} connector cannot list {subject.value} records.",
            status_code=409,
        )
    now = datetime.now(UTC)
    result = await reconciler.run(actor.tenant_id, provider, subject, now - reconciler.window, now)
    return ReconcileOut(
        run_id=result.run_id, status=result.status, discrepancies=result.discrepancies
    )


@router.get("/jobs/{job_id}/provider-posts", response_model=JobPostListOut)
async def list_job_posts(
    job_id: UUID, actor: StaffActor, container: ContainerDep
) -> JobPostListOut:
    return await container.job_posts.list(actor, job_id)


@router.post("/jobs/{job_id}/provider-posts/{provider}", response_model=JobPostOut)
async def sync_job_post(
    job_id: UUID,
    provider: SourceProvider,
    body: JobPostIn,
    actor: RecruiterActor,
    container: ContainerDep,
) -> JobPostOut:
    return await container.job_posts.sync(actor, job_id, provider, body.action)
