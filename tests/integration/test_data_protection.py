"""Envelope encryption, the plaintext backfill, key rotation, retention, legal holds, access audit
and data-subject requests against PostgreSQL (V2 task 12)."""

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError

from fake_sources.providers import linkedin, naukri
from hiring_platform.cv.storage import InMemoryObjectStorage, cv_object_key
from hiring_platform.domain.actor import Actor
from hiring_platform.domain.enums import ContactKind, Role, SourceProvider
from hiring_platform.errors import DomainError
from hiring_platform.forwarding.builder import request_object_key
from hiring_platform.interviews.service import InterviewService
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import (
    AuditEvent,
    Candidate,
    CandidateContact,
    CandidateCV,
    CandidateSourceProfile,
    Interview,
    RawSourceRecord,
    TenantDataKey,
)
from hiring_platform.privacy.contracts import (
    ContactLookupIn,
    ErasureIn,
    LegalHoldIn,
    RetentionPolicyIn,
)
from hiring_platform.privacy.retention import RetentionSweeper
from hiring_platform.privacy.service import PrivacyService
from hiring_platform.protection.backfill import DataProtectionBackfill
from hiring_platform.protection.envelope import DecryptionError
from hiring_platform.protection.fields import (
    contact_value,
    interview_handoff,
    interview_report,
    is_sealed_object,
    raw_payload,
)
from hiring_platform.protection.objects import read_cv, read_object
from hiring_platform.protection.session import committed_cipher, tenant_cipher
from hiring_platform.sourcing.contract import SourcedCandidateV1
from tests.integration.conftest import TenantClient, TenantFactory
from tests.integration.helpers import NAUKRI, push
from tests.integration.interviews_support import seed_application
from tests.integration.test_interview_api import REPORT, complete, schedule
from tests.integration.world import World
from tests.properties.db import ingest, raw_record

pytestmark = pytest.mark.integration

LEGACY_EMAIL = "asha.legacy@example.in"
LEGACY_PAYLOAD = {"profileId": "NK-LEGACY", "email": LEGACY_EMAIL, "name": "Asha Rao"}
CV_BYTES = b"%PDF-1.4 synthetic legacy resume"
REQUEST_BYTES = b'{"candidate":{"email":"asha.legacy@example.in"}}'


def admin(tenant_id: UUID) -> Actor:
    return Actor(tenant_id=tenant_id, label="test:admin", correlation_id=uuid4())


async def audit_actions(db: Database, tenant_id: UUID, action: str) -> list[AuditEvent]:
    async with db.tenant_transaction(tenant_id) as session:
        return list(
            (
                await session.scalars(
                    select(AuditEvent)
                    .where(AuditEvent.action == action)
                    .order_by(AuditEvent.sequence_number)
                )
            ).all()
        )


async def push_happy_path(world: World, app_db: Database) -> None:
    loaded = await world.load_scenario("happy_path")
    for item in loaded["profiles"]:
        listing = world.fake_state.dataset.get(item["provider"], item["profile_id"])
        assert listing is not None
        render = naukri.render_profile if item["provider"] == NAUKRI else linkedin.render_profile
        await push(
            app_db, world.client.tenant_id, item["provider"], [render(listing, "http://fake")]
        )
    await world.worker.drain()


