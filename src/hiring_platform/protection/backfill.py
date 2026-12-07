"""Encrypting legacy plaintext and re-encrypting after a key rotation.

Migration 0005 cannot reach the key-encrypting key, so it only adds the ciphertext columns. This
job does the data part, per tenant and in small batches, each in its own transaction:

- contacts: plaintext -> ciphertext + blind index + masked fragment;
- raw partner payloads, interview handoffs and reports: plaintext JSON -> ciphertext;
- CV objects: the plaintext object is read, sealed under ``<key>.sealed``, the rows are pointed at
  it, and the plaintext object is deleted;
- stored Outreach requests: each application's request objects are sealed in place, and
  ``applications.request_objects_key_version`` records that they were;
- anything sealed under a retired key version is re-sealed under the active one (rotation).

It is idempotent and safe to run on several workers at once (rows are claimed with
``FOR UPDATE SKIP LOCKED``). The worker runs one round per tick; ``hiring-platform-data-protection
backfill`` runs until nothing is left. :meth:`DataProtectionBackfill.pending` reports what remains,
which is also the evidence that no plaintext is left.
"""

import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import ColumnElement, Select, and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from hiring_platform.cv.storage import ObjectNotFoundError, ObjectStoragePort
from hiring_platform.forwarding.builder import request_object_key
from hiring_platform.ingestion.dedupe import lock_tenant_ingestion
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import (
    Application,
    CandidateContact,
    CandidateCV,
    Interview,
    RawSourceRecord,
)
from hiring_platform.protection.cipher import (
    TenantCipher,
    contact_context,
    handoff_context,
    raw_payload_context,
    report_context,
)
from hiring_platform.protection.envelope import DecryptionError, payload_version
from hiring_platform.protection.fields import (
    SEALED_CV_SUFFIX,
    SEALED_OBJECT_MAGIC,
    contact_columns,
    handoff_columns,
    is_sealed_object,
    open_object,
    raw_payload_columns,
    report_columns,
    seal_object,
    sealed_cv_key,
)
from hiring_platform.protection.objects import SEALED_CONTENT_TYPE
from hiring_platform.protection.session import committed_cipher, tenant_cipher

logger = logging.getLogger("hiring_platform.protection.backfill")


@dataclass
class BackfillCounts:
    """Rows converted, by kind. ``source_records`` are raw partner payloads and ``documents`` CV
    rows; the names avoid the words log redaction masks."""

    contacts: int = 0
    source_records: int = 0
    handoffs: int = 0
    reports: int = 0
    documents: int = 0
    requests: int = 0
    failed: int = 0

    @property
    def total(self) -> int:
        return (
            self.contacts
            + self.source_records
            + self.handoffs
            + self.reports
            + self.documents
            + self.requests
        )

    def add(self, other: "BackfillCounts") -> None:
        self.contacts += other.contacts
        self.source_records += other.source_records
        self.handoffs += other.handoffs
        self.reports += other.reports
        self.documents += other.documents
        self.requests += other.requests
        self.failed += other.failed

    def as_dict(self) -> dict[str, int]:
        return {
            "contacts": self.contacts,
            "source_records": self.source_records,
            "handoffs": self.handoffs,
            "reports": self.reports,
            "documents": self.documents,
            "requests": self.requests,
            "failed": self.failed,
        }


