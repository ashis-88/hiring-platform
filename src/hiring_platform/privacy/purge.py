"""Removing protected values: the shared primitives of retention and erasure.

Rows stay (other rows reference them, and the audit trail names them); values go. A purged value
is cleared in both its plaintext and ciphertext forms and a ``*_purged_at`` marker is set, so
readers report "purged" rather than "missing". Contacts are deleted outright: nothing references
them.

Objects are deleted **before** the rows that name them are updated, inside the same transaction.
If the transaction then fails, the next run finds the rows unpurged and deletes again (deleting a
missing object succeeds); the opposite order could commit a purge and leave the object behind.
"""

from collections.abc import Collection
from dataclasses import asdict, dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import delete, null, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from hiring_platform.cv.storage import ObjectStoragePort
from hiring_platform.forwarding.builder import request_object_key
from hiring_platform.persistence.models import (
    Application,
    Candidate,
    CandidateContact,
    CandidateCV,
    CandidateFieldProvenance,
    CandidateSourceProfile,
    Interview,
    RawSourceRecord,
)
from hiring_platform.protection.fields import SEALED_CV_SUFFIX

PURGED_FILENAME = "purged"
ERASED_NAME = "Erased candidate"


@dataclass
class PurgeCounts:
    """Counts by kind. The names avoid the words audit redaction masks (``raw``, ``payload``,
    ``cv``), because these counts are recorded in audit details: ``source_records`` are raw
    partner payloads, ``documents`` CV rows and ``document_objects`` CV files."""

    contacts: int = 0
    source_records: int = 0
    documents: int = 0
    document_objects: int = 0
    request_objects: int = 0
    reports: int = 0
    handoffs: int = 0
    candidates_anonymized: int = 0

    def add(self, other: "PurgeCounts") -> None:
        for name, value in asdict(other).items():
            setattr(self, name, getattr(self, name) + value)

    def as_dict(self) -> dict[str, int]:
        return asdict(self)

    @property
    def total(self) -> int:
        return sum(asdict(self).values())


def _rowcount(result: object) -> int:
    count = getattr(result, "rowcount", 0)
    return int(count) if isinstance(count, int) and count > 0 else 0


async def purge_raw_payloads(
    session: AsyncSession, record_ids: Collection[UUID], now: datetime
) -> int:
    if not record_ids:
        return 0
    result = await session.execute(
        update(RawSourceRecord)
        .where(RawSourceRecord.id.in_(record_ids), RawSourceRecord.payload_purged_at.is_(None))
        .values(
            payload=null(),
            payload_ciphertext=None,
            payload_key_version=None,
            payload_purged_at=now,
        )
    )
    return _rowcount(result)


async def purge_reports(
    session: AsyncSession, interview_ids: Collection[UUID], now: datetime
) -> int:
    if not interview_ids:
        return 0
    result = await session.execute(
        update(Interview)
        .where(
            Interview.id.in_(interview_ids),
            Interview.report_purged_at.is_(None),
            # Only a report that exists is purged: "completed" iff a report exists or existed.
            or_(Interview.report.is_not(None), Interview.report_ciphertext.is_not(None)),
        )
        .values(
            report=null(),
            report_ciphertext=None,
            report_key_version=None,
            report_purged_at=now,
            # Not activity: ``updated_at`` is a retention trigger and must not restart.
            version=Interview.version + 1,
        )
    )
    return _rowcount(result)


async def purge_handoffs(
    session: AsyncSession, interview_ids: Collection[UUID], now: datetime
) -> int:
    if not interview_ids:
        return 0
    result = await session.execute(
        update(Interview)
        .where(Interview.id.in_(interview_ids), Interview.handoff_purged_at.is_(None))
        .values(
            handoff=null(),
            handoff_ciphertext=None,
            handoff_key_version=None,
            handoff_purged_at=now,
            version=Interview.version + 1,
        )
    )
    return _rowcount(result)


async def delete_contacts(session: AsyncSession, candidate_ids: Collection[UUID]) -> int:
    if not candidate_ids:
        return 0
    result = await session.execute(
        delete(CandidateContact).where(CandidateContact.candidate_id.in_(candidate_ids))
    )
    return _rowcount(result)


def _object_forms(key: str) -> tuple[str, ...]:
    """A CV key and its other form: the backfill may have written the sealed copy of a legacy
    object, or left the legacy one, when it was interrupted."""

    if key.endswith(SEALED_CV_SUFFIX):
        return (key, key[: -len(SEALED_CV_SUFFIX)])
    return (key, key + SEALED_CV_SUFFIX)


async def purge_cvs(
    session: AsyncSession,
    storage: ObjectStoragePort,
    candidate_ids: Collection[UUID],
    now: datetime,
) -> tuple[int, int]:
    """Delete the CV objects of these candidates and mark their CV rows purged. Returns
    ``(rows, objects)``."""

    if not candidate_ids:
        return 0, 0
    rows = (
        await session.scalars(
            select(CandidateCV)
            .where(CandidateCV.candidate_id.in_(candidate_ids), CandidateCV.purged_at.is_(None))
            .with_for_update()
        )
    ).all()
    if not rows:
        return 0, 0
    keys = sorted({form for r in rows if r.object_key for form in _object_forms(r.object_key)})
    for key in keys:
        await storage.delete(key)
    await session.execute(
        update(CandidateCV)
        .where(CandidateCV.id.in_([r.id for r in rows]))
        .values(purged_at=now, is_current=False, filename=PURGED_FILENAME)
    )
    return len(rows), len({r.object_key for r in rows if r.object_key})


async def delete_request_objects(
    session: AsyncSession,
    storage: ObjectStoragePort,
    tenant_id: UUID,
    candidate_ids: Collection[UUID],
) -> int:
    """Delete the stored Outreach requests (contacts and CV inside) of these candidates'
    applications, for every forward version."""

    if not candidate_ids:
        return 0
    applications = (
        await session.execute(
            select(Application.id, Application.forward_version).where(
                Application.candidate_id.in_(candidate_ids)
            )
        )
    ).all()
    deleted = 0
    for application_id, forward_version in applications:
        for version in range(1, forward_version + 1):
            await storage.delete(request_object_key(tenant_id, application_id, version))
            deleted += 1
    return deleted


async def anonymize_candidates(
    session: AsyncSession, candidate_ids: Collection[UUID], now: datetime
) -> int:
    """Replace a candidate's profile with a placeholder and empty every normalized partner
    profile linked to it. The rows stay because applications and interviews reference them."""

    if not candidate_ids:
        return 0
    await session.execute(
        delete(CandidateFieldProvenance).where(
            CandidateFieldProvenance.candidate_id.in_(candidate_ids)
        )
    )
    await session.execute(
        update(CandidateSourceProfile)
        .where(CandidateSourceProfile.candidate_id.in_(candidate_ids))
        .values(normalized={}, profile_url=None)
    )
    result = await session.execute(
        update(Candidate)
        .where(Candidate.id.in_(candidate_ids))
        .values(
            full_name=ERASED_NAME,
            location=None,
            preferred_locations=[],
            total_experience_years=None,
            current_title=None,
            current_employer=None,
            notice_period_days=None,
            skills=[],
            education=[],
            expected_compensation=null(),
            version=Candidate.version + 1,
            updated_at=now,
        )
    )
    return _rowcount(result)
