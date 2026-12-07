"""SQLAlchemy ORM mappings.

The migrations are the source of truth for constraints, row-level security and grants. These
models map the same tables for typed access; ``tests/integration/test_schema.py`` fails if a table
or column here drifts from the migrated database.
"""

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import (
    ARRAY,
    BigInteger,
    Boolean,
    DateTime,
    Double,
    ForeignKey,
    Identity,
    Integer,
    Numeric,
    Text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    type_annotation_map = {
        UUID: PgUUID(as_uuid=True),
        datetime: DateTime(timezone=True),
        str: Text(),
        int: Integer(),
        bool: Boolean(),
        dict[str, Any]: JSONB(),
        list[Any]: JSONB(),
        list[str]: ARRAY(Text()),
        Decimal: Numeric(4, 2),
    }


class Tenant(Base):
    __tablename__ = "tenants"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    name: Mapped[str]
    created_at: Mapped[datetime]


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    digest: Mapped[str]
    role: Mapped[str]
    label: Mapped[str]
    created_at: Mapped[datetime]
    revoked_at: Mapped[datetime | None]


class SourceProviderSetting(Base):
    __tablename__ = "source_providers"

    tenant_id: Mapped[UUID] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(primary_key=True)
    enabled: Mapped[bool]
    disabled_reason: Mapped[str | None]
    disabled_at: Mapped[datetime | None]
    updated_at: Mapped[datetime]


class JobOpening(Base):
    __tablename__ = "job_openings"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    tenant_id: Mapped[UUID]
    status: Mapped[str]
    title: Mapped[str]
    jd_full_text: Mapped[str]
    role_title: Mapped[str]
    company_name: Mapped[str]
    company_location: Mapped[str]
    seniority: Mapped[str | None]
    forwarding_mode: Mapped[str]
    daily_forward_cap: Mapped[int | None]
    allow_profile_snapshot_cv: Mapped[bool]
    match_min_years: Mapped[Decimal | None]
    match_max_years: Mapped[Decimal | None]
    match_locations: Mapped[list[str]]
    match_min_required_skills: Mapped[int]
    version: Mapped[int]
    created_at: Mapped[datetime]
    updated_at: Mapped[datetime]
    opened_at: Mapped[datetime | None]
    closed_at: Mapped[datetime | None]


class JobSkillRequirement(Base):
    __tablename__ = "job_skill_requirements"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    tenant_id: Mapped[UUID]
    job_id: Mapped[UUID]
    requirement_id: Mapped[str]
    kind: Mapped[str]
    name: Mapped[str]
    minimum_years: Mapped[int | None]


class JobSlot(Base):
    __tablename__ = "job_slots"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    tenant_id: Mapped[UUID]
    job_id: Mapped[UUID]
    local_start: Mapped[str]
    timezone_name: Mapped[str]
    duration_minutes: Mapped[int]
    starts_at_utc: Mapped[datetime]


class JobProviderRef(Base):
    __tablename__ = "job_provider_refs"

    tenant_id: Mapped[UUID] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(primary_key=True)
    external_job_ref: Mapped[str] = mapped_column(primary_key=True)
    job_id: Mapped[UUID]


class SourcingQuery(Base):
    __tablename__ = "sourcing_queries"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    tenant_id: Mapped[UUID]
    job_id: Mapped[UUID]
    provider: Mapped[str]
    keywords: Mapped[list[str]]
    locations: Mapped[list[str]]
    min_years: Mapped[Decimal | None]
    max_years: Mapped[Decimal | None]
    result_cap: Mapped[int]
    interval_minutes: Mapped[int]
    enabled: Mapped[bool]
    next_run_at: Mapped[datetime]
    pending_trigger: Mapped[str | None]
    created_at: Mapped[datetime]
    updated_at: Mapped[datetime]


class SourcingRun(Base):
    __tablename__ = "sourcing_runs"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    tenant_id: Mapped[UUID]
    query_id: Mapped[UUID]
    trigger: Mapped[str]
    status: Mapped[str]
    cursor: Mapped[str | None]
    pages: Mapped[int]
    received: Mapped[int]
    quarantined: Mapped[int]
    error_code: Mapped[str | None]
    started_at: Mapped[datetime]
    ended_at: Mapped[datetime | None]
    updated_at: Mapped[datetime]


class WebhookEvent(Base):
    __tablename__ = "webhook_events"

    tenant_id: Mapped[UUID] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(primary_key=True)
    provider_event_id: Mapped[str] = mapped_column(primary_key=True)
    profile_count: Mapped[int]
    received_at: Mapped[datetime]


class RawSourceRecord(Base):
    __tablename__ = "raw_source_records"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    tenant_id: Mapped[UUID]
    provider: Mapped[str]
    received_via: Mapped[str]
    provider_event_id: Mapped[str | None]
    source_profile_id: Mapped[str | None]
    payload: Mapped[dict[str, Any]]
    payload_sha256: Mapped[str]
    sourcing_run_id: Mapped[UUID | None]
    job_id: Mapped[UUID | None]
    status: Mapped[str]
    quarantine_reason: Mapped[str | None]
    correlation_id: Mapped[UUID]
    received_at: Mapped[datetime]
    processed_at: Mapped[datetime | None]


class Candidate(Base):
    __tablename__ = "candidates"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    tenant_id: Mapped[UUID]
    full_name: Mapped[str]
    location: Mapped[str | None]
    preferred_locations: Mapped[list[str]]
    total_experience_years: Mapped[Decimal | None]
    current_title: Mapped[str | None]
    current_employer: Mapped[str | None]
    notice_period_days: Mapped[int | None]
    skills: Mapped[list[str]]
    education: Mapped[list[Any]]
    expected_compensation: Mapped[dict[str, Any] | None]
    merged_into: Mapped[UUID | None]
    version: Mapped[int]
    created_at: Mapped[datetime]
    updated_at: Mapped[datetime]


class CandidateSourceProfile(Base):
    __tablename__ = "candidate_source_profiles"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    tenant_id: Mapped[UUID]
    candidate_id: Mapped[UUID]
    provider: Mapped[str]
    source_profile_id: Mapped[str]
    profile_url: Mapped[str | None]
    last_modified: Mapped[datetime | None]
    last_raw_record_id: Mapped[UUID | None]
    normalized: Mapped[dict[str, Any]]


class CandidateContact(Base):
    __tablename__ = "candidate_contacts"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    tenant_id: Mapped[UUID]
    candidate_id: Mapped[UUID]
    kind: Mapped[str]
    value_normalized: Mapped[str]
    source_profile_id: Mapped[UUID | None]


class CandidateFieldProvenance(Base):
    __tablename__ = "candidate_field_provenance"

    tenant_id: Mapped[UUID] = mapped_column(primary_key=True)
    candidate_id: Mapped[UUID] = mapped_column(primary_key=True)
    field: Mapped[str] = mapped_column(primary_key=True)
    source_profile_id: Mapped[UUID]
    recorded_at: Mapped[datetime]


class CandidateDuplicateFlag(Base):
    __tablename__ = "candidate_duplicate_flags"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    tenant_id: Mapped[UUID]
    candidate_a: Mapped[UUID]
    candidate_b: Mapped[UUID]
    reason: Mapped[str]
    details: Mapped[dict[str, Any]]
    status: Mapped[str]
    resolved_by: Mapped[str | None]
    resolved_at: Mapped[datetime | None]
    created_at: Mapped[datetime]


class CandidateCV(Base):
    __tablename__ = "candidate_cvs"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    tenant_id: Mapped[UUID]
    candidate_id: Mapped[UUID]
    provider: Mapped[str]
    provider_resume_id: Mapped[str | None]
    object_key: Mapped[str | None]
    filename: Mapped[str]
    media_type: Mapped[str | None]
    size_bytes: Mapped[int | None] = mapped_column(BigInteger())
    sha256: Mapped[str | None]
    status: Mapped[str]
    rejection_reason: Mapped[str | None]
    is_current: Mapped[bool]
    fetched_at: Mapped[datetime]


class Application(Base):
    __tablename__ = "applications"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    tenant_id: Mapped[UUID]
    job_id: Mapped[UUID]
    candidate_id: Mapped[UUID]
    status: Mapped[str]
    match_result: Mapped[dict[str, Any] | None]
    match_override: Mapped[dict[str, Any] | None]
    missing_items: Mapped[list[str]]
    forward_version: Mapped[int]
    approved_by: Mapped[str | None]
    approved_at: Mapped[datetime | None]
    outreach_record_id: Mapped[UUID | None]
    outreach_intake_id: Mapped[UUID | None]
    last_forward_error: Mapped[dict[str, Any] | None]
    forwarded_at: Mapped[datetime | None]
    correlation_id: Mapped[UUID]
    version: Mapped[int]
    created_at: Mapped[datetime]
    updated_at: Mapped[datetime]


class OutboxCommand(Base):
    __tablename__ = "outbox_commands"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    tenant_id: Mapped[UUID]
    command_type: Mapped[str]
    payload: Mapped[dict[str, Any]]
    idempotency_key: Mapped[str]
    status: Mapped[str]
    attempts: Mapped[int]
    next_attempt_at: Mapped[datetime]
    lease_owner: Mapped[str | None]
    lease_token: Mapped[UUID | None]
    lease_expires_at: Mapped[datetime | None]
    last_error: Mapped[str | None]
    correlation_id: Mapped[UUID]
    created_at: Mapped[datetime]
    completed_at: Mapped[datetime | None]
    # W3C trace context of the enqueuing span (V2 task 12.1, migration 0006).
    trace_context: Mapped[dict[str, Any] | None]


class DeadLetter(Base):
    __tablename__ = "dead_letters"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    tenant_id: Mapped[UUID]
    command_id: Mapped[UUID]
    command_type: Mapped[str]
    reason: Mapped[str]
    payload: Mapped[dict[str, Any]]
    created_at: Mapped[datetime]


class PlatformFlags(Base):
    __tablename__ = "platform_flags"

    tenant_id: Mapped[UUID] = mapped_column(primary_key=True)
    forwarding_paused: Mapped[bool]
    paused_reason: Mapped[str | None]
    paused_at: Mapped[datetime | None]
    updated_at: Mapped[datetime]


class OutreachStatusEvent(Base):
    __tablename__ = "outreach_status_events"

    tenant_id: Mapped[UUID] = mapped_column(primary_key=True)
    event_id: Mapped[UUID] = mapped_column(primary_key=True)
    schema_version: Mapped[str]
    event_type: Mapped[str]
    outreach_record_id: Mapped[UUID]
    interview_status: Mapped[str]
    occurred_at: Mapped[datetime]
    sender_correlation_id: Mapped[UUID]
    document: Mapped[dict[str, Any]]
    body_sha256: Mapped[str]
    status: Mapped[str]
    application_id: Mapped[UUID | None]
    correlation_id: Mapped[UUID]
    received_at: Mapped[datetime]
    processed_at: Mapped[datetime | None]


class Interview(Base):
    __tablename__ = "interviews"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    tenant_id: Mapped[UUID]
    application_id: Mapped[UUID]
    job_id: Mapped[UUID]
    candidate_id: Mapped[UUID]
    outreach_record_id: Mapped[UUID]
    confirmed_slot_id: Mapped[UUID]
    starts_at: Mapped[datetime]
    local_datetime: Mapped[str]
    timezone_name: Mapped[str]
    duration_minutes: Mapped[int]
    meet_url: Mapped[str]
    calendar_event_id: Mapped[str]
    handoff: Mapped[dict[str, Any]]
    state: Mapped[str]
    next_action_at: Mapped[datetime | None]
    attempts: Mapped[int]
    last_error_code: Mapped[str | None]
    lease_owner: Mapped[str | None]
    lease_token: Mapped[UUID | None]
    lease_expires_at: Mapped[datetime | None]
    agent_session_id: Mapped[str | None]
    agent_bot_id: Mapped[str | None]
    agent_state: Mapped[str | None]
    failure_code: Mapped[str | None]
    failure_detail: Mapped[dict[str, Any] | None]
    report: Mapped[dict[str, Any] | None]
    prepared_at: Mapped[datetime | None]
    start_requested_at: Mapped[datetime | None]
    started_at: Mapped[datetime | None]
    agent_completed_at: Mapped[datetime | None]
    completed_at: Mapped[datetime | None]
    failed_at: Mapped[datetime | None]
    cancelled_at: Mapped[datetime | None]
    superseded_by: Mapped[UUID | None]
    source_event_id: Mapped[UUID | None]
    correlation_id: Mapped[UUID]
    version: Mapped[int]
    created_at: Mapped[datetime]
    updated_at: Mapped[datetime]


class AuditEvent(Base):
    __tablename__ = "audit_events"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    sequence_number: Mapped[int] = mapped_column(BigInteger(), Identity(always=True))
    tenant_id: Mapped[UUID]
    actor: Mapped[str]
    action: Mapped[str]
    subject_type: Mapped[str]
    subject_id: Mapped[str]
    outcome: Mapped[str]
    details: Mapped[dict[str, Any]]
    correlation_id: Mapped[UUID]
    occurred_at: Mapped[datetime]


# --- V2 task 13: provider connectors (migration 0004) ---


class ConnectorQuotaBucket(Base):
    __tablename__ = "connector_quota_buckets"

    tenant_id: Mapped[UUID] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(primary_key=True)
    capacity: Mapped[int]
    refill_per_minute: Mapped[float] = mapped_column(Double())
    tokens: Mapped[float] = mapped_column(Double())
    updated_at: Mapped[datetime]
    blocked_until: Mapped[datetime | None]
    requests_total: Mapped[int] = mapped_column(BigInteger())
    rejected_total: Mapped[int] = mapped_column(BigInteger())
    throttled_total: Mapped[int] = mapped_column(BigInteger())
    last_retry_after_seconds: Mapped[float | None] = mapped_column(Double())
    overridden_by: Mapped[str | None]
    overridden_at: Mapped[datetime | None]


class ConnectorHealth(Base):
    __tablename__ = "connector_health"

    tenant_id: Mapped[UUID] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(primary_key=True)
    window_started_at: Mapped[datetime]
    window_requests: Mapped[int]
    window_errors: Mapped[int]
    consecutive_failures: Mapped[int]
    last_success_at: Mapped[datetime | None]
    last_failure_at: Mapped[datetime | None]
    last_error_class: Mapped[str | None]
    last_error_code: Mapped[str | None]
    last_operation: Mapped[str | None]
    credential_version: Mapped[int | None]
    credential_expires_at: Mapped[datetime | None]
    token_expires_at: Mapped[datetime | None]
    rotation_pending: Mapped[bool]
    last_webhook_received_at: Mapped[datetime | None]
    last_webhook_lag_seconds: Mapped[float | None] = mapped_column(Double())
    updated_at: Mapped[datetime]


class ConnectorWebhookDelivery(Base):
    __tablename__ = "connector_webhook_deliveries"

    tenant_id: Mapped[UUID] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(primary_key=True)
    delivery_id: Mapped[str] = mapped_column(primary_key=True)
    provider_event_id: Mapped[str | None]
    signed_at: Mapped[datetime | None]
    received_at: Mapped[datetime]
    body_sha256: Mapped[str]
    credential_version: Mapped[int | None]


class ConnectorReconciliationRun(Base):
    __tablename__ = "connector_reconciliation_runs"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    tenant_id: Mapped[UUID]
    provider: Mapped[str]
    subject: Mapped[str]
    window_start: Mapped[datetime]
    window_end: Mapped[datetime]
    status: Mapped[str]
    pages: Mapped[int]
    provider_count: Mapped[int]
    local_count: Mapped[int]
    missing_locally: Mapped[int]
    missing_at_provider: Mapped[int]
    changed: Mapped[int]
    error_class: Mapped[str | None]
    error_code: Mapped[str | None]
    correlation_id: Mapped[UUID]
    started_at: Mapped[datetime]
    ended_at: Mapped[datetime | None]


class ConnectorDiscrepancy(Base):
    __tablename__ = "connector_discrepancies"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    tenant_id: Mapped[UUID]
    provider: Mapped[str]
    subject: Mapped[str]
    kind: Mapped[str]
    subject_key: Mapped[str]
    source_profile_id: Mapped[str]
    provider_job_ref: Mapped[str | None]
    details: Mapped[dict[str, Any]]
    status: Mapped[str]
    occurrences: Mapped[int]
    first_run_id: Mapped[UUID]
    last_run_id: Mapped[UUID]
    first_seen_at: Mapped[datetime]
    last_seen_at: Mapped[datetime]
    resolved_by: Mapped[str | None]
    resolved_at: Mapped[datetime | None]
    resolution_note: Mapped[str | None]


class ConnectorJobPost(Base):
    __tablename__ = "connector_job_posts"

    tenant_id: Mapped[UUID] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(primary_key=True)
    job_id: Mapped[UUID] = mapped_column(primary_key=True)
    external_id: Mapped[str]
    provider_job_ref: Mapped[str | None]
    state: Mapped[str]
    last_action: Mapped[str]
    provider_status: Mapped[str | None]
    content_sha256: Mapped[str | None]
    last_error_class: Mapped[str | None]
    last_error_code: Mapped[str | None]
    synced_at: Mapped[datetime | None]
    updated_at: Mapped[datetime]
