"""Builds and validates ``outreach-request-v1`` submissions (Requirements 10.3, 10.4).

A request is validated twice before it is sent: against the vendored JSON schema generated from
the Outreach_Service's own model, and against the semantic rules that service applies after
schema validation (unique requirement IDs, at least one required skill and slot, valid IANA
zones, no DST-gap or ambiguous slot times, CV checksum). A request that fails here is a bug or a
data problem on our side and is never sent.
"""

import base64
import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from importlib import resources
from typing import Any
from uuid import UUID

from jsonschema import Draft202012Validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hiring_platform.cv.profile_snapshot import SNAPSHOT_FILENAME, SnapshotFacts, render_snapshot
from hiring_platform.cv.sniff import TEXT
from hiring_platform.cv.storage import ObjectStoragePort
from hiring_platform.domain.enums import ContactKind, SkillKind
from hiring_platform.jobs.slots import SlotError, normalize_slot
from hiring_platform.persistence.models import (
    Application,
    Candidate,
    CandidateContact,
    CandidateCV,
    CandidateSourceProfile,
    JobOpening,
    JobSkillRequirement,
    JobSlot,
)
from hiring_platform.protection.fields import contact_value
from hiring_platform.protection.objects import read_cv
from hiring_platform.protection.session import tenant_cipher

CONTRACT_VERSION = "outreach-request-v1"
MAX_CLAIMED_SKILLS = 100


@dataclass(frozen=True, slots=True)
class BuildProblem:
    location: str
    code: str
    message: str


class RequestBuildError(Exception):
    def __init__(self, problems: list[BuildProblem]) -> None:
        super().__init__("; ".join(f"{p.location}: {p.code}" for p in problems))
        self.problems = problems

    def to_json(self) -> list[dict[str, str]]:
        return [
            {"location": p.location, "code": p.code, "message": p.message} for p in self.problems
        ]


@dataclass(frozen=True, slots=True)
class BuiltRequest:
    payload: dict[str, Any]
    cv_source: str  # "cv" or "profile_snapshot"


@lru_cache(maxsize=1)
def outreach_schema() -> dict[str, Any]:
    text = (
        resources.files("hiring_platform.forwarding")
        .joinpath("outreach-request-v1.schema.json")
        .read_text(encoding="utf-8")
    )
    schema: dict[str, Any] = json.loads(text)
    return schema


@lru_cache(maxsize=1)
def _validator() -> Draft202012Validator:
    return Draft202012Validator(outreach_schema())


def validate_request(payload: dict[str, Any]) -> list[BuildProblem]:
    problems = [
        BuildProblem(
            location="/".join(str(part) for part in error.absolute_path) or "body",
            code=f"schema_{error.validator}",
            message=error.message[:300],
        )
        for error in sorted(_validator().iter_errors(payload), key=lambda e: list(e.absolute_path))
    ]
    if problems:
        return problems

    requirements = payload["skill_requirements"]
    ids = [
        item["requirement_id"] for item in (*requirements["required"], *requirements["preferred"])
    ]
    if not requirements["required"]:
        problems.append(BuildProblem("skill_requirements/required", "required_skills_empty",
                                     "At least one required skill is needed."))  # fmt: skip
    if len(ids) != len(set(ids)):
        problems.append(BuildProblem("skill_requirements", "duplicate_skill_requirement",
                                     "Requirement IDs must be unique."))  # fmt: skip
    if not payload["allowed_slots"]:
        problems.append(BuildProblem("allowed_slots", "allowed_slots_empty",
                                     "At least one future slot is required."))  # fmt: skip
    seen: set[tuple[datetime, int]] = set()
    for index, slot in enumerate(payload["allowed_slots"]):
        try:
            value = normalize_slot(
                slot["local_start"], slot["timezone_name"], slot["duration_minutes"]
            )
        except SlotError as exc:
            problems.append(BuildProblem(f"allowed_slots/{index}", exc.problem.value, "Bad slot."))
            continue
        key = (value.starts_at_utc, value.duration_minutes)
        if key in seen:
            problems.append(BuildProblem(f"allowed_slots/{index}", "duplicate_allowed_slot",
                                         "The slot repeats another slot."))  # fmt: skip
        seen.add(key)
    cv = payload["cv"]
    content = base64.b64decode(cv["content_base64"])
    if hashlib.sha256(content).hexdigest() != cv["sha256_checksum"]:
        problems.append(BuildProblem("cv/sha256_checksum", "cv_checksum_mismatch",
                                     "The checksum does not match the content."))  # fmt: skip
    return problems


