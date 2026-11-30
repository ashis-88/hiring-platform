"""Initial schema: tenancy, jobs, sourcing, candidates, applications, outbox and audit.

Revision ID: 0001_initial
Revises:
Create Date: 2025-08-30

Every tenant-owned table carries ``tenant_id`` and has row-level security enabled and forced, with
one policy comparing it to the transaction-local ``app.tenant_id`` setting. ``NULLIF`` matters:
once a session has set the variable, PostgreSQL reports it as an empty string rather than NULL
after the transaction ends, and ``''::uuid`` would raise instead of hiding rows.

The runtime connects as a login role that is a member of ``hiring_app``. That group role has no
``BYPASSRLS``, no privileges on ``api_keys`` and only SELECT/INSERT on ``audit_events``.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0001_initial"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "hiring_app"

TENANT_TABLES: tuple[str, ...] = (
    "source_providers",
    "job_openings",
    "job_skill_requirements",
    "job_slots",
    "job_provider_refs",
    "sourcing_queries",
    "sourcing_runs",
    "webhook_events",
    "raw_source_records",
    "candidates",
    "candidate_source_profiles",
    "candidate_contacts",
    "candidate_field_provenance",
    "candidate_duplicate_flags",
    "candidate_cvs",
    "applications",
    "outbox_commands",
    "dead_letters",
    "platform_flags",
    "audit_events",
)

# Tables the application may read and write freely (subject to RLS).
READ_WRITE_TABLES: tuple[str, ...] = tuple(t for t in TENANT_TABLES if t != "audit_events")

SCHEMA = r"""
CREATE TABLE tenants (
    id uuid PRIMARY KEY,
    name text NOT NULL CHECK (length(name) BETWEEN 1 AND 200),
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE api_keys (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    digest char(64) NOT NULL UNIQUE CHECK (digest ~ '^[a-f0-9]{64}$'),
    role text NOT NULL CHECK (role IN ('recruiter', 'operator', 'admin')),
    label text NOT NULL CHECK (length(label) BETWEEN 1 AND 200),
    created_at timestamptz NOT NULL DEFAULT now(),
    revoked_at timestamptz
);

CREATE TABLE source_providers (
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    provider text NOT NULL CHECK (provider IN ('naukri', 'linkedin')),
    enabled boolean NOT NULL DEFAULT true,
    disabled_reason text,
    disabled_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, provider),
    CHECK (enabled OR disabled_reason IS NOT NULL)
);

CREATE TABLE job_openings (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    status text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'open', 'closed')),
    title text NOT NULL CHECK (length(title) BETWEEN 1 AND 255),
    jd_full_text text NOT NULL CHECK (length(jd_full_text) <= 50000),
    role_title text NOT NULL CHECK (length(role_title) BETWEEN 1 AND 255),
    company_name text NOT NULL CHECK (length(company_name) BETWEEN 1 AND 255),
    company_location text NOT NULL CHECK (length(company_location) BETWEEN 1 AND 255),
    seniority text CHECK (seniority IS NULL OR length(seniority) BETWEEN 1 AND 255),
    forwarding_mode text NOT NULL DEFAULT 'manual_approval'
        CHECK (forwarding_mode IN ('manual_approval', 'auto')),
    daily_forward_cap integer CHECK (daily_forward_cap IS NULL OR daily_forward_cap > 0),
    allow_profile_snapshot_cv boolean NOT NULL DEFAULT false,
    match_min_years numeric(4, 2) CHECK (match_min_years IS NULL OR match_min_years >= 0),
    match_max_years numeric(4, 2) CHECK (match_max_years IS NULL OR match_max_years >= 0),
    match_locations text[] NOT NULL DEFAULT '{}',
    match_min_required_skills integer NOT NULL DEFAULT 0 CHECK (match_min_required_skills >= 0),
    version integer NOT NULL DEFAULT 1 CHECK (version >= 1),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    opened_at timestamptz,
    closed_at timestamptz,
    CHECK (match_min_years IS NULL OR match_max_years IS NULL
        OR match_min_years <= match_max_years),
    UNIQUE (tenant_id, id)
);

