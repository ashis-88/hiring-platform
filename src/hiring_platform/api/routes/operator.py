"""Operator routes. Only the operator (and admin) role may call them."""

from typing import Annotated

from fastapi import APIRouter, Query

from hiring_platform.api.dependencies import ContainerDep, OperatorActor
from hiring_platform.domain.enums import SourceProvider
from hiring_platform.operations.service import (
    DeadLetterListOut,
    PlatformStatusOut,
    QuarantineListOut,
)

router = APIRouter(prefix="/operator", tags=["operator"])


@router.get("/status", response_model=PlatformStatusOut)
async def status(actor: OperatorActor, container: ContainerDep) -> PlatformStatusOut:
    return await container.operations.status(actor)


@router.get("/quarantine", response_model=QuarantineListOut)
async def quarantine(
    actor: OperatorActor,
    container: ContainerDep,
    include_payload: bool = False,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> QuarantineListOut:
    return await container.operations.quarantine(
        actor, include_payload=include_payload, limit=limit
    )


@router.get("/dead-letters", response_model=DeadLetterListOut)
async def dead_letters(
    actor: OperatorActor,
    container: ContainerDep,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> DeadLetterListOut:
    return await container.operations.dead_letters(actor, limit=limit)


@router.post("/providers/{provider}/enable", response_model=PlatformStatusOut)
async def enable_provider(
    provider: SourceProvider, actor: OperatorActor, container: ContainerDep
) -> PlatformStatusOut:
    return await container.operations.enable_provider(actor, provider)


@router.post("/forwarding/resume", response_model=PlatformStatusOut)
async def resume_forwarding(actor: OperatorActor, container: ContainerDep) -> PlatformStatusOut:
    return await container.operations.resume_forwarding(actor)
