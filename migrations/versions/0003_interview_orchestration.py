"""Interview orchestration: Outreach status events and the durable interview schedule.

Revision ID: 0003_interview_orchestration
Revises: 0002_ingestion
Create Date: 2025-09-15

- ``outreach_status_events`` stores every authenticated ``downstream-status-v1`` event once per
  ``(tenant_id, event_id)``; the receiver relies on that key for de-duplication.
- ``interviews`` is the durable schedule the worker polls. One row per confirmed slot of an
  outreach record; a partial unique index allows only one non-terminal row per outreach record,
  so a reschedule must supersede the previous row before the new one is active.
- The lease columns on ``interviews`` let one worker act on a row at a time; every settlement is
  fenced by ``lease_token``.
- ``interviews.superseded_by`` is checked at commit (deferred), because a reschedule marks the old
  row superseded before the replacing row exists: the partial unique index would refuse the new
  active row while the old one is still active.
- ``applications`` gains ``UNIQUE (tenant_id, id)``: 0001 did not declare it, and the composite
  tenant foreign keys from both new tables need it as their target.
- ``outbox_commands.command_type`` gains ``process_outreach_event``. The original check was declared
  inline in 0001, so PostgreSQL named it ``outbox_commands_command_type_check``.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0003_interview_orchestration"
down_revision: str | None = "0002_ingestion"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "hiring_app"
NEW_TABLES: tuple[str, ...] = ("outreach_status_events", "interviews")

PHASE_A_COMMANDS = "'process_raw_record', 'fetch_cv', 'forward_application', 'notify_operator'"

SCHEMA = r"""
ALTER TABLE applications
    ADD CONSTRAINT uq_applications_tenant_id UNIQUE (tenant_id, id);

CREATE TABLE outreach_status_events (
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    event_id uuid NOT NULL,
    schema_version text NOT NULL CHECK (length(schema_version) BETWEEN 1 AND 64),
    event_type text NOT NULL CHECK (event_type ~ '^[a-z][a-z0-9_.]{0,127}$'),
    outreach_record_id uuid NOT NULL,
    interview_status text NOT NULL CHECK (length(interview_status) BETWEEN 1 AND 64),
    occurred_at timestamptz NOT NULL,
    sender_correlation_id uuid NOT NULL,
    document jsonb NOT NULL,
    body_sha256 char(64) NOT NULL CHECK (body_sha256 ~ '^[a-f0-9]{64}$'),
    status text NOT NULL DEFAULT 'received'
        CHECK (status IN ('received', 'processed', 'ignored', 'unmatched')),
    application_id uuid,
    correlation_id uuid NOT NULL,
    received_at timestamptz NOT NULL DEFAULT now(),
    processed_at timestamptz,
    PRIMARY KEY (tenant_id, event_id),
    FOREIGN KEY (tenant_id, application_id) REFERENCES applications(tenant_id, id),
    CHECK ((status = 'received') = (processed_at IS NULL))
);
CREATE INDEX ix_outreach_status_events_record
    ON outreach_status_events (tenant_id, outreach_record_id, received_at);