async def seed_legacy(
    db: Database, tenant_id: UUID, storage: InMemoryObjectStorage
) -> dict[str, Any]:
    """Rows and objects as written before migration 0005: everything in plaintext."""

    seeded = await seed_application(db, tenant_id)
    record_id = await raw_record(db, tenant_id, SourceProvider.NAUKRI)
    interview_id = await schedule(db, seeded)
    await complete(db, tenant_id, interview_id)
    sha = hashlib.sha256(CV_BYTES).hexdigest()
    key = cv_object_key(tenant_id, seeded.candidate_id, sha)
    await storage.put(key, CV_BYTES, "application/pdf")
    request_key = request_object_key(tenant_id, seeded.application_id, 1)
    await storage.put(request_key, REQUEST_BYTES, "application/json")
    contact_id, cv_id = uuid4(), uuid4()
    async with db.tenant_transaction(tenant_id) as session:
        cipher = await tenant_cipher(session)
        handoff = interview_handoff(
            cipher, await session.get_one(Interview, interview_id)
        )
        await session.execute(
            text(
                "INSERT INTO candidate_contacts (id, tenant_id, candidate_id, kind,"
                " value_normalized) VALUES (:id, :t, :c, 'email', :v)"
            ),
            {"id": contact_id, "t": tenant_id, "c": seeded.candidate_id, "v": LEGACY_EMAIL},
        )
        await session.execute(
            update(RawSourceRecord)
            .where(RawSourceRecord.id == record_id)
            .values(payload=LEGACY_PAYLOAD, status="processed")
        )
        # The handoff written by apply_handoff is sealed; put it back in the legacy form.
        await session.execute(
            update(Interview)
            .where(Interview.id == interview_id)
            .values(handoff=handoff, handoff_ciphertext=None, handoff_key_version=None)
        )
        await session.execute(
            text(
                "INSERT INTO candidate_cvs (id, tenant_id, candidate_id, provider, object_key,"
                " filename, media_type, size_bytes, sha256, status, is_current) VALUES (:id, :t,"
                " :c, 'naukri', :k, 'asha.pdf', 'application/pdf', :n, :s, 'accepted', true)"
            ),
            {"id": cv_id, "t": tenant_id, "c": seeded.candidate_id, "k": key,
             "n": len(CV_BYTES), "s": sha},
        )  # fmt: skip
    return {
        "seeded": seeded,
        "record_id": record_id,
        "interview_id": interview_id,
        "contact_id": contact_id,
        "cv_id": cv_id,
        "cv_key": key,
        "request_key": request_key,
    }


def backfill(
    db: Database, storage: InMemoryObjectStorage, tenant_id: UUID
) -> DataProtectionBackfill:
    async def tenants() -> list[UUID]:
        return [tenant_id]

    return DataProtectionBackfill(db, storage, tenants, batch_size=2)


def sweeper(
    db: Database, storage: InMemoryObjectStorage, tenant_id: UUID, *, now: datetime | None = None
) -> RetentionSweeper:
    async def tenants() -> list[UUID]:
        return [tenant_id]

    moment = now or datetime.now(UTC)
    return RetentionSweeper(db, storage, tenants, batch_size=50, clock=lambda: moment)


# ----- new writes are encrypted -----


async def test_ingestion_stores_only_ciphertext_blind_indexes_and_masks(
    world: World, app_db: Database
) -> None:
    await push_happy_path(world, app_db)
    tenant = world.client.tenant_id
    async with app_db.tenant_transaction(tenant) as session:
        cipher = await tenant_cipher(session)
        contacts = (await session.scalars(select(CandidateContact))).all()
        records = (await session.scalars(select(RawSourceRecord))).all()
        profiles = (await session.scalars(select(CandidateSourceProfile))).all()
        cvs = (await session.scalars(select(CandidateCV))).all()
    assert contacts and records and profiles and cvs
    for contact in contacts:
        assert contact.value_normalized is None and contact.value_ciphertext is not None
        value = contact_value(cipher, contact)
        assert contact.value_blind_index == cipher.contact_index(contact.kind, value)
        assert contact.value_masked is not None and contact.value_masked.endswith(value[-4:])
        assert value.encode() not in (contact.value_ciphertext or b"")
    for record in records:
        assert record.payload is None and record.payload_ciphertext is not None
        assert raw_payload(cipher, record)
    for profile in profiles:
        assert "emails" not in profile.normalized and "phones" not in profile.normalized
    for cv in cvs:
        assert cv.object_key is not None and cv.object_key.endswith(".sealed")
        assert is_sealed_object(world.storage.objects[cv.object_key][0])

    candidate_id = contacts[0].candidate_id
    detail = await world.client.request("GET", f"/v1/candidates/{candidate_id}")
    assert detail.status_code == 200
    masked = {c["masked_value"] for c in detail.json()["contacts"]}
    own = [c for c in contacts if c.candidate_id == candidate_id]
    assert masked == {c.value_masked for c in own}
    assert not any(contact_value(cipher, c) in detail.text for c in own)


