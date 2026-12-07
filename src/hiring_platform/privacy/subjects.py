"""Data-subject linkage: candidates of an AI HRMS data principal, and requests on their behalf.

AI HRMS ``packages/privacy`` resolves a candidate to a ``platform.data_principal``; the principal
is what consent, holds and privacy requests belong to. Here, ``data_subject_links`` records which
local candidates belong to which principal, so a platform request (export, erasure) reaches every
record this store holds: the linked candidates and their merge lineage.

The platform may not know our candidate ids. :func:`find_by_contact` resolves a normalized e-mail
or phone through the blind index, without the value ever being stored or compared in plaintext.

Erasure deletes or purges every protected value of the subject (contacts, raw payloads, CVs,
stored Outreach requests, interview reports and handoffs) and anonymizes the candidate profile.
It is refused while a legal hold covers the subject, and the result is returned as a receipt
whose id is the audit event that records it.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from hiring_platform.audit.audit import AuditEntry, AuditOutcome, AuditRecorder
from hiring_platform.cv.storage import ObjectStoragePort
from hiring_platform.domain.actor import Actor
from hiring_platform.domain.enums import ContactKind
from hiring_platform.errors import FieldError, conflict, invalid, not_found
from hiring_platform.ingestion.dedupe import lock_tenant_ingestion, resolve_survivor
from hiring_platform.ingestion.normalize import normalize_email, normalize_phone
from hiring_platform.persistence.models import (
    Application,
    Candidate,
    CandidateContact,
    CandidateCV,
    CandidateSourceProfile,
    DataSubjectLink,
    Interview,
    RawSourceRecord,
)
from hiring_platform.privacy.access import SEARCH_ACTION, record_access
from hiring_platform.privacy.holds import hold_state
from hiring_platform.privacy.lineage import merge_lineage
from hiring_platform.privacy.purge import (
    PurgeCounts,
    anonymize_candidates,
    delete_contacts,
    delete_request_objects,
    purge_cvs,
    purge_handoffs,
    purge_raw_payloads,
    purge_reports,
)
from hiring_platform.protection.fields import (
    ProtectedDataUnavailableError,
    contact_masked,
    contact_value,
    interview_handoff,
    interview_report,
    raw_payload,
)
from hiring_platform.protection.session import tenant_cipher


@dataclass(frozen=True, slots=True)
class SubjectRecords:
    principal_id: UUID
    candidate_ids: frozenset[UUID]
    contacts: list[CandidateContact]
    raw_records: list[RawSourceRecord]
    cvs: list[CandidateCV]
    interviews: list[Interview]
    application_ids: list[UUID]
    erased_at: datetime | None


async def link_subject(
    session: AsyncSession, actor: Actor, *, principal_id: UUID, candidate_id: UUID
) -> DataSubjectLink:
    """Link a candidate to a principal. Idempotent; a candidate belongs to one principal."""

    if await session.scalar(select(Candidate.id).where(Candidate.id == candidate_id)) is None:
        raise not_found("candidate")
    existing = await session.scalar(
        select(DataSubjectLink).where(DataSubjectLink.candidate_id == candidate_id)
    )
    if existing is not None:
        if existing.principal_id != principal_id:
            raise conflict(
                "candidate_linked_elsewhere",
                "The candidate is already linked to another data principal.",
            )
        return existing
    await session.execute(
        pg_insert(DataSubjectLink)
        .values(
            tenant_id=actor.tenant_id,
            candidate_id=candidate_id,
            principal_id=principal_id,
            linked_by=actor.label,
        )
        .on_conflict_do_nothing(index_elements=["tenant_id", "candidate_id"])
    )
    await AuditRecorder(session, actor.tenant_id).record(
        AuditEntry(
            actor=actor.label,
            action="privacy.subject_linked",
            subject_type="data_principal",
            subject_id=str(principal_id),
            outcome=AuditOutcome.SUCCEEDED,
            correlation_id=actor.correlation_id,
            details={"candidate_id": str(candidate_id)},
        )
    )
    linked = await session.scalar(
        select(DataSubjectLink).where(DataSubjectLink.candidate_id == candidate_id)
    )
    assert linked is not None
    if linked.principal_id != principal_id:
        raise conflict(
            "candidate_linked_elsewhere",
            "The candidate is already linked to another data principal.",
        )
    return linked


async def find_by_contact(
    session: AsyncSession, actor: Actor, *, kind: ContactKind, value: str
) -> list[UUID]:
    """Surviving candidates holding this e-mail or phone, matched by blind index."""

    normalized = normalize_email(value) if kind is ContactKind.EMAIL else normalize_phone(value)
    if normalized is None:
        raise invalid(
            [FieldError(("body", "value"), "invalid_contact",
                        f"The value is not a valid {kind.value}.")]
        )  # fmt: skip
    cipher = await tenant_cipher(session)
    index = cipher.contact_index(kind.value, normalized)
    owners = (
        await session.scalars(
            select(CandidateContact.candidate_id).where(
                CandidateContact.kind == kind.value,
                or_(
                    CandidateContact.value_blind_index == index,
                    CandidateContact.value_normalized == normalized,
                ),
            )
        )
    ).all()
    found = sorted({await resolve_survivor(session, owner) for owner in owners})
    await record_access(
        session,
        actor,
        subject_type="candidate_contact",
        subject_id=kind.value,
        data_classes=("candidate_contact",),
        purpose="data_subject_lookup",
        record_ids=tuple(str(c) for c in found),
        action=SEARCH_ACTION,
    )
    return found


async def subject_records(session: AsyncSession, principal_id: UUID) -> SubjectRecords:
    links = (
        await session.scalars(
            select(DataSubjectLink).where(DataSubjectLink.principal_id == principal_id)
        )
    ).all()
    if not links:
        raise not_found("data subject")
    candidates = await merge_lineage(session, (link.candidate_id for link in links))
    ids = sorted(candidates)
    erased = [link.erased_at for link in links if link.erased_at is not None]
    contacts = list(
        (
            await session.scalars(
                select(CandidateContact)
                .where(CandidateContact.candidate_id.in_(ids))
                .order_by(CandidateContact.kind, CandidateContact.id)
            )
        ).all()
    )
    profiles = (
        await session.execute(
            select(
                CandidateSourceProfile.provider,
                CandidateSourceProfile.source_profile_id,
                CandidateSourceProfile.last_raw_record_id,
            ).where(CandidateSourceProfile.candidate_id.in_(ids))
        )
    ).all()
    raw_records: list[RawSourceRecord] = []
    if profiles:
        conditions = [
            (RawSourceRecord.provider == provider)
            & (RawSourceRecord.source_profile_id == source_profile_id)
            for provider, source_profile_id, _ in profiles
        ]
        last_ids = [last for _, _, last in profiles if last is not None]
        if last_ids:
            conditions.append(RawSourceRecord.id.in_(last_ids))
        raw_records = list(
            (
                await session.scalars(
                    select(RawSourceRecord)
                    .where(or_(*conditions))
                    .order_by(RawSourceRecord.received_at, RawSourceRecord.id)
                )
            ).all()
        )
    cvs = list(
        (
            await session.scalars(
                select(CandidateCV)
                .where(CandidateCV.candidate_id.in_(ids))
                .order_by(CandidateCV.fetched_at, CandidateCV.id)
            )
        ).all()
    )
    interviews = list(
        (
            await session.scalars(
                select(Interview)
                .where(Interview.candidate_id.in_(ids))
                .order_by(Interview.created_at, Interview.id)
            )
        ).all()
    )
    application_ids = sorted(
        (
            await session.scalars(
                select(Application.id).where(Application.candidate_id.in_(ids))
            )
        ).all()
    )
    return SubjectRecords(
        principal_id=principal_id,
        candidate_ids=candidates,
        contacts=contacts,
        raw_records=raw_records,
        cvs=cvs,
        interviews=interviews,
        application_ids=application_ids,
        erased_at=max(erased) if erased else None,
    )


def inventory(records: SubjectRecords) -> dict[str, Any]:
    """Where the subject's data is held, without any protected value (contacts masked)."""

    return {
        "principal_id": records.principal_id,
        "candidate_ids": sorted(records.candidate_ids),
        "erased_at": records.erased_at,
        "contacts": [{"kind": c.kind, "masked_value": contact_masked(c)} for c in records.contacts],
        "raw_records": [
            {"id": r.id, "provider": r.provider, "received_at": r.received_at,
             "purged": r.payload_purged_at is not None}
            for r in records.raw_records
        ],  # fmt: skip
        "cvs": [
            {"id": v.id, "provider": v.provider, "fetched_at": v.fetched_at,
             "purged": v.purged_at is not None}
            for v in records.cvs
        ],  # fmt: skip
        "interviews": [
            {
                "id": i.id,
                "state": i.state,
                "has_report": i.report is not None or i.report_ciphertext is not None,
                "report_purged": i.report_purged_at is not None,
                "handoff_purged": i.handoff_purged_at is not None,
            }
            for i in records.interviews
        ],
        "application_ids": records.application_ids,
    }