CREATE TABLE job_skill_requirements (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL,
    job_id uuid NOT NULL,
    requirement_id text NOT NULL CHECK (requirement_id ~ '^[a-z0-9][a-z0-9_.-]{0,63}$'),
    kind text NOT NULL CHECK (kind IN ('required', 'preferred')),
    name text NOT NULL CHECK (length(name) BETWEEN 1 AND 255),
    minimum_years integer CHECK (minimum_years IS NULL OR minimum_years BETWEEN 0 AND 70),
    FOREIGN KEY (tenant_id, job_id) REFERENCES job_openings(tenant_id, id) ON DELETE CASCADE,
    UNIQUE (job_id, requirement_id)
);

CREATE TABLE job_slots (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL,
    job_id uuid NOT NULL,
    local_start text NOT NULL CHECK (length(local_start) BETWEEN 10 AND 32),
    timezone_name text NOT NULL CHECK (length(timezone_name) BETWEEN 1 AND 64),
    duration_minutes integer NOT NULL CHECK (duration_minutes BETWEEN 1 AND 1440),
    starts_at_utc timestamptz NOT NULL,
    FOREIGN KEY (tenant_id, job_id) REFERENCES job_openings(tenant_id, id) ON DELETE CASCADE,
    UNIQUE (job_id, starts_at_utc, duration_minutes)
);

CREATE TABLE job_provider_refs (
    tenant_id uuid NOT NULL,
    job_id uuid NOT NULL,
    provider text NOT NULL CHECK (provider IN ('naukri', 'linkedin')),
    external_job_ref text NOT NULL CHECK (length(external_job_ref) BETWEEN 1 AND 255),
    FOREIGN KEY (tenant_id, job_id) REFERENCES job_openings(tenant_id, id) ON DELETE CASCADE,
    PRIMARY KEY (tenant_id, provider, external_job_ref)
);

CREATE TABLE sourcing_queries (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL,
    job_id uuid NOT NULL,
    provider text NOT NULL CHECK (provider IN ('naukri', 'linkedin')),
    keywords text[] NOT NULL DEFAULT '{}',
    locations text[] NOT NULL DEFAULT '{}',
    min_years numeric(4, 2) CHECK (min_years IS NULL OR min_years >= 0),
    max_years numeric(4, 2) CHECK (max_years IS NULL OR max_years >= 0),
    result_cap integer NOT NULL CHECK (result_cap BETWEEN 1 AND 10000),
    interval_minutes integer NOT NULL CHECK (interval_minutes BETWEEN 5 AND 10080),
    enabled boolean NOT NULL DEFAULT true,
    next_run_at timestamptz NOT NULL DEFAULT now(),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (tenant_id, job_id) REFERENCES job_openings(tenant_id, id) ON DELETE CASCADE,
    CHECK (min_years IS NULL OR max_years IS NULL OR min_years <= max_years),
    UNIQUE (tenant_id, id)
);

CREATE TABLE sourcing_runs (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL,
    query_id uuid NOT NULL,
    trigger text NOT NULL CHECK (trigger IN ('scheduled', 'manual')),
    status text NOT NULL DEFAULT 'running'
        CHECK (status IN ('running', 'completed', 'failed', 'provider_auth_failed')),
    cursor text,
    pages integer NOT NULL DEFAULT 0 CHECK (pages >= 0),
    received integer NOT NULL DEFAULT 0 CHECK (received >= 0),
    quarantined integer NOT NULL DEFAULT 0 CHECK (quarantined >= 0),
    error_code text,
    started_at timestamptz NOT NULL DEFAULT now(),
    ended_at timestamptz,
    FOREIGN KEY (tenant_id, query_id) REFERENCES sourcing_queries(tenant_id, id),
    CHECK ((status = 'running') = (ended_at IS NULL)),
    UNIQUE (tenant_id, id)
);
CREATE UNIQUE INDEX uq_sourcing_runs_one_running ON sourcing_runs (query_id)
    WHERE status = 'running';