async def test_keys_are_wrapped_tenant_scoped_and_never_deleted(
    app_db: Database, make_tenant: TenantFactory
) -> None:
    tenant_a, tenant_b = await make_tenant(), await make_tenant()
    cipher_a = await committed_cipher(app_db, tenant_a)
    await committed_cipher(app_db, tenant_b)
    async with app_db.tenant_transaction(tenant_b) as session:
        rows = (await session.scalars(select(TenantDataKey))).all()
        assert [row.tenant_id for row in rows] == [tenant_b]
        assert all(row.wrapper == "local-kek" for row in rows)
        sealed = cipher_a.seal_text("value", context="ctx")
        with pytest.raises(DecryptionError):
            (await tenant_cipher(session)).open_text(sealed, context="ctx")
    with pytest.raises(DBAPIError, match="permission denied"):
        async with app_db.tenant_transaction(tenant_a) as session:
            await session.execute(text("DELETE FROM tenant_data_keys"))


# ----- migration path for plaintext rows -----


async def test_backfill_encrypts_legacy_rows_and_objects(
    app_db: Database, make_tenant: TenantFactory
) -> None:
    tenant = await make_tenant()
    storage = InMemoryObjectStorage()
    legacy = await seed_legacy(app_db, tenant, storage)
    job = backfill(app_db, storage, tenant)
    pending = await job.pending(tenant)
    assert pending["contacts"] == 1 and pending["source_records"] == 1 and pending["documents"] == 1
    assert pending["handoffs"] == 1 and pending["reports"] == 1 and pending["requests"] == 1

    # Readers accept the legacy form before the backfill runs.
    async with app_db.tenant_transaction(tenant) as session:
        cipher = await tenant_cipher(session)
        contact = await session.get_one(CandidateContact, legacy["contact_id"])
        assert contact_value(cipher, contact) == LEGACY_EMAIL

    counts = await job.run_until_done()
    assert counts.failed == 0
    assert await job.pending(tenant) == {
        "contacts": 0, "source_records": 0, "handoffs": 0, "reports": 0, "documents": 0,
        "requests": 0,
    }  # fmt: skip

    async with app_db.tenant_transaction(tenant) as session:
        cipher = await tenant_cipher(session)
        contact = await session.get_one(CandidateContact, legacy["contact_id"])
        record = await session.get_one(RawSourceRecord, legacy["record_id"])
        row = await session.get_one(Interview, legacy["interview_id"])
        cv = await session.get_one(CandidateCV, legacy["cv_id"])
    assert contact.value_normalized is None and contact_value(cipher, contact) == LEGACY_EMAIL
    assert contact.value_masked == "********e.in"
    assert record.payload is None and raw_payload(cipher, record) == LEGACY_PAYLOAD
    assert row.report is None and interview_report(cipher, row) == REPORT
    assert row.handoff is None and interview_handoff(cipher, row) is not None
    assert cv.object_key == legacy["cv_key"] + ".sealed" and cv.key_version == cipher.version
    assert legacy["cv_key"] not in storage.objects  # the plaintext object is gone
    assert await read_cv(storage, cipher, cv) == CV_BYTES
    stored_request = storage.objects[legacy["request_key"]][0]
    assert is_sealed_object(stored_request) and b"asha" not in stored_request
    assert await read_object(storage, cipher, legacy["request_key"]) == REQUEST_BYTES

    # A profile with the same e-mail still links to the same candidate, now by blind index.
    record_id = await raw_record(app_db, tenant, SourceProvider.NAUKRI)
    result = await ingest(
        app_db,
        tenant,
        SourcedCandidateV1(
            provider=SourceProvider.NAUKRI, source_profile_id="NK-NEW", full_name="Asha R",
            emails=(LEGACY_EMAIL,),
        ),
        record_id,
    )  # fmt: skip
    assert result.candidate_id == legacy["seeded"].candidate_id and not result.created


async def test_legacy_contact_matches_before_the_backfill(
    app_db: Database, make_tenant: TenantFactory
) -> None:
    tenant = await make_tenant()
    legacy = await seed_legacy(app_db, tenant, InMemoryObjectStorage())
    record_id = await raw_record(app_db, tenant, SourceProvider.NAUKRI)
    result = await ingest(
        app_db,
        tenant,
        SourcedCandidateV1(
            provider=SourceProvider.NAUKRI, source_profile_id="NK-NEW", full_name="Asha R",
            emails=(LEGACY_EMAIL,),
        ),
        record_id,
    )  # fmt: skip
    assert result.candidate_id == legacy["seeded"].candidate_id
    async with app_db.tenant_transaction(tenant) as session:
        count = await session.scalar(select(func.count()).select_from(CandidateContact))
    assert count == 1  # no second, encrypted copy of the same value


