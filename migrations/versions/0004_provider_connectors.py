"""Provider connectors: webhook delivery ledger, quota budgets, health, reconciliation, job posts.

Revision ID: 0004_provider_connectors
Revises: 0003_interview_orchestration
Create Date: 2026-10-01

V2 task 13 (P5-REQ-009, P5-REQ-016, P5-REQ-078).

- ``connector_webhook_deliveries`` records every authenticated partner webhook delivery once per
  ``(tenant_id, provider, delivery_id)``. Together with the signed-timestamp window it is the
  replay protection: a delivery seen before is acknowledged as a duplicate and not stored again.
  ``webhook_events`` (0001) still de-duplicates at the event level.
- ``connector_quota_buckets`` holds the per-tenant, per-provider token bucket every process
  shares. ``blocked_until`` is set from a partner 429 ``Retry-After``.
- ``connector_health`` holds the rolling counters behind ``GET /v1/operator/connectors/health``.
- ``connector_reconciliation_runs`` and ``connector_discrepancies`` record each reconciliation
  window and what it found. The application role has no DELETE on either: discrepancies are
  resolved by an operator, never deleted (P5-REQ-016 criterion 2). A partial unique index keeps one
  unresolved row per discrepancy, so repeated runs count occurrences instead of adding rows.
- ``connector_job_posts`` records the state of each job posted to a board.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0004_provider_connectors"
down_revision: str | None = "0003_interview_orchestration"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "hiring_app"
PROVIDERS = "'naukri', 'linkedin'"

# Tables the application may also DELETE from (subject to RLS).
READ_WRITE_TABLES: tuple[str, ...] = (
    "connector_webhook_deliveries",
    "connector_quota_buckets",
    "connector_health",
    "connector_job_posts",
)
# Append-and-update only: the application role gets no DELETE.
NO_DELETE_TABLES: tuple[str, ...] = ("connector_reconciliation_runs", "connector_discrepancies")
NEW_TABLES: tuple[str, ...] = READ_WRITE_TABLES + NO_DELETE_TABLES

SCHEMA = rf"""
CREATE TABLE connector_webhook_deliveries (
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    provider text NOT NULL CHECK (provider IN ({PROVIDERS})),
    delivery_id text NOT NULL CHECK (length(delivery_id) BETWEEN 1 AND 255),
    provider_event_id text CHECK (provider_event_id IS NULL
        OR length(provider_event_id) BETWEEN 1 AND 255),
    signed_at timestamptz,
    received_at timestamptz NOT NULL DEFAULT now(),
    body_sha256 char(64) NOT NULL CHECK (body_sha256 ~ '^[a-f0-9]{{64}}$'),
    credential_version integer CHECK (credential_version IS NULL OR credential_version >= 1),
    PRIMARY KEY (tenant_id, provider, delivery_id)
);
CREATE INDEX ix_connector_webhook_deliveries_received
    ON connector_webhook_deliveries (tenant_id, provider, received_at);

CREATE TABLE connector_quota_buckets (
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    provider text NOT NULL CHECK (provider IN ({PROVIDERS})),
    capacity integer NOT NULL CHECK (capacity BETWEEN 1 AND 1000000),
    refill_per_minute double precision NOT NULL
        CHECK (refill_per_minute > 0 AND refill_per_minute <= 1000000),
    tokens double precision NOT NULL CHECK (tokens >= 0),
    updated_at timestamptz NOT NULL DEFAULT now(),
    blocked_until timestamptz,
    requests_total bigint NOT NULL DEFAULT 0 CHECK (requests_total >= 0),
    rejected_total bigint NOT NULL DEFAULT 0 CHECK (rejected_total >= 0),
    throttled_total bigint NOT NULL DEFAULT 0 CHECK (throttled_total >= 0),
    last_retry_after_seconds double precision CHECK (last_retry_after_seconds IS NULL
        OR last_retry_after_seconds >= 0),
    overridden_by text,
    overridden_at timestamptz,
    PRIMARY KEY (tenant_id, provider),
    CHECK ((overridden_by IS NULL) = (overridden_at IS NULL))
);

CREATE TABLE connector_health (
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    provider text NOT NULL CHECK (provider IN ({PROVIDERS})),
    window_started_at timestamptz NOT NULL,
    window_requests integer NOT NULL DEFAULT 0 CHECK (window_requests >= 0),
    window_errors integer NOT NULL DEFAULT 0
        CHECK (window_errors >= 0 AND window_errors <= window_requests),
    consecutive_failures integer NOT NULL DEFAULT 0 CHECK (consecutive_failures >= 0),
    last_success_at timestamptz,
    last_failure_at timestamptz,
    last_error_class text CHECK (last_error_class IS NULL
        OR last_error_class IN ('retryable', 'permanent', 'quota', 'auth')),
    last_error_code text CHECK (last_error_code IS NULL OR length(last_error_code) <= 64),
    last_operation text CHECK (last_operation IS NULL OR length(last_operation) <= 64),
    credential_version integer CHECK (credential_version IS NULL OR credential_version >= 1),
    credential_expires_at timestamptz,
    token_expires_at timestamptz,
    rotation_pending boolean NOT NULL DEFAULT false,
    last_webhook_received_at timestamptz,
    last_webhook_lag_seconds double precision CHECK (last_webhook_lag_seconds IS NULL
        OR last_webhook_lag_seconds >= 0),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, provider)
);