async def export_subject(
    session: AsyncSession, actor: Actor, principal_id: UUID
) -> dict[str, Any]:
    """Every protected value held for the subject, decrypted, for a subject-access request.
    Recorded as a ``data.accessed`` audit event. CV files are listed, not inlined."""

    records = await subject_records(session, principal_id)
    cipher = await tenant_cipher(session)
    candidates = (
        await session.scalars(
            select(Candidate)
            .where(Candidate.id.in_(sorted(records.candidate_ids)))
            .order_by(Candidate.id)
        )
    ).all()

    def payload_of(record: RawSourceRecord) -> dict[str, Any] | None:
        try:
            return raw_payload(cipher, record)
        except ProtectedDataUnavailableError:
            return None

    document: dict[str, Any] = {
        **inventory(records),
        "candidates": [
            {
                "id": c.id,
                "full_name": c.full_name,
                "location": c.location,
                "preferred_locations": list(c.preferred_locations),
                "total_experience_years": (
                    str(c.total_experience_years) if c.total_experience_years is not None else None
                ),
                "current_title": c.current_title,
                "current_employer": c.current_employer,
                "notice_period_days": c.notice_period_days,
                "skills": list(c.skills),
                "education": list(c.education or []),
                "expected_compensation": c.expected_compensation,
            }
            for c in candidates
        ],
        "contacts": [
            {"kind": c.kind, "value": contact_value(cipher, c)} for c in records.contacts
        ],
        "raw_payloads": [{"id": r.id, "payload": payload_of(r)} for r in records.raw_records],
        "interview_documents": [
            {
                "id": i.id,
                "report": interview_report(cipher, i),
                "handoff": interview_handoff(cipher, i),
            }
            for i in records.interviews
        ],
    }
    await record_access(
        session,
        actor,
        subject_type="data_principal",
        subject_id=str(principal_id),
        data_classes=(
            "candidate_profile", "candidate_contact", "sourcing_raw_record",
            "interview_transcript", "interview_schedule",
        ),
        purpose="subject_access_request",
        record_ids=tuple(str(c) for c in sorted(records.candidate_ids)),
    )  # fmt: skip
    return document