async def test_rotation_keeps_old_values_readable_and_backfill_reencrypts(
    app_db: Database, make_tenant: TenantFactory
) -> None:
    tenant = await make_tenant()
    storage = InMemoryObjectStorage()
    legacy = await seed_legacy(app_db, tenant, storage)
    job = backfill(app_db, storage, tenant)
    await job.run_until_done()
    async with app_db.tenant_transaction(tenant) as session:
        before = await session.get_one(CandidateContact, legacy["contact_id"])
    index_before = before.value_blind_index

    rotated = await PrivacyService(app_db, storage).rotate_data_key(admin(tenant))
    assert rotated.key_version == 2
    assert (await job.pending(tenant))["contacts"] == 1  # sealed under the retired version

    await job.run_until_done()
    assert sum((await job.pending(tenant)).values()) == 0
    async with app_db.tenant_transaction(tenant) as session:
        cipher = await tenant_cipher(session)
        after = await session.get_one(CandidateContact, legacy["contact_id"])
        cv = await session.get_one(CandidateCV, legacy["cv_id"])
        keys = (
            await session.scalars(select(TenantDataKey).order_by(TenantDataKey.key_version))
        ).all()
    assert cipher.version == 2 and after.value_key_version == 2 and cv.key_version == 2
    assert after.value_blind_index == index_before
    assert contact_value(cipher, after) == LEGACY_EMAIL
    assert await read_cv(storage, cipher, cv) == CV_BYTES
    assert [(k.key_version, k.retired_at is not None) for k in keys] == [(1, True), (2, False)]
    assert len(await audit_actions(app_db, tenant, "data_key.rotated")) == 1


# ----- retention and legal holds -----


async def test_retention_purges_raw_payloads_past_the_tenant_policy(
    app_db: Database, make_tenant: TenantFactory
) -> None:
    tenant = await make_tenant()
    storage = InMemoryObjectStorage()
    legacy = await seed_legacy(app_db, tenant, storage)
    async with app_db.tenant_transaction(tenant) as session:
        await session.execute(
            update(RawSourceRecord).values(received_at=datetime.now(UTC) - timedelta(days=10))
        )
    # Default 90 days: nothing yet.
    assert (await sweeper(app_db, storage, tenant).sweep(tenant)).source_records == 0

    service = PrivacyService(app_db, storage)
    policy = await service.set_retention_policy(
        admin(tenant), "sourcing_raw_record", RetentionPolicyIn(retention_days=7, reason="DPA")
    )
    assert policy.retention_days == 7 and policy.overridden and policy.default_days == 90
    counts = await sweeper(app_db, storage, tenant).sweep(tenant)
    assert counts.source_records == 1
    async with app_db.tenant_transaction(tenant) as session:
        record = await session.get_one(RawSourceRecord, legacy["record_id"])
    assert record.payload is None and record.payload_ciphertext is None
    assert record.payload_purged_at is not None
    [event] = await audit_actions(app_db, tenant, "retention.purged")
    assert event.subject_id == "sourcing_raw_record"
    assert event.details["counts"]["source_records"] == 1


async def test_retention_purges_closed_candidates_contacts_cvs_and_old_reports(
    app_db: Database, make_tenant: TenantFactory
) -> None:
    tenant = await make_tenant()
    storage = InMemoryObjectStorage()
    legacy = await seed_legacy(app_db, tenant, storage)
    await backfill(app_db, storage, tenant).run_until_done()
    async with app_db.tenant_transaction(tenant) as session:
        cv = await session.get_one(CandidateCV, legacy["cv_id"])
    sealed_key = cv.object_key
    assert sealed_key in storage.objects

    # An open job keeps the contacts and the CV, however old; the interview has ended, so its
    # report (180 days), handoff (365 days) and the raw payload (90 days) go.
    later = datetime.now(UTC) + timedelta(days=400)
    counts = await sweeper(app_db, storage, tenant, now=later).sweep(tenant)
    assert counts.contacts == 0 and counts.documents == 0
    assert counts.reports == 1 and counts.handoffs == 1 and counts.source_records == 1

    async with app_db.tenant_transaction(tenant) as session:
        await session.execute(
            text("UPDATE job_openings SET status = 'closed', closed_at = now()")
        )
    counts = await sweeper(app_db, storage, tenant, now=later).sweep(tenant)
    assert counts.contacts == 1 and counts.documents == 1 and counts.document_objects == 1
    assert counts.request_objects == 1 and counts.reports == 0 and counts.handoffs == 0
    async with app_db.tenant_transaction(tenant) as session:
        contacts = await session.scalar(select(func.count()).select_from(CandidateContact))
        cv = await session.get_one(CandidateCV, legacy["cv_id"])
        row = await session.get_one(Interview, legacy["interview_id"])
    assert contacts == 0
    assert cv.purged_at is not None and not cv.is_current and cv.filename == "purged"
    assert sealed_key not in storage.objects
    assert row.state == "completed" and row.report_purged_at is not None
    assert row.handoff_purged_at is not None
    assert interview_report(await committed_cipher(app_db, tenant), row) is None