@dataclass
class DataProtectionBackfill:
    database: Database
    storage: ObjectStoragePort
    tenants: Callable[[], Awaitable[list[UUID]]]
    batch_size: int = 100
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))

    async def run_due(self, only_tenants: Iterable[UUID] | None = None) -> BackfillCounts:
        """One batch of each kind for every tenant."""

        allowed = frozenset(only_tenants) if only_tenants is not None else None
        totals = BackfillCounts()
        for tenant_id in await self.tenants():
            if allowed is not None and tenant_id not in allowed:
                continue
            try:
                totals.add(await self.run_tenant(tenant_id))
            except Exception as exc:  # noqa: BLE001 - one tenant must not stop the others
                logger.error(
                    "data_protection_backfill_failed",
                    extra={"tenant_id": str(tenant_id), "exception_type": type(exc).__name__},
                )
        return totals

    async def run_tenant(self, tenant_id: UUID) -> BackfillCounts:
        # Provision (and commit) the tenant's keys first: objects must never be sealed under a
        # key whose row a failed transaction could roll back.
        await committed_cipher(self.database, tenant_id)
        counts = BackfillCounts()
        counts.contacts = await self._contacts(tenant_id)
        counts.source_records = await self._raw_payloads(tenant_id)
        handoffs, reports = await self._interviews(tenant_id)
        counts.handoffs, counts.reports = handoffs, reports
        documents, failed = await self._cvs(tenant_id)
        counts.documents, counts.failed = documents, failed
        counts.requests = await self._requests(tenant_id)
        if counts.total or counts.failed:
            logger.info(
                "data_protection_backfill",
                extra={"tenant_id": str(tenant_id), **counts.as_dict()},
            )
        return counts

    async def run_until_done(
        self, only_tenants: Iterable[UUID] | None = None, *, max_rounds: int = 100000
    ) -> BackfillCounts:
        totals = BackfillCounts()
        for _ in range(max_rounds):
            counts = await self.run_due(only_tenants)
            totals.add(counts)
            if counts.total == 0:
                break
        return totals

    async def pending(self, tenant_id: UUID) -> dict[str, int]:
        """Values still in plaintext or under a retired key version."""

        async with self.database.tenant_transaction(tenant_id) as session:
            current = (await tenant_cipher(session)).version
            contacts = await session.scalar(
                select(func.count()).select_from(CandidateContact).where(_stale_contact(current))
            )
            raw = await session.scalar(
                select(func.count()).select_from(RawSourceRecord).where(_stale_raw(current))
            )
            handoffs = await session.scalar(
                select(func.count()).select_from(Interview).where(_stale_handoff(current))
            )
            reports = await session.scalar(
                select(func.count()).select_from(Interview).where(_stale_report(current))
            )
            cvs = await session.scalar(
                select(func.count()).select_from(CandidateCV).where(_stale_cv(current))
            )
            requests = await session.scalar(
                select(func.count()).select_from(Application).where(_stale_requests(current))
            )
        return {
            "contacts": int(contacts or 0),
            "source_records": int(raw or 0),
            "handoffs": int(handoffs or 0),
            "reports": int(reports or 0),
            "documents": int(cvs or 0),
            "requests": int(requests or 0),
        }

    # ----- rows -----

    async def _contacts(self, tenant_id: UUID) -> int:
        async with self.database.tenant_transaction(tenant_id) as session:
            # Serialized with ingestion, which looks contacts up in both forms.
            await lock_tenant_ingestion(session, tenant_id)
            cipher = await tenant_cipher(session)
            rows = await _claim(
                session,
                select(CandidateContact)
                .where(_stale_contact(cipher.version))
                .order_by(CandidateContact.id),
                self.batch_size,
            )
            for row in rows:
                value = row.value_normalized
                if value is None:
                    value = cipher.open_text(
                        _bytes(row.value_ciphertext), context=contact_context(row.id)
                    )
                await session.execute(
                    update(CandidateContact)
                    .where(CandidateContact.id == row.id)
                    .values(**contact_columns(cipher, row.id, row.kind, value))
                )
            return len(rows)

    async def _raw_payloads(self, tenant_id: UUID) -> int:
        async with self.database.tenant_transaction(tenant_id) as session:
            cipher = await tenant_cipher(session)
            rows = await _claim(
                session,
                select(RawSourceRecord)
                .where(_stale_raw(cipher.version))
                .order_by(RawSourceRecord.id),
                self.batch_size,
            )
            for row in rows:
                payload = (
                    row.payload
                    if row.payload is not None
                    else cipher.open_json(
                        _bytes(row.payload_ciphertext), context=raw_payload_context(row.id)
                    )
                )
                await session.execute(
                    update(RawSourceRecord)
                    .where(RawSourceRecord.id == row.id)
                    .values(**raw_payload_columns(cipher, row.id, payload))
                )
            return len(rows)

    async def _interviews(self, tenant_id: UUID) -> tuple[int, int]:
        async with self.database.tenant_transaction(tenant_id) as session:
            cipher = await tenant_cipher(session)
            current = cipher.version
            rows = await _claim(
                session,
                select(Interview)
                .where(or_(_stale_handoff(current), _stale_report(current)))
                .order_by(Interview.id),
                self.batch_size,
            )
            handoffs = reports = 0
            for row in rows:
                values: dict[str, object] = {}
                if _needs(row.handoff, row.handoff_key_version, current):
                    document = row.handoff if row.handoff is not None else cipher.open_json(
                        _bytes(row.handoff_ciphertext), context=handoff_context(row.id)
                    )
                    values.update(handoff_columns(cipher, row.id, document))
                    handoffs += 1
                if _needs(row.report, row.report_key_version, current):
                    document = row.report if row.report is not None else cipher.open_json(
                        _bytes(row.report_ciphertext), context=report_context(row.id)
                    )
                    values.update(report_columns(cipher, row.id, document))
                    reports += 1
                if values:
                    # Not a state change: neither ``version`` nor ``updated_at`` moves, so an
                    # optimistic writer is not disturbed and retention periods do not restart.
                    await session.execute(
                        update(Interview).where(Interview.id == row.id).values(**values)
                    )
            return handoffs, reports

    # ----- CV objects -----

    async def _cvs(self, tenant_id: UUID) -> tuple[int, int]:
        async with self.database.tenant_transaction(tenant_id) as session:
            cipher = await tenant_cipher(session)
            rows = await _claim(
                session,
                select(CandidateCV).where(_stale_cv(cipher.version)).order_by(CandidateCV.id),
                self.batch_size,
            )
            by_key: dict[str, list[CandidateCV]] = {}
            for row in rows:
                assert row.object_key is not None  # _stale_cv
                by_key.setdefault(row.object_key, []).append(row)
            done = failed = 0
            for key, group in sorted(by_key.items()):
                if await self._migrate_object(session, cipher, key, group):
                    done += len(group)
                else:
                    failed += len(group)
            return done, failed

    async def _migrate_object(
        self, session: AsyncSession, cipher: TenantCipher, key: str, rows: list[CandidateCV]
    ) -> bool:
        legacy = rows[0].key_version is None
        target = sealed_cv_key(key) if legacy and not key.endswith(SEALED_CV_SUFFIX) else key
        content: bytes | None = None
        try:
            data = await self.storage.get(key)
            content = open_object(cipher, key, data, sealed=None if legacy else True)
        except ObjectNotFoundError:
            if legacy and target != key:
                # Interrupted after the sealed copy was written and the plaintext deleted.
                try:
                    sealed = await self.storage.get(target)
                    if is_sealed_object(sealed):
                        content = open_object(cipher, target, sealed, sealed=True)
                except (ObjectNotFoundError, DecryptionError):
                    content = None
        except DecryptionError:
            content = None
        ids = [row.id for row in rows]
        if content is None:
            # Nothing readable is left: record the loss rather than retry forever.
            await session.execute(
                update(CandidateCV)
                .where(CandidateCV.id.in_(ids))
                .values(purged_at=self.clock(), is_current=False)
            )
            logger.error(
                "cv_object_unrecoverable",
                extra={"row_ids": [str(i) for i in ids], "legacy": legacy},
            )
            return False
        await self.storage.put(target, seal_object(cipher, target, content), SEALED_CONTENT_TYPE)
        if target != key:
            # Deleted before the rows commit; a failed commit is recovered by the branch above.
            await self.storage.delete(key)
        await session.execute(
            update(CandidateCV)
            .where(CandidateCV.id.in_(ids))
            .values(object_key=target, key_version=cipher.version)
        )
        return True


    # ----- stored Outreach requests -----

    async def _requests(self, tenant_id: UUID) -> int:
        async with self.database.tenant_transaction(tenant_id) as session:
            cipher = await tenant_cipher(session)
            rows = await _claim(
                session,
                select(Application)
                .where(_stale_requests(cipher.version))
                .order_by(Application.id),
                self.batch_size,
            )
            for row in rows:
                for version in range(1, row.forward_version + 1):
                    await self._seal_request(cipher, request_object_key(tenant_id, row.id, version))
                # Not a state change: ``version`` and ``updated_at`` stay (retention trigger).
                await session.execute(
                    update(Application)
                    .where(Application.id == row.id)
                    .values(request_objects_key_version=cipher.version)
                )
            return len(rows)

    async def _seal_request(self, cipher: TenantCipher, key: str) -> None:
        try:
            data = await self.storage.get(key)
        except ObjectNotFoundError:
            return
        if is_sealed_object(data):
            if payload_version(data[len(SEALED_OBJECT_MAGIC) :]) == cipher.version:
                return
            try:
                content = open_object(cipher, key, data, sealed=True)
            except DecryptionError:
                # Unreadable: forwarding rebuilds an unreadable request from the database.
                logger.error("stored_request_unreadable", extra={"object_key": key})
                return
        else:
            content = data
        await self.storage.put(key, seal_object(cipher, key, content), SEALED_CONTENT_TYPE)


