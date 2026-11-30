"""Job-opening API contracts.

Field limits mirror the Outreach_Service ``outreach-request-v1`` contract, so a job that passes here
can always be forwarded without truncation.
"""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from hiring_platform.domain.enums import ForwardingMode, JobStatus, SourceProvider

MAX_SKILLS = 100
MAX_SLOTS = 100
MAX_SLOT_DURATION_MINUTES = 1440

ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
LongText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50_000)]
RequirementId = Annotated[
    str, StringConstraints(strip_whitespace=True, pattern=r"^[a-z0-9][a-z0-9_.-]{0,63}$")
]
Years = Annotated[Decimal, Field(ge=0, le=70, max_digits=4, decimal_places=2)]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SkillRequirementIn(StrictModel):
    requirement_id: RequirementId
    name: ShortText
    minimum_years: int | None = Field(default=None, ge=0, le=70)


class SlotIn(StrictModel):
    local_start: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=10, max_length=32)
    ]
    timezone_name: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)
    ]
    duration_minutes: int = Field(gt=0, le=MAX_SLOT_DURATION_MINUTES)


class MatchFilterIn(StrictModel):
    min_years: Years | None = None
    max_years: Years | None = None
    locations: tuple[ShortText, ...] = Field(default=(), max_length=100)
    min_required_skills: int = Field(default=0, ge=0, le=MAX_SKILLS)

    @model_validator(mode="after")
    def _range(self) -> Self:
        if (
            self.min_years is not None
            and self.max_years is not None
            and self.min_years > self.max_years
        ):
            raise ValueError("min_years must not exceed max_years")
        return self


class JobFields(StrictModel):
    """Fields shared by create and update. On update every field is optional and lists replace."""

    title: ShortText
    jd_full_text: LongText
    role_title: ShortText
    company_name: ShortText
    company_location: ShortText
    seniority: ShortText | None = None
    required_skills: tuple[SkillRequirementIn, ...] = Field(default=(), max_length=MAX_SKILLS)
    preferred_skills: tuple[SkillRequirementIn, ...] = Field(default=(), max_length=MAX_SKILLS)
    slots: tuple[SlotIn, ...] = Field(default=(), max_length=MAX_SLOTS)
    match_filter: MatchFilterIn = MatchFilterIn()
    forwarding_mode: ForwardingMode = ForwardingMode.MANUAL_APPROVAL
    daily_forward_cap: int | None = Field(default=None, gt=0, le=10_000)
    allow_profile_snapshot_cv: bool = False


class JobCreate(JobFields):
    pass


class JobUpdate(StrictModel):
    title: ShortText | None = None
    jd_full_text: LongText | None = None
    role_title: ShortText | None = None
    company_name: ShortText | None = None
    company_location: ShortText | None = None
    seniority: ShortText | None = None
    required_skills: tuple[SkillRequirementIn, ...] | None = Field(
        default=None, max_length=MAX_SKILLS
    )
    preferred_skills: tuple[SkillRequirementIn, ...] | None = Field(
        default=None, max_length=MAX_SKILLS
    )
    slots: tuple[SlotIn, ...] | None = Field(default=None, max_length=MAX_SLOTS)
    match_filter: MatchFilterIn | None = None
    forwarding_mode: ForwardingMode | None = None
    daily_forward_cap: int | None = Field(default=None, gt=0, le=10_000)
    allow_profile_snapshot_cv: bool | None = None


class ProviderRefIn(StrictModel):
    provider: SourceProvider
    external_job_ref: ShortText


class ProviderRefsIn(StrictModel):
    refs: tuple[ProviderRefIn, ...] = Field(max_length=50)


class SkillRequirementOut(StrictModel):
    requirement_id: str
    name: str
    minimum_years: int | None


class SlotOut(StrictModel):
    id: UUID
    local_start: str
    timezone_name: str
    duration_minutes: int
    starts_at_utc: datetime


class MatchFilterOut(StrictModel):
    min_years: Decimal | None
    max_years: Decimal | None
    locations: tuple[str, ...]
    min_required_skills: int


class JobOut(StrictModel):
    id: UUID
    status: JobStatus
    title: str
    jd_full_text: str
    role_title: str
    company_name: str
    company_location: str
    seniority: str | None
    required_skills: tuple[SkillRequirementOut, ...]
    preferred_skills: tuple[SkillRequirementOut, ...]
    slots: tuple[SlotOut, ...]
    match_filter: MatchFilterOut
    forwarding_mode: ForwardingMode
    daily_forward_cap: int | None
    allow_profile_snapshot_cv: bool
    provider_refs: tuple[ProviderRefIn, ...]
    version: int
    created_at: datetime
    updated_at: datetime
    opened_at: datetime | None
    closed_at: datetime | None


class JobSummaryOut(StrictModel):
    id: UUID
    status: JobStatus
    title: str
    company_name: str
    version: int
    created_at: datetime


class JobListOut(StrictModel):
    items: tuple[JobSummaryOut, ...]