def _utc(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


async def build_request(
    session: AsyncSession,
    storage: ObjectStoragePort,
    application: Application,
    *,
    now: datetime | None = None,
) -> BuiltRequest:
    moment = now or datetime.now(UTC)
    job = await session.scalar(select(JobOpening).where(JobOpening.id == application.job_id))
    candidate = await session.scalar(
        select(Candidate).where(Candidate.id == application.candidate_id)
    )
    assert job is not None and candidate is not None
    problems: list[BuildProblem] = []
    cipher = await tenant_cipher(session)

    # Decrypted here, for this request only; the lowest value of each kind is sent, as before.
    contacts = sorted(
        (row.kind, contact_value(cipher, row))
        for row in (
            await session.scalars(
                select(CandidateContact).where(CandidateContact.candidate_id == candidate.id)
            )
        ).all()
    )
    email = next((v for k, v in contacts if k == ContactKind.EMAIL.value), None)
    phone = next((v for k, v in contacts if k == ContactKind.PHONE.value), None)

    cv_row = await session.scalar(
        select(CandidateCV).where(CandidateCV.candidate_id == candidate.id, CandidateCV.is_current)
    )
    if cv_row is not None and cv_row.object_key and cv_row.media_type:
        content = await read_cv(storage, cipher, cv_row)
        cv = (cv_row.filename, cv_row.media_type, content)
        cv_source = "cv"
    elif job.allow_profile_snapshot_cv:
        providers = (
            await session.scalars(
                select(CandidateSourceProfile.provider).where(
                    CandidateSourceProfile.candidate_id == candidate.id
                )
            )
        ).all()
        content = render_snapshot(
            SnapshotFacts(
                full_name=candidate.full_name,
                providers=providers,
                location=candidate.location,
                preferred_locations=candidate.preferred_locations,
                total_experience_years=candidate.total_experience_years,
                current_title=candidate.current_title,
                current_employer=candidate.current_employer,
                notice_period_days=candidate.notice_period_days,
                skills=candidate.skills,
                education=candidate.education or [],
            )
        )
        cv = (SNAPSHOT_FILENAME, TEXT, content)
        cv_source = "profile_snapshot"
    else:
        problems.append(BuildProblem("cv", "cv_missing", "The candidate has no current CV."))
        cv = ("missing", TEXT, b"")
        cv_source = "cv"

    skills = (
        await session.scalars(
            select(JobSkillRequirement)
            .where(JobSkillRequirement.job_id == job.id)
            .order_by(JobSkillRequirement.requirement_id)
        )
    ).all()
    slots = (
        await session.scalars(
            select(JobSlot)
            .where(JobSlot.job_id == job.id, JobSlot.starts_at_utc > moment)
            .order_by(JobSlot.starts_at_utc)
        )
    ).all()

    def requirement(item: JobSkillRequirement) -> dict[str, Any]:
        value: dict[str, Any] = {"requirement_id": item.requirement_id, "name": item.name}
        if item.minimum_years is not None:
            value["minimum_years"] = item.minimum_years
        return value

    role_context: dict[str, Any] = {
        "role_title": job.role_title,
        "company_name": job.company_name,
        "company_location": job.company_location,
    }
    if job.seniority:
        role_context["seniority"] = job.seniority

    payload: dict[str, Any] = {
        "contract_version": CONTRACT_VERSION,
        "submitted_at": _utc(moment),
        "candidate": {
            "full_name": candidate.full_name,
            "email": email,
            "phone": phone,
            "location": candidate.location,
            "total_experience_years": (
                float(candidate.total_experience_years)
                if candidate.total_experience_years is not None
                else None
            ),
            "claimed_skills": list(candidate.skills)[:MAX_CLAIMED_SKILLS],
        },
        "cv": {
            "filename": cv[0],
            "media_type": cv[1],
            "content_base64": base64.b64encode(cv[2]).decode("ascii"),
            "sha256_checksum": hashlib.sha256(cv[2]).hexdigest(),
        },
        "job_description": {"title": job.title, "full_text": job.jd_full_text},
        "skill_requirements": {
            "required": [requirement(s) for s in skills if s.kind == SkillKind.REQUIRED.value],
            "preferred": [requirement(s) for s in skills if s.kind == SkillKind.PREFERRED.value],
        },
        "role_context": role_context,
        "allowed_slots": [
            {
                "local_start": s.local_start,
                "timezone_name": s.timezone_name,
                "duration_minutes": s.duration_minutes,
            }
            for s in slots
        ],
    }
    problems.extend(validate_request(payload))
    if problems:
        raise RequestBuildError(problems)
    return BuiltRequest(payload=payload, cv_source=cv_source)


def request_object_key(tenant_id: UUID, application_id: UUID, version: int) -> str:
    """Where the exact submitted body is kept, so retries resend identical bytes."""

    return f"forward/{tenant_id}/{application_id}/v{version}.json"