def _bytes(value: bytes | None) -> bytes:
    if value is None:
        raise DecryptionError()
    return bytes(value)


def _needs(plain: object, version: int | None, current: int) -> bool:
    return plain is not None or (version is not None and version < current)


def _stale_contact(current: int) -> ColumnElement[bool]:
    return or_(
        CandidateContact.value_ciphertext.is_(None),
        CandidateContact.value_key_version < current,
    )


def _stale_raw(current: int) -> ColumnElement[bool]:
    return or_(
        RawSourceRecord.payload.is_not(None),
        RawSourceRecord.payload_key_version < current,
    )


def _stale_handoff(current: int) -> ColumnElement[bool]:
    return or_(Interview.handoff.is_not(None), Interview.handoff_key_version < current)


def _stale_report(current: int) -> ColumnElement[bool]:
    return or_(Interview.report.is_not(None), Interview.report_key_version < current)


def _stale_requests(current: int) -> ColumnElement[bool]:
    return or_(
        Application.request_objects_key_version.is_(None),
        Application.request_objects_key_version < current,
    )


def _stale_cv(current: int) -> ColumnElement[bool]:
    return and_(
        CandidateCV.object_key.is_not(None),
        CandidateCV.purged_at.is_(None),
        or_(CandidateCV.key_version.is_(None), CandidateCV.key_version < current),
    )


async def _claim[M](session: AsyncSession, query: Select[tuple[M]], limit: int) -> list[M]:
    return list(
        (await session.scalars(query.limit(limit).with_for_update(skip_locked=True))).all()
    )
