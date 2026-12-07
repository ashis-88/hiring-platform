"""Privacy and data-governance operations behind the admin API."""

from dataclasses import dataclass
from uuid import UUID

from hiring_platform.cv.storage import ObjectStoragePort
from hiring_platform.domain.actor import Actor
from hiring_platform.errors import conflict
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import DataSubjectLink, LegalHold
from hiring_platform.privacy import holds, retention, subjects
from hiring_platform.privacy.contracts import (
    ContactLookupIn,
    ContactLookupOut,
    DataKeyRotationOut,
    ErasureIn,
    ErasureReceiptOut,
    LegalHoldIn,
    LegalHoldListOut,
    LegalHoldOut,
    RetentionPolicyIn,
    RetentionPolicyListOut,
    RetentionPolicyOut,
    SubjectExportOut,
    SubjectInventoryOut,
    SubjectLinkOut,
)
from hiring_platform.protection.session import rotate_tenant_key


def _policy_out(policy: retention.EffectiveRetention) -> RetentionPolicyOut:
    return RetentionPolicyOut(
        code=policy.code,
        data_class=policy.data_class,
        trigger_event=policy.trigger_event,
        retention_days=policy.retention_days,
        default_days=policy.default_days,
        expiry_action=policy.expiry_action,
        on_erasure=policy.on_erasure,
        legal_reference=policy.legal_reference,
        approval_status=policy.approval_status,
        stores=policy.stores,
        overridden=policy.overridden,
        override_reason=policy.override_reason,
        set_by=policy.set_by,
        updated_at=policy.updated_at,
    )


def _hold_out(hold: LegalHold, created: bool | None = None) -> LegalHoldOut:
    return LegalHoldOut(
        id=hold.id,
        scope=hold.scope,
        candidate_id=hold.candidate_id,
        reference=hold.reference,
        reason=hold.reason,
        placed_by=hold.placed_by,
        placed_at=hold.placed_at,
        released_by=hold.released_by,
        released_at=hold.released_at,
        release_reason=hold.release_reason,
        created=created,
    )


def _link_out(link: DataSubjectLink) -> SubjectLinkOut:
    return SubjectLinkOut(
        principal_id=link.principal_id,
        candidate_id=link.candidate_id,
        linked_by=link.linked_by,
        linked_at=link.linked_at,
        erased_at=link.erased_at,
    )


@dataclass
class PrivacyService:
    database: Database
    storage: ObjectStoragePort

    async def retention_policies(self, actor: Actor) -> RetentionPolicyListOut:
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            policies = await retention.effective_policies(session)
        return RetentionPolicyListOut(items=tuple(_policy_out(p) for p in policies.values()))

    async def set_retention_policy(
        self, actor: Actor, code: str, body: RetentionPolicyIn
    ) -> RetentionPolicyOut:
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            policy = await retention.set_policy(
                session, actor, code, retention_days=body.retention_days, reason=body.reason
            )
        return _policy_out(policy)

    async def place_hold(self, actor: Actor, body: LegalHoldIn) -> LegalHoldOut:
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            hold, created = await holds.place_hold(
                session,
                actor,
                scope=holds.HoldScope(body.scope),
                candidate_id=body.candidate_id,
                reference=body.reference,
                reason=body.reason,
            )
        return _hold_out(hold, created)

    async def release_hold(self, actor: Actor, hold_id: UUID, reason: str) -> LegalHoldOut:
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            hold = await holds.release_hold(session, actor, hold_id, reason=reason)
        return _hold_out(hold)

    async def list_holds(self, actor: Actor, *, include_released: bool) -> LegalHoldListOut:
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            rows = await holds.list_holds(session, include_released=include_released)
        return LegalHoldListOut(items=tuple(_hold_out(row) for row in rows))

    async def link_subject(
        self, actor: Actor, principal_id: UUID, candidate_id: UUID
    ) -> SubjectLinkOut:
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            link = await subjects.link_subject(
                session, actor, principal_id=principal_id, candidate_id=candidate_id
            )
        return _link_out(link)

    async def lookup(self, actor: Actor, body: ContactLookupIn) -> ContactLookupOut:
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            found = await subjects.find_by_contact(
                session, actor, kind=body.kind, value=body.value
            )
        return ContactLookupOut(candidate_ids=tuple(found))

    async def inventory(self, actor: Actor, principal_id: UUID) -> SubjectInventoryOut:
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            records = await subjects.subject_records(session, principal_id)
        return SubjectInventoryOut.model_validate(subjects.inventory(records))

    async def export(self, actor: Actor, principal_id: UUID) -> SubjectExportOut:
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            document = await subjects.export_subject(session, actor, principal_id)
        return SubjectExportOut.model_validate(document)

    async def erase(self, actor: Actor, principal_id: UUID, body: ErasureIn) -> ErasureReceiptOut:
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            receipt = await subjects.erase_subject(
                session,
                self.storage,
                actor,
                principal_id,
                request_reference=body.request_reference,
            )
        if receipt is None:
            # Raised after the commit, so the audited refusal is kept.
            raise conflict(
                "legal_hold", "A legal hold covers this data subject; erasure is suspended."
            )
        return ErasureReceiptOut(
            receipt_id=receipt.receipt_id,
            principal_id=receipt.principal_id,
            candidate_ids=receipt.candidate_ids,
            counts=receipt.counts,
            completed_at=receipt.completed_at,
        )

    async def rotate_data_key(self, actor: Actor) -> DataKeyRotationOut:
        async with self.database.tenant_transaction(actor.tenant_id) as session:
            version = await rotate_tenant_key(
                session, actor=actor.label, correlation_id=actor.correlation_id
            )
        return DataKeyRotationOut(key_version=version)