async def test_legal_holds_suspend_retention_until_released(
    app_db: Database, make_tenant: TenantFactory
) -> None:
    tenant = await make_tenant()
    storage = InMemoryObjectStorage()
    record_id = await raw_record(app_db, tenant, SourceProvider.NAUKRI)
    result = await ingest(
        app_db,
        tenant,
        SourcedCandidateV1(
            provider=SourceProvider.NAUKRI, source_profile_id="NK-HELD", full_name="Held One",
            emails=("held@example.in",),
        ),
        record_id,
    )  # fmt: skip
    async with app_db.tenant_transaction(tenant) as session:
        await session.execute(
            update(RawSourceRecord)
            .where(RawSourceRecord.id == record_id)
            .values(status="processed", received_at=datetime.now(UTC) - timedelta(days=200))
        )
    service = PrivacyService(app_db, storage)
    hold = await service.place_hold(
        admin(tenant),
        LegalHoldIn(scope="candidate", candidate_id=result.candidate_id, reference="MATTER-1",
                    reason="Litigation"),
    )  # fmt: skip
    assert hold.created is True
    again = await service.place_hold(
        admin(tenant),
        LegalHoldIn(scope="candidate", candidate_id=result.candidate_id, reference="MATTER-1",
                    reason="Litigation"),
    )  # fmt: skip
    assert again.created is False and again.id == hold.id

    assert (await sweeper(app_db, storage, tenant).sweep(tenant)).source_records == 0
    tenant_hold = await service.place_hold(
        admin(tenant), LegalHoldIn(scope="tenant", reference="AUDIT-2026", reason="Regulator")
    )
    await service.release_hold(admin(tenant), hold.id, "Matter closed")
    assert (await sweeper(app_db, storage, tenant).sweep(tenant)).total == 0  # tenant hold
    await service.release_hold(admin(tenant), tenant_hold.id, "Audit closed")
    assert (await sweeper(app_db, storage, tenant).sweep(tenant)).source_records == 1

    with pytest.raises(DomainError) as raised:
        await service.release_hold(admin(tenant), hold.id, "again")
    assert raised.value.code == "hold_released"
    actions = [e.action for e in await audit_actions(app_db, tenant, "privacy.legal_hold_placed")]
    assert len(actions) == 2


# ----- access audit -----


async def test_reading_a_report_is_audited(app_db: Database, make_tenant: TenantFactory) -> None:
    tenant = await make_tenant()
    seeded = await seed_application(app_db, tenant)
    interview_id = await schedule(app_db, seeded)
    reader = Actor(tenant_id=tenant, label="recruiter:r1", correlation_id=uuid4())
    await InterviewService(app_db).get(reader, interview_id)
    assert await audit_actions(app_db, tenant, "data.accessed") == []  # nothing decrypted yet

    await complete(app_db, tenant, interview_id)
    detail = await InterviewService(app_db).get(reader, interview_id)
    assert detail.report == REPORT
    [event] = await audit_actions(app_db, tenant, "data.accessed")
    assert (event.actor, event.subject_type, event.subject_id) == (
        "recruiter:r1", "interview", str(interview_id),
    )  # fmt: skip
    assert event.details["data_classes"] == ["interview_transcript"]
    assert event.details["candidate_id"] == str(seeded.candidate_id)


# ----- data subjects -----


