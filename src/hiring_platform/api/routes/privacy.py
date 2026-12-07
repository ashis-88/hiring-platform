"""Privacy and data-governance routes (V2 task 12). Admin role only.

Retention policies, legal holds, data-subject linkage with export and erasure, and tenant data-key
rotation. The tenant is always the caller's; every change and every read of protected values is
audited.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, status

from hiring_platform.api.dependencies import AdminActor, ContainerDep
from hiring_platform.errors import FieldError, invalid
from hiring_platform.privacy.contracts import (
    ContactLookupIn,
    ContactLookupOut,
    DataKeyRotationOut,
    ErasureIn,
    ErasureReceiptOut,
    LegalHoldIn,
    LegalHoldListOut,
    LegalHoldOut,
    LegalHoldReleaseIn,
    RetentionPolicyIn,
    RetentionPolicyListOut,
    RetentionPolicyOut,
    SubjectExportOut,
    SubjectInventoryOut,
    SubjectLinkIn,
    SubjectLinkOut,
)

router = APIRouter(prefix="/privacy", tags=["privacy"])

ConfirmExport = Annotated[
    bool, Query(description="Must be true: the response holds decrypted personal data")
]


@router.get("/retention-policies", response_model=RetentionPolicyListOut)
async def retention_policies(actor: AdminActor, container: ContainerDep) -> RetentionPolicyListOut:
    return await container.privacy.retention_policies(actor)


@router.put("/retention-policies/{code}", response_model=RetentionPolicyOut)
async def set_retention_policy(
    code: str, body: RetentionPolicyIn, actor: AdminActor, container: ContainerDep
) -> RetentionPolicyOut:
    return await container.privacy.set_retention_policy(actor, code, body)


@router.get("/legal-holds", response_model=LegalHoldListOut)
async def legal_holds(
    actor: AdminActor, container: ContainerDep, include_released: bool = False
) -> LegalHoldListOut:
    return await container.privacy.list_holds(actor, include_released=include_released)


@router.post("/legal-holds", response_model=LegalHoldOut, status_code=status.HTTP_201_CREATED)
async def place_legal_hold(
    body: LegalHoldIn, actor: AdminActor, container: ContainerDep
) -> LegalHoldOut:
    return await container.privacy.place_hold(actor, body)


@router.post("/legal-holds/{hold_id}/release", response_model=LegalHoldOut)
async def release_legal_hold(
    hold_id: UUID, body: LegalHoldReleaseIn, actor: AdminActor, container: ContainerDep
) -> LegalHoldOut:
    return await container.privacy.release_hold(actor, hold_id, body.reason)


@router.post("/subject-lookup", response_model=ContactLookupOut)
async def subject_lookup(
    body: ContactLookupIn, actor: AdminActor, container: ContainerDep
) -> ContactLookupOut:
    return await container.privacy.lookup(actor, body)


@router.put("/subjects/{principal_id}/candidates", response_model=SubjectLinkOut)
async def link_subject(
    principal_id: UUID, body: SubjectLinkIn, actor: AdminActor, container: ContainerDep
) -> SubjectLinkOut:
    return await container.privacy.link_subject(actor, principal_id, body.candidate_id)


@router.get("/subjects/{principal_id}", response_model=SubjectInventoryOut)
async def subject_inventory(
    principal_id: UUID, actor: AdminActor, container: ContainerDep
) -> SubjectInventoryOut:
    return await container.privacy.inventory(actor, principal_id)


@router.get("/subjects/{principal_id}/export", response_model=SubjectExportOut)
async def subject_export(
    principal_id: UUID,
    actor: AdminActor,
    container: ContainerDep,
    confirm: ConfirmExport = False,
) -> SubjectExportOut:
    if not confirm:
        raise invalid(
            [FieldError(("query", "confirm"), "confirmation_required",
                        "Set confirm=true to export decrypted personal data.")]
        )  # fmt: skip
    return await container.privacy.export(actor, principal_id)


@router.post("/subjects/{principal_id}/erasure", response_model=ErasureReceiptOut)
async def erase_subject(
    principal_id: UUID, body: ErasureIn, actor: AdminActor, container: ContainerDep
) -> ErasureReceiptOut:
    return await container.privacy.erase(actor, principal_id, body)


@router.post("/data-keys/rotate", response_model=DataKeyRotationOut)
async def rotate_data_key(actor: AdminActor, container: ContainerDep) -> DataKeyRotationOut:
    return await container.privacy.rotate_data_key(actor)
