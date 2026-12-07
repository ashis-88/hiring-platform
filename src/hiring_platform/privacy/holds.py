"""Legal holds by candidate or by tenant.

Mirrors AI HRMS ``packages/privacy`` (``holds.ts``, ``legal-hold.ts``): a hold suspends retention
and erasure regardless of any period, is keyed by the matter it belongs to (``reference``), and is
released by a person with a reason, never by elapsed time. Two matters may hold the same candidate;
releasing one leaves the other in force. A candidate hold covers the candidate's merge lineage.

Placing and releasing are audited in the same transaction.
"""

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from hiring_platform.audit.audit import AuditEntry, AuditOutcome, AuditRecorder
from hiring_platform.domain.actor import Actor
from hiring_platform.errors import FieldError, conflict, invalid, not_found
from hiring_platform.persistence.models import Candidate, LegalHold
from hiring_platform.privacy.lineage import merge_lineage

REFERENCE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/|-]{0,199}$")


class HoldScope(StrEnum):
    CANDIDATE = "candidate"
    TENANT = "tenant"


@dataclass(frozen=True, slots=True)
class HoldState:
    """What the tenant's open holds cover right now."""

    tenant_held: bool
    candidates: frozenset[UUID]

    def covers(self, candidate_ids: frozenset[UUID] | set[UUID]) -> bool:
        return self.tenant_held or not self.candidates.isdisjoint(candidate_ids)


async def hold_state(session: AsyncSession) -> HoldState:
    rows = (
        await session.execute(
            select(LegalHold.scope, LegalHold.candidate_id).where(LegalHold.released_at.is_(None))
        )
    ).all()
    tenant_held = any(scope == HoldScope.TENANT.value for scope, _ in rows)
    seeds = {candidate for scope, candidate in rows if candidate is not None}
    return HoldState(tenant_held=tenant_held, candidates=await merge_lineage(session, seeds))


def _validate(reference: str, reason: str) -> None:
    errors: list[FieldError] = []
    if not REFERENCE.fullmatch(reference):
        errors.append(
            FieldError(("body", "reference"), "invalid_reference",
                       "Use 1 to 200 letters, digits or . _ : / | - characters.")
        )  # fmt: skip
    if not 1 <= len(reason.strip()) <= 1000:
        errors.append(
            FieldError(("body", "reason"), "invalid_reason",
                       "Give a reason of 1 to 1000 characters.")
        )  # fmt: skip
    if errors:
        raise invalid(errors)


async def place_hold(
    session: AsyncSession,
    actor: Actor,
    *,
    scope: HoldScope,
    candidate_id: UUID | None,
    reference: str,
    reason: str,
) -> tuple[LegalHold, bool]:
    """Place a hold. Returns the hold and whether it was created; replaying the same command
    returns the open hold rather than failing."""

    _validate(reference, reason)
    if (scope is HoldScope.CANDIDATE) != (candidate_id is not None):
        raise invalid(
            [FieldError(("body", "candidate_id"), "invalid_target",
                        "A candidate hold names a candidate; a tenant hold names none.")]
        )  # fmt: skip
    if candidate_id is not None:
        exists = await session.scalar(select(Candidate.id).where(Candidate.id == candidate_id))
        if exists is None:
            raise not_found("candidate")
    query = select(LegalHold).where(
        LegalHold.released_at.is_(None),
        LegalHold.scope == scope.value,
        LegalHold.reference == reference,
    )
    query = query.where(
        LegalHold.candidate_id == candidate_id
        if candidate_id is not None
        else LegalHold.candidate_id.is_(None)
    )
    existing = await session.scalar(query.with_for_update())
    if existing is not None:
        return existing, False
    hold_id = uuid4()
    await session.execute(
        insert(LegalHold).values(
            id=hold_id,
            tenant_id=actor.tenant_id,
            scope=scope.value,
            candidate_id=candidate_id,
            reference=reference,
            reason=reason.strip(),
            placed_by=actor.label,
        )
    )
    await AuditRecorder(session, actor.tenant_id).record(
        AuditEntry(
            actor=actor.label,
            action="privacy.legal_hold_placed",
            subject_type="legal_hold",
            subject_id=str(hold_id),
            outcome=AuditOutcome.SUCCEEDED,
            correlation_id=actor.correlation_id,
            details={
                "scope": scope.value,
                "candidate_id": str(candidate_id) if candidate_id else None,
                "reference": reference,
            },
        )
    )
    created = await session.scalar(select(LegalHold).where(LegalHold.id == hold_id))
    assert created is not None
    return created, True


async def release_hold(
    session: AsyncSession, actor: Actor, hold_id: UUID, *, reason: str
) -> LegalHold:
    if not 1 <= len(reason.strip()) <= 1000:
        raise invalid(
            [FieldError(("body", "reason"), "invalid_reason",
                        "Give a reason of 1 to 1000 characters.")]
        )  # fmt: skip
    hold = await session.scalar(
        select(LegalHold).where(LegalHold.id == hold_id).with_for_update()
    )
    if hold is None:
        raise not_found("legal hold")
    if hold.released_at is not None:
        raise conflict("hold_released", "The legal hold is already released.")
    await session.execute(
        update(LegalHold)
        .where(LegalHold.id == hold_id)
        .values(
            released_by=actor.label,
            released_at=datetime.now(UTC),
            release_reason=reason.strip(),
        )
    )
    await AuditRecorder(session, actor.tenant_id).record(
        AuditEntry(
            actor=actor.label,
            action="privacy.legal_hold_released",
            subject_type="legal_hold",
            subject_id=str(hold_id),
            outcome=AuditOutcome.SUCCEEDED,
            correlation_id=actor.correlation_id,
            details={"scope": hold.scope, "reference": hold.reference},
        )
    )
    released = await session.scalar(
        select(LegalHold)
        .where(LegalHold.id == hold_id)
        .execution_options(populate_existing=True)
    )
    assert released is not None
    return released


async def list_holds(session: AsyncSession, *, include_released: bool) -> list[LegalHold]:
    query = select(LegalHold).order_by(LegalHold.placed_at, LegalHold.id)
    if not include_released:
        query = query.where(LegalHold.released_at.is_(None))
    return list((await session.scalars(query.limit(1000))).all())
