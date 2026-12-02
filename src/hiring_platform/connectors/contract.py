"""The configurable partner contract.

The real Naukri (Info Edge RMS/Resdex partner API) and LinkedIn (Job Postings, Apply Connect,
Recruiter System Connect) specifications are released only under partner agreements. So the
production adapter does not hard-code endpoints or field names: everything partner-specific (auth
scheme, paths, query parameters, pagination, webhook signature construction, field mappings) comes
from a versioned contract file. The files bundled under ``contracts/partners`` are assumptions
marked ``UNCERTIFIED — replace with partner-provided spec``; replacing a file with the
partner-provided contract (and certifying it, see ``docs/provider-connectors.md``) is the only
change the real contract needs.

Production refuses a contract whose ``certification.status`` is not ``certified``.
"""

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from hiring_platform.connectors.paths import validate_path
from hiring_platform.domain.enums import SourceProvider

UNCERTIFIED_NOTICE = "UNCERTIFIED — replace with partner-provided spec"

_PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")
PATH_PLACEHOLDERS = frozenset({"profile_id", "resume_id", "provider_job_ref", "external_id"})
_HEADER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9\-]{0,63}$")


class ContractError(ValueError):
    """The contract file is missing, unreadable or invalid."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)


def _check_path(value: str | None) -> str | None:
    return None if value is None else validate_path(value)


class EndpointSpec(_Model):
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"] = "GET"
    #: Relative to the configured base URL. ``{profile_id}``-style placeholders are URL-encoded.
    path: str = Field(min_length=1, max_length=512)
    headers: dict[str, str] = Field(default_factory=dict)

    @field_validator("path")
    @classmethod
    def _path(cls, value: str) -> str:
        if not value.startswith("/") or "//" in value or ".." in value or "?" in value:
            raise ValueError("endpoint paths start with '/' and carry no query or '..'")
        unknown = set(_PLACEHOLDER.findall(value)) - PATH_PLACEHOLDERS
        if unknown:
            raise ValueError(f"unknown path placeholders: {sorted(unknown)}")
        return value

    @field_validator("headers")
    @classmethod
    def _headers(cls, value: dict[str, str]) -> dict[str, str]:
        for name in value:
            if not _HEADER.fullmatch(name) or name.lower() == "authorization":
                raise ValueError(f"invalid static header {name!r}")
        return value


class PaginationSpec(_Model):
    kind: Literal["cursor", "offset", "none"] = "none"
    cursor_param: str | None = None
    next_cursor_path: str | None = None
    start_param: str | None = None
    count_param: str | None = None
    total_path: str | None = None

    check_paths = field_validator("next_cursor_path", "total_path")(_check_path)

    @model_validator(mode="after")
    def _complete(self) -> "PaginationSpec":
        if self.kind == "cursor" and not (self.cursor_param and self.next_cursor_path):
            raise ValueError("cursor pagination needs cursor_param and next_cursor_path")
        if self.kind == "offset" and not (self.start_param and self.count_param):
            raise ValueError("offset pagination needs start_param and count_param")
        return self


class AuthSpec(_Model):
    kind: Literal["api_key", "oauth2_client_credentials"]
    api_key_header: str = "X-Api-Key"
    api_key_prefix: str = ""
    token_url: str | None = None
    client_auth: Literal["client_secret_post", "client_secret_basic"] = "client_secret_post"
    scopes: tuple[str, ...] = ()
    #: Refresh a token this long before it expires.
    token_refresh_skew_seconds: int = Field(default=120, ge=0, le=3600)

    @model_validator(mode="after")
    def _complete(self) -> "AuthSpec":
        if self.kind == "oauth2_client_credentials" and not self.token_url:
            raise ValueError("oauth2_client_credentials needs token_url")
        if self.kind == "api_key" and not _HEADER.fullmatch(self.api_key_header):
            raise ValueError("invalid api_key_header")
        return self


class SearchParams(_Model):
    keywords: str | None = None
    locations: str | None = None
    min_years: str | None = None
    max_years: str | None = None


class SearchSpec(_Model):
    endpoint: EndpointSpec
    params: SearchParams = SearchParams()
    list_separator: str = ","
    page_size: int = Field(default=20, ge=1, le=500)
    page_size_param: str | None = None
    pagination: PaginationSpec = PaginationSpec()
    items_path: str
    id_path: str

    check_paths = field_validator("items_path", "id_path")(_check_path)


type TimeFormat = Literal["iso8601", "epoch_millis", "epoch_seconds"]


class ListingSpec(_Model):
    """A provider-side list of records changed in a time window, used only for reconciliation."""

    endpoint: EndpointSpec
    window_start_param: str
    window_end_param: str | None = None
    time_format: TimeFormat = "iso8601"
    page_size: int = Field(default=100, ge=1, le=1000)
    page_size_param: str | None = None
    pagination: PaginationSpec = PaginationSpec()
    items_path: str
    id_path: str
    job_ref_path: str | None = None
    last_modified_path: str | None = None
    last_modified_format: TimeFormat = "iso8601"

    check_paths = field_validator("items_path", "id_path", "job_ref_path", "last_modified_path")(
        _check_path
    )


class PositionsMap(_Model):
    path: str
    title: str | None = None
    employer: str | None = None
    start_year: str
    start_month: str | None = None
    end_year: str | None = None
    end_month: str | None = None

    check_paths = field_validator(
        "path", "title", "employer", "start_year", "start_month", "end_year", "end_month"
    )(_check_path)


class EducationMap(_Model):
    path: str
    degree: str | None = None
    institute: str | None = None
    year: str | None = None

    check_paths = field_validator("path", "degree", "institute", "year")(_check_path)


class ProfileFieldMap(_Model):
    """Partner field path for each ``sourced-candidate-v1`` field. Unmapped fields stay empty."""

    source_profile_id: str
    full_name: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    emails: str | None = None
    phones: str | None = None
    profile_url: str | None = None
    current_location: str | None = None
    preferred_locations: str | None = None
    current_title: str | None = None
    current_employer: str | None = None
    skills: str | None = None
    #: When the skills field is one string, split it on this separator.
    skills_separator: str | None = None
    total_experience_years: str | None = None
    experience_years: str | None = None
    experience_months: str | None = None
    experience_text: str | None = None
    positions: PositionsMap | None = None
    education: EducationMap | None = None
    notice_period_days: str | None = None
    notice_period_text: str | None = None
    compensation_amount: str | None = None
    compensation_currency: str | None = None
    compensation_default_currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    resume_id: str | None = None
    resume_filename: str | None = None
    resume_media_type: str | None = None
    provider_job_ref: str | None = None
    last_modified: str | None = None
    last_modified_format: TimeFormat = "iso8601"

    check_paths = field_validator(
        "source_profile_id",
        "full_name",
        "first_name",
        "last_name",
        "emails",
        "phones",
        "profile_url",
        "current_location",
        "preferred_locations",
        "current_title",
        "current_employer",
        "skills",
        "total_experience_years",
        "experience_years",
        "experience_months",
        "experience_text",
        "notice_period_days",
        "notice_period_text",
        "compensation_amount",
        "compensation_currency",
        "resume_id",
        "resume_filename",
        "resume_media_type",
        "provider_job_ref",
        "last_modified",
    )(_check_path)

    @model_validator(mode="after")
    def _name(self) -> "ProfileFieldMap":
        if self.full_name is None and self.first_name is None:
            raise ValueError("map full_name or first_name (with last_name)")
        return self


class ProfileSpec(_Model):
    endpoint: EndpointSpec
    #: When the profile response wraps the profile (``{"data": {...}}``), the path to it.
    envelope_path: str | None = None
    fields: ProfileFieldMap

    check_paths = field_validator("envelope_path")(_check_path)


class CvSpec(_Model):
    endpoint: EndpointSpec


class WebhookChallengeSpec(_Model):
    """An endpoint-ownership challenge answered on ``GET`` (LinkedIn: ``challengeCode``, answered
    with ``challengeResponse`` = hex HMAC-SHA256 of the code under the app's client secret,
    https://learn.microsoft.com/en-us/linkedin/shared/api-guide/webhook-validation)."""

    query_param: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
    echo_field: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
    response_field: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")


class WebhookSpec(_Model):
    """How the partner signs and shapes applicant webhooks."""

    signature_header: str
    #: The signed-timestamp header. Without one there is no freshness window and replay
    #: protection rests on the delivery-id ledger alone (which is never pruned).
    timestamp_header: str | None = None
    #: A per-delivery identifier header, when the partner sends one.
    delivery_id_header: str | None = None
    #: Or a per-delivery identifier in the body (read only after the signature verified).
    #: Without either, the signature itself is the delivery identity.
    delivery_id_path: str | None = None
    algorithm: Literal["hmac-sha256"] = "hmac-sha256"
    encoding: Literal["hex", "base64"] = "hex"
    #: A prefix on the signature header value (``sha256=``), stripped before comparison.
    signature_prefix: str = ""
    #: The string-to-sign: literal text plus ``{timestamp}``, ending in ``{body}`` (the raw bytes).
    signed_payload: str = "{timestamp}.{body}"
    timestamp_format: Literal["unix_seconds", "unix_millis", "iso8601"] = "unix_seconds"
    event_id_path: str
    items_path: str
    #: Path to the profile object inside one item; ``None`` when the item is the profile.
    item_profile_path: str | None = None
    batch_job_ref_path: str | None = None
    item_job_ref_path: str | None = None
    challenge: WebhookChallengeSpec | None = None

    check_paths = field_validator(
        "event_id_path",
        "items_path",
        "item_profile_path",
        "batch_job_ref_path",
        "item_job_ref_path",
        "delivery_id_path",
    )(_check_path)

    @field_validator("signature_header", "timestamp_header", "delivery_id_header")
    @classmethod
    def _header(cls, value: str | None) -> str | None:
        if value is not None and not _HEADER.fullmatch(value):
            raise ValueError(f"invalid header name {value!r}")
        return None if value is None else value.lower()

    @model_validator(mode="after")
    def _signed_payload(self) -> "WebhookSpec":
        template = self.signed_payload
        if not template.endswith("{body}") or template.count("{body}") != 1:
            raise ValueError("signed_payload must end with {body} and contain it once")
        if set(_PLACEHOLDER.findall(template)) - {"timestamp", "body"}:
            raise ValueError("signed_payload may only use {timestamp} and {body}")
        if "{timestamp}" in template and self.timestamp_header is None:
            raise ValueError("signed_payload uses {timestamp} but no timestamp_header is set")
        return self


class JobPostOperation(_Model):
    endpoint: EndpointSpec
    #: Fixed values set in the request body, by partner path
    #: (``elements.0.jobPostingOperationType``).
    constants: dict[str, Any] = Field(default_factory=dict)

    @field_validator("constants")
    @classmethod
    def _constant_paths(cls, value: dict[str, Any]) -> dict[str, Any]:
        for path in value:
            validate_path(path)
        return value


JOB_POSTING_FIELDS = frozenset(
    {"external_id", "title", "description", "company_name", "location", "seniority",
     "provider_job_ref"}
)


class JobPostSpec(_Model):
    create: JobPostOperation | None = None
    update: JobPostOperation | None = None
    close: JobPostOperation | None = None
    #: Our field name (see ``JobPosting``) -> partner request path.
    fields: dict[str, str]
    provider_ref_path: str | None = None
    status_path: str | None = None
    #: Statuses meaning "accepted, processing asynchronously" (LinkedIn returns 202 per element).
    async_statuses: tuple[str, ...] = ()
    #: Statuses meaning failure inside a 200 response (LinkedIn batch responses).
    error_statuses: tuple[str, ...] = ()

    check_paths = field_validator("provider_ref_path", "status_path")(_check_path)

    @field_validator("fields")
    @classmethod
    def _fields(cls, value: dict[str, str]) -> dict[str, str]:
        unknown = set(value) - JOB_POSTING_FIELDS
        if unknown:
            raise ValueError(f"unknown job posting fields: {sorted(unknown)}")
        for path in value.values():
            validate_path(path)
        return value


class QuotaSpec(_Model):
    """Default per-tenant token bucket. Operators can override it per tenant."""

    capacity: int = Field(default=60, ge=1, le=1_000_000)
    refill_per_minute: float = Field(default=60.0, gt=0, le=1_000_000)
    #: Used when a 429 carries no ``Retry-After``.
    default_retry_after_seconds: int = Field(default=60, ge=1, le=86_400)


class CertificationSpec(_Model):
    status: Literal["uncertified", "certified"]
    #: Where this contract came from: ``assumed`` or the partner document reference.
    source: str = Field(min_length=1, max_length=500)
    certified_at: str | None = None
    #: Path or reference to the certification evidence (``connector-certification-v1``).
    evidence: str | None = None
    notes: str = ""

    @model_validator(mode="after")
    def _certified_needs_evidence(self) -> "CertificationSpec":
        if self.status == "certified" and not (self.certified_at and self.evidence):
            raise ValueError("a certified contract records certified_at and evidence")
        return self


class PartnerContract(_Model):
    notice: str = Field(alias="_notice")
    contract_id: str = Field(pattern=r"^[a-z][a-z0-9.\-]{2,127}$")
    version: str = Field(min_length=1, max_length=64)
    provider: SourceProvider
    certification: CertificationSpec
    #: Public documentation the names were aligned with, when any exists.
    documentation: tuple[str, ...] = ()
    auth: AuthSpec
    default_headers: dict[str, str] = Field(default_factory=dict)
    search: SearchSpec | None = None
    profile: ProfileSpec
    cv: CvSpec | None = None
    webhook: WebhookSpec | None = None
    job_posts: JobPostSpec | None = None
    listings: dict[Literal["applicant", "profile"], ListingSpec] = Field(default_factory=dict)
    quota: QuotaSpec = QuotaSpec()
    #: A side-effect-free GET used by readiness and certification. Optional.
    health_probe: EndpointSpec | None = None

    @field_validator("default_headers")
    @classmethod
    def _headers(cls, value: dict[str, str]) -> dict[str, str]:
        for name in value:
            if not _HEADER.fullmatch(name) or name.lower() == "authorization":
                raise ValueError(f"invalid default header {name!r}")
        return value

    @model_validator(mode="after")
    def _notice_matches(self) -> "PartnerContract":
        if self.certification.status == "uncertified" and UNCERTIFIED_NOTICE not in self.notice:
            raise ValueError(
                f"an uncertified contract must carry the notice {UNCERTIFIED_NOTICE!r}"
            )
        if self.health_probe is not None and self.health_probe.method != "GET":
            raise ValueError("health_probe must be a GET")
        return self


@dataclass(frozen=True, slots=True)
class LoadedContract:
    contract: PartnerContract
    path: str
    sha256: str

    @property
    def certified(self) -> bool:
        return self.contract.certification.status == "certified"


def load_contract(path: str | Path, *, provider: SourceProvider) -> LoadedContract:
    file = Path(path)
    try:
        raw = file.read_bytes()
    except OSError as exc:
        raise ContractError(f"cannot read the {provider.value} contract at {file}") from exc
    try:
        contract = PartnerContract.model_validate_json(raw)
    except ValueError as exc:
        raise ContractError(f"the {provider.value} contract at {file} is invalid: {exc}") from exc
    if contract.provider is not provider:
        raise ContractError(f"{file} is a {contract.provider.value} contract, not {provider.value}")
    return LoadedContract(contract=contract, path=str(file), sha256=hashlib.sha256(raw).hexdigest())
