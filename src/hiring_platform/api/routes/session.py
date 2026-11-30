"""Caller identity. Lets an API client confirm which tenant and role its key carries."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from hiring_platform.api.dependencies import get_principal
from hiring_platform.domain.enums import Role
from hiring_platform.security.api_keys import Principal

router = APIRouter(tags=["session"])


class WhoAmIResponse(BaseModel):
    key_id: UUID
    tenant_id: UUID
    role: Role


@router.get("/whoami", response_model=WhoAmIResponse)
async def whoami(principal: Annotated[Principal, Depends(get_principal)]) -> WhoAmIResponse:
    return WhoAmIResponse(
        key_id=principal.key_id, tenant_id=principal.tenant_id, role=principal.role
    )