@dataclass(frozen=True, slots=True)
class ErasureReceipt:
    receipt_id: UUID
    principal_id: UUID
    candidate_ids: tuple[UUID, ...]
    counts: dict[str, int]
    completed_at: datetime


async def erase_subject(
    session: AsyncSession,
    storage: ObjectStoragePort,
    actor: Actor,
    principal_id: UUID,
    *,
    request_reference: str,
) -> ErasureReceipt | None:
    """Erase every protected value of the subject and return the receipt. Returns ``None`` when
    a legal hold applies: the refusal is audited and nothing is erased, and the caller commits
    the audit before reporting the refusal. Running it again after success erases anything
    ingested since, and returns a new receipt."""

    await lock_tenant_ingestion(session, actor.tenant_id)
    records = await subject_records(session, principal_id)
    holds = await hold_state(session)
    if holds.covers(set(records.candidate_ids)):
        await AuditRecorder(session, actor.tenant_id).record(
            AuditEntry(
                actor=actor.label,
                action="privacy.subject_erasure_refused",
                subject_type="data_principal",
                subject_id=str(principal_id),
                outcome=AuditOutcome.REJECTED,
                correlation_id=actor.correlation_id,
                details={"reason": "legal_hold", "request_reference": request_reference},
            )
        )
        return None

    now = datetime.now(UTC)
    ids = sorted(records.candidate_ids)
    counts = PurgeCounts()
    counts.request_objects = await delete_request_objects(session, storage, actor.tenant_id, ids)
    counts.documents, counts.document_objects = await purge_cvs(session, storage, ids, now)
    counts.contacts = await delete_contacts(session, ids)
    counts.source_records = await purge_raw_payloads(
        session, [r.id for r in records.raw_records], now
    )
    interview_ids = [i.id for i in records.interviews]
    counts.reports = await purge_reports(session, interview_ids, now)
    counts.handoffs = await purge_handoffs(session, interview_ids, now)
    counts.candidates_anonymized = await anonymize_candidates(session, ids, now)
    await session.execute(
        update(DataSubjectLink)
        .where(DataSubjectLink.principal_id == principal_id)
        .values(erased_at=now)
    )
    receipt_id = await AuditRecorder(session, actor.tenant_id).record(
        AuditEntry(
            actor=actor.label,
            action="privacy.subject_erased",
            subject_type="data_principal",
            subject_id=str(principal_id),
            outcome=AuditOutcome.SUCCEEDED,
            correlation_id=actor.correlation_id,
            details={
                "request_reference": request_reference,
                "candidate_ids": [str(c) for c in ids],
                "counts": counts.as_dict(),
            },
        )
    )
    return ErasureReceipt(
        receipt_id=receipt_id,
        principal_id=principal_id,
        candidate_ids=tuple(ids),
        counts=counts.as_dict(),
        completed_at=now,
    )