async def test_subject_link_lookup_export_and_erasure(
    app_db: Database, make_tenant: TenantFactory
) -> None:
    tenant = await make_tenant()
    storage = InMemoryObjectStorage()
    legacy = await seed_legacy(app_db, tenant, storage)
    await backfill(app_db, storage, tenant).run_until_done()
    candidate_id = legacy["seeded"].candidate_id
    service = PrivacyService(app_db, storage)
    principal = uuid4()

    found = await service.lookup(
        admin(tenant), ContactLookupIn(kind=ContactKind.EMAIL, value="Asha.Legacy@Example.in")
    )
    assert found.candidate_ids == (candidate_id,)
    link = await service.link_subject(admin(tenant), principal, candidate_id)
    assert link.principal_id == principal
    assert (await service.link_subject(admin(tenant), principal, candidate_id)).linked_at == (
        link.linked_at
    )
    with pytest.raises(DomainError) as raised:
        await service.link_subject(admin(tenant), uuid4(), candidate_id)
    assert raised.value.code == "candidate_linked_elsewhere"

    inventory = await service.inventory(admin(tenant), principal)
    assert inventory.candidate_ids == (candidate_id,)
    assert inventory.contacts == ({"kind": "email", "masked_value": "********e.in"},)
    exported = await service.export(admin(tenant), principal)
    assert {"kind": "email", "value": LEGACY_EMAIL} in exported.contacts
    assert exported.interview_documents[0]["report"] == REPORT
    assert len(await audit_actions(app_db, tenant, "data.accessed")) == 1

    hold = await service.place_hold(
        admin(tenant),
        LegalHoldIn(scope="candidate", candidate_id=candidate_id, reference="M-9", reason="Case"),
    )
    with pytest.raises(DomainError) as refused:
        await service.erase(admin(tenant), principal, ErasureIn(request_reference="erase-1"))
    assert refused.value.status_code == 409 and refused.value.code == "legal_hold"
    assert len(await audit_actions(app_db, tenant, "privacy.subject_erasure_refused")) == 1
    await service.release_hold(admin(tenant), hold.id, "Closed")

    receipt = await service.erase(admin(tenant), principal, ErasureIn(request_reference="erase-1"))
    assert receipt.candidate_ids == (candidate_id,)
    assert receipt.counts["contacts"] == 1 and receipt.counts["documents"] == 1
    assert receipt.counts["reports"] == 1 and receipt.counts["source_records"] == 0
    async with app_db.tenant_transaction(tenant) as session:
        candidate = await session.get_one(Candidate, candidate_id)
        contacts = await session.scalar(select(func.count()).select_from(CandidateContact))
        cv = await session.get_one(CandidateCV, legacy["cv_id"])
        row = await session.get_one(Interview, legacy["interview_id"])
        receipt_event = await session.get_one(AuditEvent, receipt.receipt_id)
    assert candidate.full_name == "Erased candidate" and candidate.skills == []
    assert contacts == 0 and cv.purged_at is not None
    assert row.report_purged_at is not None and row.handoff_purged_at is not None
    assert not any(key.startswith(f"cv/{tenant}") for key in storage.objects)
    assert receipt_event.action == "privacy.subject_erased"
    assert (await service.inventory(admin(tenant), principal)).erased_at is not None


# ----- API -----


async def test_privacy_routes_are_admin_only(tenant_client: TenantClient) -> None:
    for role in (Role.RECRUITER, Role.OPERATOR):
        denied = await tenant_client.request("GET", "/v1/privacy/retention-policies", role=role)
        assert denied.status_code == 403
    listed = await tenant_client.request("GET", "/v1/privacy/retention-policies", role=Role.ADMIN)
    assert listed.status_code == 200
    codes = {item["code"] for item in listed.json()["items"]}
    assert codes == {
        "sourcing_raw_record", "candidate_contact", "candidate_cv", "interview_transcript",
        "interview_schedule",
    }  # fmt: skip
    assert all(
        item["approval_status"] == "default_pending_approval" for item in listed.json()["items"]
    )
    unknown = await tenant_client.request(
        "PUT",
        "/v1/privacy/retention-policies/nope",
        role=Role.ADMIN,
        json={"retention_days": 10, "reason": "x"},
    )
    assert unknown.status_code == 404
    export = await tenant_client.request(
        "GET", f"/v1/privacy/subjects/{uuid4()}/export", role=Role.ADMIN
    )
    assert export.status_code == 422  # confirm=true is required
    # The first rotation of a tenant without keys provisions version 1; the next one rotates.
    for expected in (1, 2):
        rotated = await tenant_client.request(
            "POST", "/v1/privacy/data-keys/rotate", role=Role.ADMIN
        )
        assert rotated.status_code == 200 and rotated.json()["key_version"] == expected