CREATE TABLE webhook_events (
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    provider text NOT NULL CHECK (provider IN ('naukri', 'linkedin')),
    provider_event_id text NOT NULL CHECK (length(provider_event_id) BETWEEN 1 AND 255),
    profile_count integer NOT NULL CHECK (profile_count >= 0),
    received_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, provider, provider_event_id)
);

CREATE TABLE raw_source_records (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    provider text NOT NULL CHECK (provider IN ('naukri', 'linkedin')),
    received_via text NOT NULL CHECK (received_via IN ('push', 'pull')),
    provider_event_id text,
    source_profile_id text CHECK (source_profile_id IS NULL OR length(source_profile_id) <= 255),
    payload jsonb NOT NULL,
    payload_sha256 char(64) NOT NULL CHECK (payload_sha256 ~ '^[a-f0-9]{64}$'),
    sourcing_run_id uuid,
    job_id uuid,
    status text NOT NULL DEFAULT 'received'
        CHECK (status IN ('received', 'processed', 'quarantined')),
    quarantine_reason text,
    correlation_id uuid NOT NULL,
    received_at timestamptz NOT NULL DEFAULT now(),
    processed_at timestamptz,
    FOREIGN KEY (tenant_id, sourcing_run_id) REFERENCES sourcing_runs(tenant_id, id),
    FOREIGN KEY (tenant_id, job_id) REFERENCES job_openings(tenant_id, id),
    FOREIGN KEY (tenant_id, provider, provider_event_id)
        REFERENCES webhook_events(tenant_id, provider, provider_event_id),
    CHECK ((received_via = 'push') = (provider_event_id IS NOT NULL)),
    CHECK ((received_via = 'pull') = (sourcing_run_id IS NOT NULL)),
    CHECK ((status = 'quarantined') = (quarantine_reason IS NOT NULL)),
    UNIQUE (tenant_id, id)
);
CREATE INDEX ix_raw_source_records_status ON raw_source_records (tenant_id, status, received_at);

CREATE TABLE candidates (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    full_name text NOT NULL CHECK (length(full_name) BETWEEN 1 AND 255),
    location text CHECK (location IS NULL OR length(location) BETWEEN 1 AND 255),
    preferred_locations text[] NOT NULL DEFAULT '{}',
    total_experience_years numeric(4, 2)
        CHECK (total_experience_years IS NULL OR total_experience_years BETWEEN 0 AND 70),
    current_title text,
    current_employer text,
    notice_period_days integer CHECK (notice_period_days IS NULL OR notice_period_days >= 0),
    skills text[] NOT NULL DEFAULT '{}',
    education jsonb NOT NULL DEFAULT '[]',
    expected_compensation jsonb,
    version integer NOT NULL DEFAULT 1 CHECK (version >= 1),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, id)
);

CREATE TABLE candidate_source_profiles (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL,
    candidate_id uuid NOT NULL,
    provider text NOT NULL CHECK (provider IN ('naukri', 'linkedin')),
    source_profile_id text NOT NULL CHECK (length(source_profile_id) BETWEEN 1 AND 255),
    profile_url text,
    last_modified timestamptz,
    last_raw_record_id uuid,
    FOREIGN KEY (tenant_id, candidate_id) REFERENCES candidates(tenant_id, id),
    FOREIGN KEY (tenant_id, last_raw_record_id) REFERENCES raw_source_records(tenant_id, id),
    UNIQUE (tenant_id, provider, source_profile_id),
    UNIQUE (tenant_id, id)
);

CREATE TABLE candidate_contacts (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL,
    candidate_id uuid NOT NULL,
    kind text NOT NULL CHECK (kind IN ('email', 'phone')),
    value_normalized text NOT NULL CHECK (length(value_normalized) BETWEEN 3 AND 320),
    source_profile_id uuid,
    FOREIGN KEY (tenant_id, candidate_id) REFERENCES candidates(tenant_id, id),
    FOREIGN KEY (tenant_id, source_profile_id) REFERENCES candidate_source_profiles(tenant_id, id),
    UNIQUE (tenant_id, kind, value_normalized)
);

