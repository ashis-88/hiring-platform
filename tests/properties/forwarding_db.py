"""Builds a candidate, a job and an application directly in the database for forwarding
properties, without going through partners or the pipeline."""

import base64
import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import insert

from hiring_platform.cv.storage import InMemoryObjectStorage, cv_object_key
from hiring_platform.persistence.database import Database
from hiring_platform.persistence.models import (
    Application,
    Candidate,
    CandidateContact,
    CandidateCV,
    JobOpening,
    JobSkillRequirement,
    JobSlot,
)


@dataclass(frozen=True)
class Scenario:
    email: bool
    phone: bool
    experience: Decimal | None
    location: str | None
    cv: bytes | None
    snapshot_allowed: bool
    required: list[str]
    preferred: list[str]
    slot_offsets_days: list[int]
    skills: list[str]


@dataclass(frozen=True)
class Seeded:
    tenant_id: UUID
    application_id: UUID


async def seed(
    db: Database, tenant_id: UUID, storage: InMemoryObjectStorage, s: Scenario
) -> Seeded:
    job_id, candidate_id, application_id = uuid4(), uuid4(), uuid4()
    now = datetime.now(UTC)
    async with db.tenant_transaction(tenant_id) as session:
        await session.execute(
            insert(JobOpening).values(
                id=job_id, tenant_id=tenant_id, status="open", title="Engineer",
                jd_full_text="Build things.", role_title="Engineer", company_name="Acme",
                company_location="Pune", allow_profile_snapshot_cv=s.snapshot_allowed,
            )
        )  # fmt: skip
        for kind, names in (("required", s.required), ("preferred", s.preferred)):
            for index, name in enumerate(names):
                await session.execute(
                    insert(JobSkillRequirement).values(
                        id=uuid4(), tenant_id=tenant_id, job_id=job_id,
                        requirement_id=f"{kind[0]}{index}", kind=kind, name=name,
                    )
                )  # fmt: skip
        for offset in sorted(set(s.slot_offsets_days)):
            start = (now + timedelta(days=offset)).replace(second=0, microsecond=0)
            local = start.astimezone(UTC).replace(tzinfo=None)
            await session.execute(
                insert(JobSlot).values(
                    id=uuid4(), tenant_id=tenant_id, job_id=job_id,
                    local_start=local.strftime("%Y-%m-%dT%H:%M"), timezone_name="UTC",
                    duration_minutes=30, starts_at_utc=start,
                )
            )  # fmt: skip
        await session.execute(
            insert(Candidate).values(
                id=candidate_id, tenant_id=tenant_id, full_name="Asha Rao", location=s.location,
                total_experience_years=s.experience, skills=s.skills,
            )
        )  # fmt: skip
        if s.email:
            await session.execute(
                insert(CandidateContact).values(
                    id=uuid4(), tenant_id=tenant_id, candidate_id=candidate_id, kind="email",
                    value_normalized=f"asha.{candidate_id.hex[:8]}@example.in",
                )
            )  # fmt: skip
        if s.phone:
            await session.execute(
                insert(CandidateContact).values(
                    id=uuid4(), tenant_id=tenant_id, candidate_id=candidate_id, kind="phone",
                    value_normalized=f"+9198{int(candidate_id.hex[:8], 16) % 10**8:08d}",
                )
            )  # fmt: skip
        if s.cv is not None:
            sha = hashlib.sha256(s.cv).hexdigest()
            key = cv_object_key(tenant_id, candidate_id, sha)
            await storage.put(key, s.cv, "application/pdf")
            await session.execute(
                insert(CandidateCV).values(
                    id=uuid4(), tenant_id=tenant_id, candidate_id=candidate_id,
                    provider="naukri", object_key=key, filename="cv.pdf",
                    media_type="application/pdf", size_bytes=len(s.cv), sha256=sha,
                    status="accepted", is_current=True,
                )
            )  # fmt: skip
        await session.execute(
            insert(Application).values(
                id=application_id, tenant_id=tenant_id, job_id=job_id,
                candidate_id=candidate_id, status="incomplete", correlation_id=uuid4(),
            )
        )  # fmt: skip
    return Seeded(tenant_id, application_id)


PDF = b"%PDF-1.7 " + base64.b64encode(b"resume")
