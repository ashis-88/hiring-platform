"""``sourced-candidate-v1``: the provider-neutral candidate contract.

Source adapters produce this from partner payloads; nothing downstream of an adapter sees a
partner's field names. Only provider, profile identifier and full name are required, because
partner profiles are often partial and an incomplete candidate is still worth recording.

Experience can arrive in several shapes. The adapter fills whichever it has and normalization
reduces them to ``total_experience_years`` using this precedence: explicit decimal years, then
years-and-months, then free text, then position date ranges.
"""

from decimal import Decimal
from typing import Annotated, Final, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints

from hiring_platform.domain.enums import SourceProvider

SOURCED_CANDIDATE_V1: Final = "sourced-candidate-v1"

Text255 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
Text1k = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class YearMonth(ContractModel):
    year: int = Field(ge=1950, le=2100)
    month: int = Field(ge=1, le=12)

    def index(self) -> int:
        """Months since year 0, for interval arithmetic."""

        return self.year * 12 + (self.month - 1)


class Position(ContractModel):
    title: Text255 | None = None
    employer: Text255 | None = None
    start: YearMonth
    end: YearMonth | None = None


class YearsMonths(ContractModel):
    years: int = Field(ge=0, le=70)
    months: int = Field(ge=0, le=11)


class Education(ContractModel):
    degree: Text255 | None = None
    institute: Text255 | None = None
    year: int | None = Field(default=None, ge=1950, le=2100)


class Compensation(ContractModel):
    amount: Decimal = Field(ge=0, max_digits=14, decimal_places=2)
    currency: Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]


class ResumeRef(ContractModel):
    provider_resume_id: Text255
    filename: Text255 | None = None
    declared_media_type: Text255 | None = None


class SourcedCandidateV1(ContractModel):
    schema_version: Literal["sourced-candidate-v1"] = SOURCED_CANDIDATE_V1
    provider: SourceProvider
    source_profile_id: Text255
    full_name: Text255

    profile_url: Text1k | None = None
    emails: tuple[Text255, ...] = Field(default=(), max_length=10)
    phones: tuple[Text255, ...] = Field(default=(), max_length=10)
    current_location: Text255 | None = None
    preferred_locations: tuple[Text255, ...] = Field(default=(), max_length=20)

    total_experience_years: Decimal | None = Field(default=None, ge=0, le=70, decimal_places=2)
    experience_years_months: YearsMonths | None = None
    experience_text: Text255 | None = None
    positions: tuple[Position, ...] = Field(default=(), max_length=50)

    current_title: Text255 | None = None
    current_employer: Text255 | None = None
    skills: tuple[Text255, ...] = Field(default=(), max_length=200)
    education: tuple[Education, ...] = Field(default=(), max_length=20)
    notice_period_days: int | None = Field(default=None, ge=0, le=365)
    notice_period_text: Text255 | None = None
    expected_compensation: Compensation | None = None
    resume: ResumeRef | None = None
    provider_job_ref: Text255 | None = None
    last_modified: AwareDatetime | None = None


__all__ = [
    "SOURCED_CANDIDATE_V1",
    "Compensation",
    "Education",
    "Position",
    "ResumeRef",
    "SourcedCandidateV1",
    "YearMonth",
    "YearsMonths",
]