CREATE TABLE candidate_field_provenance (
    tenant_id uuid NOT NULL,
    candidate_id uuid NOT NULL,
    field text NOT NULL,
    source_profile_id uuid NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (tenant_id, candidate_id) REFERENCES candidates(tenant_id, id),
    FOREIGN KEY (tenant_id, source_profile_id) REFERENCES candidate_source_profiles(tenant_id, id),
    PRIMARY KEY (tenant_id, candidate_id, field)
);

CREATE TABLE candidate_duplicate_flags (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL,
    candidate_a uuid NOT NULL,
    candidate_b uuid NOT NULL,
    reason text NOT NULL,
    details jsonb NOT NULL DEFAULT '{}',
    status text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'merged', 'distinct')),
    resolved_by text,
    resolved_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (tenant_id, candidate_a) REFERENCES candidates(tenant_id, id),
    FOREIGN KEY (tenant_id, candidate_b) REFERENCES candidates(tenant_id, id),
    CHECK (candidate_a <> candidate_b),
    CHECK ((status = 'open') = (resolved_at IS NULL))
);

CREATE TABLE candidate_cvs (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL,
    candidate_id uuid NOT NULL,
    provider text NOT NULL CHECK (provider IN ('naukri', 'linkedin')),
    provider_resume_id text,
    object_key text,
    filename text NOT NULL CHECK (length(filename) BETWEEN 1 AND 255),
    media_type text CHECK (media_type IS NULL OR media_type IN (
        'application/pdf',
        'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
        'text/plain')),
    size_bytes bigint CHECK (size_bytes IS NULL OR size_bytes >= 0),
    sha256 char(64) CHECK (sha256 IS NULL OR sha256 ~ '^[a-f0-9]{64}$'),
    status text NOT NULL CHECK (status IN ('accepted', 'rejected')),
    rejection_reason text,
    is_current boolean NOT NULL DEFAULT false,
    fetched_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (tenant_id, candidate_id) REFERENCES candidates(tenant_id, id),
    CHECK ((status = 'rejected') = (rejection_reason IS NOT NULL)),
    CHECK (status = 'rejected' OR (object_key IS NOT NULL AND media_type IS NOT NULL
        AND size_bytes IS NOT NULL AND sha256 IS NOT NULL)),
    CHECK (NOT is_current OR status = 'accepted')
);
CREATE UNIQUE INDEX uq_candidate_cvs_current ON candidate_cvs (candidate_id) WHERE is_current;

CREATE TABLE applications (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL,
    job_id uuid NOT NULL,
    candidate_id uuid NOT NULL,
    status text NOT NULL CHECK (status IN ('excluded', 'incomplete', 'ready', 'approved',
        'forwarding', 'forwarded', 'forward_rejected', 'forward_failed')),
    match_result jsonb,
    match_override jsonb,
    missing_items text[] NOT NULL DEFAULT '{}',
    forward_version integer NOT NULL DEFAULT 1 CHECK (forward_version >= 1),
    approved_by text,
    approved_at timestamptz,
    outreach_record_id uuid UNIQUE,
    outreach_intake_id uuid,
    last_forward_error jsonb,
    forwarded_at timestamptz,
    correlation_id uuid NOT NULL,
    version integer NOT NULL DEFAULT 1 CHECK (version >= 1),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (tenant_id, job_id) REFERENCES job_openings(tenant_id, id),
    FOREIGN KEY (tenant_id, candidate_id) REFERENCES candidates(tenant_id, id),
    UNIQUE (tenant_id, job_id, candidate_id),
    CHECK ((status = 'forwarded') = (outreach_record_id IS NOT NULL))
);
CREATE INDEX ix_applications_job_status ON applications (tenant_id, job_id, status);

CREATE TABLE outbox_commands (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    command_type text NOT NULL CHECK (command_type IN ('process_raw_record', 'fetch_cv',
        'forward_application', 'notify_operator')),
    payload jsonb NOT NULL,
    idempotency_key text NOT NULL CHECK (length(idempotency_key) BETWEEN 1 AND 255),
    status text NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'leased', 'completed', 'dead_lettered')),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    lease_owner text,
    lease_token uuid,
    lease_expires_at timestamptz,
    last_error text,
    correlation_id uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz,
    UNIQUE (tenant_id, idempotency_key),
    UNIQUE (tenant_id, id),
    CHECK ((status = 'leased') = (lease_token IS NOT NULL AND lease_expires_at IS NOT NULL))
);
CREATE INDEX ix_outbox_due ON outbox_commands (next_attempt_at)
    WHERE status IN ('pending', 'leased');