CREATE TABLE connector_reconciliation_runs (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    provider text NOT NULL CHECK (provider IN ({PROVIDERS})),
    subject text NOT NULL CHECK (subject IN ('applicant', 'profile')),
    window_start timestamptz NOT NULL,
    window_end timestamptz NOT NULL,
    status text NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'completed', 'failed')),
    pages integer NOT NULL DEFAULT 0 CHECK (pages >= 0),
    provider_count integer NOT NULL DEFAULT 0 CHECK (provider_count >= 0),
    local_count integer NOT NULL DEFAULT 0 CHECK (local_count >= 0),
    missing_locally integer NOT NULL DEFAULT 0 CHECK (missing_locally >= 0),
    missing_at_provider integer NOT NULL DEFAULT 0 CHECK (missing_at_provider >= 0),
    changed integer NOT NULL DEFAULT 0 CHECK (changed >= 0),
    error_class text CHECK (error_class IS NULL
        OR error_class IN ('retryable', 'permanent', 'quota', 'auth')),
    error_code text CHECK (error_code IS NULL OR length(error_code) <= 64),
    correlation_id uuid NOT NULL,
    started_at timestamptz NOT NULL DEFAULT now(),
    ended_at timestamptz,
    UNIQUE (tenant_id, id),
    CHECK (window_end > window_start),
    CHECK ((status = 'running') = (ended_at IS NULL)),
    CHECK ((status = 'failed') = (error_code IS NOT NULL))
);
CREATE INDEX ix_connector_reconciliation_runs_latest
    ON connector_reconciliation_runs (tenant_id, provider, subject, started_at DESC);

CREATE TABLE connector_discrepancies (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    provider text NOT NULL CHECK (provider IN ({PROVIDERS})),
    subject text NOT NULL CHECK (subject IN ('applicant', 'profile')),
    kind text NOT NULL CHECK (kind IN ('missing_locally', 'missing_at_provider', 'changed')),
    subject_key text NOT NULL CHECK (length(subject_key) BETWEEN 1 AND 600),
    source_profile_id text NOT NULL CHECK (length(source_profile_id) BETWEEN 1 AND 255),
    provider_job_ref text CHECK (provider_job_ref IS NULL
        OR length(provider_job_ref) BETWEEN 1 AND 255),
    details jsonb NOT NULL DEFAULT '{{}}'::jsonb,
    status text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'acknowledged', 'resolved')),
    occurrences integer NOT NULL DEFAULT 1 CHECK (occurrences >= 1),
    first_run_id uuid NOT NULL,
    last_run_id uuid NOT NULL,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    resolved_by text,
    resolved_at timestamptz,
    resolution_note text CHECK (resolution_note IS NULL OR length(resolution_note) <= 1000),
    FOREIGN KEY (tenant_id, first_run_id) REFERENCES connector_reconciliation_runs(tenant_id, id),
    FOREIGN KEY (tenant_id, last_run_id) REFERENCES connector_reconciliation_runs(tenant_id, id),
    CHECK ((status = 'resolved') = (resolved_at IS NOT NULL)),
    CHECK ((resolved_by IS NULL) = (resolved_at IS NULL))
);
CREATE UNIQUE INDEX uq_connector_discrepancies_unresolved
    ON connector_discrepancies (tenant_id, provider, subject, kind, subject_key)
    WHERE status <> 'resolved';
CREATE INDEX ix_connector_discrepancies_status
    ON connector_discrepancies (tenant_id, status, last_seen_at DESC);

CREATE TABLE connector_job_posts (
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    provider text NOT NULL CHECK (provider IN ({PROVIDERS})),
    job_id uuid NOT NULL,
    external_id text NOT NULL CHECK (length(external_id) BETWEEN 1 AND 255),
    provider_job_ref text CHECK (provider_job_ref IS NULL
        OR length(provider_job_ref) BETWEEN 1 AND 255),
    state text NOT NULL CHECK (state IN ('pending', 'published', 'closed', 'failed')),
    last_action text NOT NULL CHECK (last_action IN ('publish', 'update', 'close')),
    provider_status text CHECK (provider_status IS NULL OR length(provider_status) <= 64),
    content_sha256 char(64) CHECK (content_sha256 IS NULL OR content_sha256 ~ '^[a-f0-9]{{64}}$'),
    last_error_class text CHECK (last_error_class IS NULL
        OR last_error_class IN ('retryable', 'permanent', 'quota', 'auth')),
    last_error_code text CHECK (last_error_code IS NULL OR length(last_error_code) <= 64),
    synced_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, provider, job_id),
    FOREIGN KEY (tenant_id, job_id) REFERENCES job_openings(tenant_id, id),
    CHECK ((state = 'failed') = (last_error_code IS NOT NULL))
);
"""


def upgrade() -> None:
    op.execute(SCHEMA)
    for table in NEW_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation ON {table} "
            "USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid) "
            "WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid)"
        )
    for table in READ_WRITE_TABLES:
        op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO {APP_ROLE}")
    for table in NO_DELETE_TABLES:
        op.execute(f"GRANT SELECT, INSERT, UPDATE ON {table} TO {APP_ROLE}")


def downgrade() -> None:
    for table in reversed(NEW_TABLES):
        op.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