CREATE TABLE interviews (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    application_id uuid NOT NULL,
    job_id uuid NOT NULL,
    candidate_id uuid NOT NULL,
    outreach_record_id uuid NOT NULL,
    confirmed_slot_id uuid NOT NULL,
    starts_at timestamptz NOT NULL,
    local_datetime text NOT NULL CHECK (length(local_datetime) BETWEEN 10 AND 64),
    timezone_name text NOT NULL CHECK (length(timezone_name) BETWEEN 1 AND 64),
    duration_minutes integer NOT NULL CHECK (duration_minutes BETWEEN 1 AND 1440),
    meet_url text NOT NULL CHECK (length(meet_url) BETWEEN 1 AND 2048),
    calendar_event_id text NOT NULL CHECK (length(calendar_event_id) BETWEEN 1 AND 1024),
    handoff jsonb NOT NULL,
    state text NOT NULL DEFAULT 'scheduled' CHECK (state IN ('scheduled', 'prepared',
        'starting', 'in_progress', 'awaiting_report', 'completed', 'failed', 'cancelled',
        'superseded')),
    next_action_at timestamptz,
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_error_code text,
    lease_owner text,
    lease_token uuid,
    lease_expires_at timestamptz,
    agent_session_id text CHECK (agent_session_id IS NULL
        OR length(agent_session_id) BETWEEN 1 AND 255),
    agent_bot_id text CHECK (agent_bot_id IS NULL OR length(agent_bot_id) BETWEEN 1 AND 255),
    agent_state text,
    failure_code text,
    failure_detail jsonb,
    report jsonb,
    prepared_at timestamptz,
    start_requested_at timestamptz,
    started_at timestamptz,
    agent_completed_at timestamptz,
    completed_at timestamptz,
    failed_at timestamptz,
    cancelled_at timestamptz,
    superseded_by uuid,
    source_event_id uuid,
    correlation_id uuid NOT NULL,
    version integer NOT NULL DEFAULT 1 CHECK (version >= 1),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (tenant_id, application_id) REFERENCES applications(tenant_id, id),
    FOREIGN KEY (tenant_id, job_id) REFERENCES job_openings(tenant_id, id),
    FOREIGN KEY (tenant_id, candidate_id) REFERENCES candidates(tenant_id, id),
    FOREIGN KEY (tenant_id, superseded_by) REFERENCES interviews(tenant_id, id)
        DEFERRABLE INITIALLY DEFERRED,
    UNIQUE (tenant_id, id),
    UNIQUE (tenant_id, outreach_record_id, confirmed_slot_id),
    CHECK ((lease_token IS NULL) = (lease_expires_at IS NULL)),
    CHECK ((state = 'completed') = (report IS NOT NULL)),
    CHECK ((state = 'failed') = (failure_code IS NOT NULL)),
    CHECK ((state = 'superseded') = (superseded_by IS NOT NULL)),
    CHECK (state IN ('completed', 'failed', 'cancelled', 'superseded')
        OR next_action_at IS NOT NULL),
    CHECK (state IN ('scheduled', 'cancelled', 'superseded', 'failed')
        OR agent_session_id IS NOT NULL),
    CHECK (superseded_by IS NULL OR superseded_by <> id)
);
CREATE UNIQUE INDEX uq_interviews_one_active_per_record
    ON interviews (tenant_id, outreach_record_id)
    WHERE state NOT IN ('completed', 'failed', 'cancelled', 'superseded');
CREATE INDEX ix_interviews_due ON interviews (tenant_id, next_action_at)
    WHERE state NOT IN ('completed', 'failed', 'cancelled', 'superseded');
CREATE INDEX ix_interviews_job ON interviews (tenant_id, job_id, starts_at);
CREATE INDEX ix_interviews_candidate ON interviews (tenant_id, candidate_id, starts_at);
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
        op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO {APP_ROLE}")
    op.execute(
        f"""
        ALTER TABLE outbox_commands DROP CONSTRAINT outbox_commands_command_type_check;
        ALTER TABLE outbox_commands ADD CONSTRAINT outbox_commands_command_type_check
            CHECK (command_type IN ({PHASE_A_COMMANDS}, 'process_outreach_event'));
        """
    )


def downgrade() -> None:
    op.execute(
        f"""
        DELETE FROM dead_letters WHERE command_type = 'process_outreach_event';
        DELETE FROM outbox_commands WHERE command_type = 'process_outreach_event';
        ALTER TABLE outbox_commands DROP CONSTRAINT outbox_commands_command_type_check;
        ALTER TABLE outbox_commands ADD CONSTRAINT outbox_commands_command_type_check
            CHECK (command_type IN ({PHASE_A_COMMANDS}));
        """
    )
    for table in reversed(NEW_TABLES):
        op.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
    op.execute("ALTER TABLE applications DROP CONSTRAINT IF EXISTS uq_applications_tenant_id")