CREATE TABLE dead_letters (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL,
    command_id uuid NOT NULL,
    command_type text NOT NULL,
    reason text NOT NULL,
    payload jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (tenant_id, command_id) REFERENCES outbox_commands(tenant_id, id),
    UNIQUE (command_id)
);

CREATE TABLE platform_flags (
    tenant_id uuid PRIMARY KEY REFERENCES tenants(id),
    forwarding_paused boolean NOT NULL DEFAULT false,
    paused_reason text,
    paused_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK (forwarding_paused = (paused_reason IS NOT NULL))
);

CREATE TABLE audit_events (
    id uuid PRIMARY KEY,
    sequence_number bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    actor text NOT NULL CHECK (length(actor) BETWEEN 1 AND 255),
    action text NOT NULL CHECK (action ~ '^[a-z][a-z0-9_.]{0,127}$'),
    subject_type text NOT NULL CHECK (subject_type ~ '^[a-z][a-z0-9_]{0,63}$'),
    subject_id text NOT NULL CHECK (length(subject_id) BETWEEN 1 AND 255),
    outcome text NOT NULL CHECK (outcome IN ('succeeded', 'rejected', 'failed')),
    details jsonb NOT NULL DEFAULT '{}',
    correlation_id uuid NOT NULL,
    occurred_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX ix_audit_events_subject
    ON audit_events (tenant_id, subject_type, subject_id, sequence_number);

CREATE FUNCTION reject_audit_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'audit_events is append-only' USING ERRCODE = 'restrict_violation';
END;
$$;

CREATE TRIGGER audit_events_append_only
    BEFORE UPDATE OR DELETE ON audit_events
    FOR EACH ROW EXECUTE FUNCTION reject_audit_mutation();

CREATE TRIGGER audit_events_no_truncate
    BEFORE TRUNCATE ON audit_events
    FOR EACH STATEMENT EXECUTE FUNCTION reject_audit_mutation();

-- Resolves an API key before the tenant is known. Runs as the function owner (the migrator), so
-- the application role needs no privileges on api_keys. search_path is pinned so a caller cannot
-- shadow the table.
CREATE FUNCTION authenticate_api_key(p_digest text)
RETURNS TABLE (key_id uuid, tenant_id uuid, role text, digest text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public AS $$
    SELECT k.id, k.tenant_id, k.role, k.digest::text
    FROM public.api_keys AS k
    WHERE k.digest = p_digest AND k.revoked_at IS NULL
$$;
"""


def upgrade() -> None:
    op.execute(
        f"""
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{APP_ROLE}') THEN
                CREATE ROLE {APP_ROLE} NOLOGIN NOBYPASSRLS;
            END IF;
        END
        $$;
        """
    )
    op.execute(SCHEMA)

    for table in TENANT_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation ON {table} "
            "USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid) "
            "WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid)"
        )

    op.execute(f"GRANT USAGE ON SCHEMA public TO {APP_ROLE}")
    op.execute(f"GRANT SELECT ON tenants TO {APP_ROLE}")
    op.execute(f"GRANT SELECT ON alembic_version TO {APP_ROLE}")
    for table in READ_WRITE_TABLES:
        op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO {APP_ROLE}")
    op.execute(f"GRANT SELECT, INSERT ON audit_events TO {APP_ROLE}")
    op.execute("REVOKE ALL ON FUNCTION authenticate_api_key(text) FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION authenticate_api_key(text) TO {APP_ROLE}")


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS authenticate_api_key(text)")
    for table in reversed(
        (
            "tenants",
            "api_keys",
            *TENANT_TABLES,
        )
    ):
        op.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
    op.execute("DROP FUNCTION IF EXISTS reject_audit_mutation()")
