"""Candidate resolution and merging (Requirement 6).

Resolution order for an incoming normalized profile:

1. The partner profile (provider + profile id) is already linked: update that candidate.
2. Its emails and phones match exactly one candidate: link to it.
3. They match two or more candidates: do not merge. Create a new candidate, keep the conflicting
   contacts with their current owners and flag each pair for a recruiter.
4. Nothing matches: create a new candidate.

Candidate fields are then recomputed from every linked profile's latest normalized data: for each
field, the value from the most recently modified profile that has one. Because a profile's stored
data is only replaced by data at least as new, the result does not depend on ingestion order.

Ingestion is serialized per tenant with a transaction-scoped advisory lock, so two workers can
never both create a candidate for the same person.

Contacts are matched by blind index (V2 task 12): ``HMAC-SHA256`` of the normalized value under the
tenant's index key. Rows written before migration 0005 keep the plaintext until the encryption
backfill converts them, so a lookup matches either form, and new rows store only the ciphertext,
the blind index and a masked fragment. The normalized profile stored per source profile omits
e-mails and phones: ``candidate_contacts`` is their only (encrypted) copy outside the raw payload.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import delete, func, insert, or_, select, text, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from hiring_platform.domain.enums import ContactKind, DuplicateFlagStatus
from hiring_platform.persistence.models import (
    Candidate,
    CandidateContact,
    CandidateDuplicateFlag,
    CandidateFieldProvenance,
    CandidateSourceProfile,
)
from hiring_platform.protection.fields import contact_columns
from hiring_platform.protection.session import tenant_cipher
from hiring_platform.sourcing.contract import SourcedCandidateV1

# Candidate column -> sourced-candidate-v1 field.
MERGED_FIELDS: dict[str, str] = {
    "full_name": "full_name",
    "location": "current_location",
    "preferred_locations": "preferred_locations",
    "total_experience_years": "total_experience_years",
    "current_title": "current_title",
    "current_employer": "current_employer",
    "notice_period_days": "notice_period_days",
    "skills": "skills",
    "education": "education",
    "expected_compensation": "expected_compensation",
}
_EMPTY: tuple[Any, ...] = (None, "", (), [], {})
# Kept only in candidate_contacts, encrypted.
CONTACT_FIELDS: frozenset[str] = frozenset({"emails", "phones"})


@dataclass
class IngestResult:
    candidate_id: UUID
    source_profile_row_id: UUID
    created: bool
    changed: bool
    duplicate_flags: list[UUID] = field(default_factory=list)


async def lock_tenant_ingestion(session: AsyncSession, tenant_id: UUID) -> None:
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"ingest:{tenant_id}"},
    )


async def resolve_survivor(session: AsyncSession, candidate_id: UUID) -> UUID:
    """Follow ``merged_into`` to the surviving candidate."""

    current = candidate_id
    for _ in range(50):
        merged_into = await session.scalar(
            select(Candidate.merged_into).where(Candidate.id == current)
        )
        if merged_into is None:
            return current
        current = merged_into
    raise RuntimeError("merge chain too long")


def _contacts(candidate: SourcedCandidateV1) -> list[tuple[str, str]]:
    return [(ContactKind.EMAIL.value, e) for e in candidate.emails] + [
        (ContactKind.PHONE.value, p) for p in candidate.phones
    ]


def _sort_key(profile: CandidateSourceProfile) -> tuple[int, float, str, str]:
    modified = profile.last_modified
    return (
        0 if modified is not None else 1,
        -(modified.timestamp() if modified is not None else 0.0),
        profile.provider,
        profile.source_profile_id,
    )


def _column_value(column: str, value: Any) -> Any:
    if column in {"preferred_locations", "skills"}:
        return list(value)
    if column == "total_experience_years" and value is not None:
        return Decimal(str(value))
    return value


async def recompute_candidate(session: AsyncSession, tenant_id: UUID, candidate_id: UUID) -> bool:
    """Recompute merged fields and provenance. Returns whether any field changed."""

    profiles = sorted(
        (
            await session.scalars(
                select(CandidateSourceProfile).where(
                    CandidateSourceProfile.candidate_id == candidate_id
                )
            )
        ).all(),
        key=_sort_key,
    )
    candidate = await session.scalar(
        select(Candidate).where(Candidate.id == candidate_id).with_for_update()
    )
    assert candidate is not None
    values: dict[str, Any] = {}
    provenance: dict[str, UUID] = {}
    for column, source_field in MERGED_FIELDS.items():
        for profile in profiles:
            value = profile.normalized.get(source_field)
            if value not in _EMPTY:
                values[column] = _column_value(column, value)
                provenance[column] = profile.id
                break
        else:
            values[column] = (
                [] if column in {"preferred_locations", "skills", "education"} else None
            )
    if not values.get("full_name"):
        values["full_name"] = candidate.full_name

    current = {column: getattr(candidate, column) for column in MERGED_FIELDS}
    current["preferred_locations"] = list(current["preferred_locations"] or [])
    current["skills"] = list(current["skills"] or [])
    changed = current != values
    if changed:
        await session.execute(
            update(Candidate)
            .where(Candidate.id == candidate_id)
            .values(**values, version=Candidate.version + 1, updated_at=datetime.now(UTC))
        )
    await session.execute(
        delete(CandidateFieldProvenance).where(
            CandidateFieldProvenance.candidate_id == candidate_id
        )
    )
    if provenance:
        await session.execute(
            insert(CandidateFieldProvenance),
            [
                {
                    "tenant_id": tenant_id,
                    "candidate_id": candidate_id,
                    "field": column,
                    "source_profile_id": profile_id,
                }
                for column, profile_id in sorted(provenance.items())
            ],
        )
    return changed


async def _flag(
    session: AsyncSession,
    tenant_id: UUID,
    first: UUID,
    second: UUID,
    reason: str,
    details: dict[str, Any],
) -> UUID | None:
    """Open a flag for the pair unless one is already open. Callers hold the tenant ingestion
    lock, so check-then-insert cannot race; the partial unique index backs it up."""

    low, high = sorted((first, second))
    existing = await session.scalar(
        select(CandidateDuplicateFlag.id).where(
            CandidateDuplicateFlag.status == DuplicateFlagStatus.OPEN.value,
            func.least(CandidateDuplicateFlag.candidate_a, CandidateDuplicateFlag.candidate_b)
            == low,
            func.greatest(CandidateDuplicateFlag.candidate_a, CandidateDuplicateFlag.candidate_b)
            == high,
        )
    )
    if existing is not None:
        return None
    flag_id = uuid4()
    await session.execute(
        insert(CandidateDuplicateFlag).values(
            id=flag_id,
            tenant_id=tenant_id,
            candidate_a=first,
            candidate_b=second,
            reason=reason,
            details=details,
            status=DuplicateFlagStatus.OPEN.value,
        )
    )
    return flag_id


async def ingest_candidate(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    candidate: SourcedCandidateV1,
    raw_record_id: UUID,
) -> IngestResult:
    """Link a normalized profile to a candidate. The caller must hold the tenant ingestion lock."""

    provider = candidate.provider.value
    profile = await session.scalar(
        select(CandidateSourceProfile)
        .where(
            CandidateSourceProfile.provider == provider,
            CandidateSourceProfile.source_profile_id == candidate.source_profile_id,
        )
        .with_for_update()
    )
    contacts = _contacts(candidate)
    cipher = await tenant_cipher(session)
    owners: dict[tuple[str, str], UUID] = {}
    if contacts:
        by_index = {
            (kind, cipher.contact_index(kind, value)): (kind, value) for kind, value in contacts
        }
        rows = await session.execute(
            select(
                CandidateContact.kind,
                CandidateContact.value_normalized,
                CandidateContact.value_blind_index,
                CandidateContact.candidate_id,
            ).where(
                or_(
                    tuple_(CandidateContact.kind, CandidateContact.value_blind_index).in_(
                        list(by_index)
                    ),
                    tuple_(CandidateContact.kind, CandidateContact.value_normalized).in_(contacts),
                )
            )
        )
        for kind, plain, index, owner in rows.all():
            key: tuple[str, str] | None = None
            if plain is not None:
                key = (kind, plain)
            elif index is not None:
                key = by_index.get((kind, bytes(index)))
            if key is not None:
                owners[key] = await resolve_survivor(session, owner)

    created = False
    flags: list[UUID] = []
    if profile is not None:
        candidate_id = await resolve_survivor(session, profile.candidate_id)
    else:
        matched = sorted(set(owners.values()))
        if len(matched) == 1:
            candidate_id = matched[0]
        else:
            candidate_id = uuid4()
            created = True
            await session.execute(
                insert(Candidate).values(
                    id=candidate_id, tenant_id=tenant_id, full_name=candidate.full_name
                )
            )
            for other in matched:
                conflicting = sorted(f"{k}" for (k, _v), o in owners.items() if o == other)
                flag = await _flag(
                    session,
                    tenant_id,
                    other,
                    candidate_id,
                    "conflicting_contacts",
                    {"matched_contact_kinds": conflicting},
                )
                if flag is not None:
                    flags.append(flag)

    payload = candidate.model_dump(mode="json", exclude=set(CONTACT_FIELDS))
    if profile is None:
        profile_row_id = uuid4()
        await session.execute(
            insert(CandidateSourceProfile).values(
                id=profile_row_id,
                tenant_id=tenant_id,
                candidate_id=candidate_id,
                provider=provider,
                source_profile_id=candidate.source_profile_id,
                profile_url=candidate.profile_url,
                last_modified=candidate.last_modified,
                last_raw_record_id=raw_record_id,
                normalized=payload,
            )
        )
    else:
        profile_row_id = profile.id
        stored = profile.last_modified
        incoming = candidate.last_modified
        newer = stored is None or (incoming is not None and incoming >= stored)
        if newer:
            await session.execute(
                update(CandidateSourceProfile)
                .where(CandidateSourceProfile.id == profile.id)
                .values(
                    normalized=payload,
                    profile_url=candidate.profile_url,
                    last_modified=incoming,
                    last_raw_record_id=raw_record_id,
                )
            )

    for kind, value in contacts:
        holder = owners.get((kind, value))
        if holder is None:
            contact_id = uuid4()
            await session.execute(
                pg_insert(CandidateContact)
                .values(
                    id=contact_id,
                    tenant_id=tenant_id,
                    candidate_id=candidate_id,
                    kind=kind,
                    source_profile_id=profile_row_id,
                    **contact_columns(cipher, contact_id, kind, value),
                )
                .on_conflict_do_nothing(
                    index_elements=["tenant_id", "kind", "value_blind_index"],
                    index_where=CandidateContact.value_blind_index.is_not(None),
                )
            )
        elif holder != candidate_id and not created:
            flag = await _flag(
                session,
                tenant_id,
                holder,
                candidate_id,
                "shared_contact",
                {"matched_contact_kinds": [kind]},
            )
            if flag is not None:
                flags.append(flag)

    changed = await recompute_candidate(session, tenant_id, candidate_id)
    return IngestResult(
        candidate_id=candidate_id,
        source_profile_row_id=profile_row_id,
        created=created,
        changed=changed or created,
        duplicate_flags=flags,
    )
