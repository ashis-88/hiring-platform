"""Privacy and data-governance API contracts (admin only)."""

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from hiring_platform.domain.enums import ContactKind


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RetentionPolicyOut(_Out):
    code: str
    data_class: str
    trigger_event: str
    retention_days: int
    default_days: int
    expiry_action: str
    on_erasure: str
    legal_reference: str
    approval_status: str
    stores: tuple[str, ...]
    overridden: bool
    override_reason: str | None
    set_by: str | None
    updated_at: datetime | None


class RetentionPolicyListOut(_Out):
    items: tuple[RetentionPolicyOut, ...]


class RetentionPolicyIn(_In):
    retention_days: int = Field(ge=1, le=36500)
    reason: str = Field(min_length=1, max_length=1000)


class LegalHoldIn(_In):
    scope: Literal["candidate", "tenant"]
    candidate_id: UUID | None = None
    reference: str = Field(min_length=1, max_length=200)
    reason: str = Field(min_length=1, max_length=1000)


class LegalHoldReleaseIn(_In):
    reason: str = Field(min_length=1, max_length=1000)


class LegalHoldOut(_Out):
    id: UUID
    scope: str
    candidate_id: UUID | None
    reference: str
    reason: str
    placed_by: str
    placed_at: datetime
    released_by: str | None
    released_at: datetime | None
    release_reason: str | None
    created: bool | None = None


class LegalHoldListOut(_Out):
    items: tuple[LegalHoldOut, ...]


class SubjectLinkIn(_In):
    candidate_id: UUID


class SubjectLinkOut(_Out):
    principal_id: UUID
    candidate_id: UUID
    linked_by: str
    linked_at: datetime
    erased_at: datetime | None


class ContactLookupIn(_In):
    kind: ContactKind
    value: str = Field(min_length=3, max_length=320)


class ContactLookupOut(_Out):
    candidate_ids: tuple[UUID, ...]


class SubjectInventoryOut(_Out):
    principal_id: UUID
    candidate_ids: tuple[UUID, ...]
    erased_at: datetime | None
    contacts: tuple[dict[str, Any], ...]
    raw_records: tuple[dict[str, Any], ...]
    cvs: tuple[dict[str, Any], ...]
    interviews: tuple[dict[str, Any], ...]
    application_ids: tuple[UUID, ...]


class SubjectExportOut(SubjectInventoryOut):
    candidates: tuple[dict[str, Any], ...]
    raw_payloads: tuple[dict[str, Any], ...]
    interview_documents: tuple[dict[str, Any], ...]


class ErasureIn(_In):
    # The platform's request id (AI HRMS erasure plan / command), recorded with the receipt.
    request_reference: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/|-]{0,199}$")


class ErasureReceiptOut(_Out):
    receipt_id: UUID
    principal_id: UUID
    candidate_ids: tuple[UUID, ...]
    counts: dict[str, int]
    completed_at: datetime


class DataKeyRotationOut(_Out):
    key_version: int
