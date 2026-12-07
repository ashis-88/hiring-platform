"""Data protection and governance: tenant keys, encrypted columns, retention, legal holds, subjects.

Revision ID: 0005_data_protection
Revises: 0004_provider_connectors
Create Date: 2026-12-06

V2 task 12 (P5-REQ-007, P5-REQ-019 criterion 3, P5-REQ-073; ARCH-INV-09). See
``docs/data-protection.md``.

- ``tenant_data_keys`` holds each tenant's data key and blind-index key, wrapped by a
  key-encrypting key that never enters the database. One active version per tenant (partial unique
  index); retired versions still decrypt. The application role cannot DELETE a key: losing one
  makes every value sealed under it unreadable.
- Ciphertext columns are added next to the plaintext ones on ``candidate_contacts``,
  ``raw_source_records`` and ``interviews``, and the plaintext columns become nullable. CVs and
  stored Outreach requests are objects; ``candidate_cvs.key_version`` says whether a CV object is
  sealed and ``applications.request_objects_key_version`` whether the backfill has sealed an
  application's stored requests. **No plaintext is encrypted here**: this migration cannot reach
  the key-encrypting key.
  The worker's ``data_protection_backfill`` job (or ``hiring-platform-data-protection backfill``)
  encrypts existing rows and objects and clears the plaintext; readers accept both forms until it
  finishes. CHECK constraints keep each value in exactly one form.
- Contacts are matched by ``value_blind_index`` (HMAC-SHA256 under the tenant's index key) with a
  partial unique index that takes over from the plaintext ``UNIQUE (tenant_id, kind,
  value_normalized)``. Both stay until the plaintext is gone, so the two forms cannot hold the same
  value twice while the backfill runs.
- The e-mail and phone copies inside ``candidate_source_profiles.normalized`` are removed here:
  they duplicate ``candidate_contacts`` (which keeps them, now encrypted) and nothing reads them.
  The raw partner payload still holds the original. This step is not reversed by the downgrade.
- ``retention_profiles`` (global, read-only to the application) seeds the defaults for the data
  classes held here, with the same codes as AI HRMS ``platform.retention_profile`` (migration
  0082). ``tenant_retention_policies`` holds each tenant's own period, with a reason.
- ``legal_holds`` suspends retention and erasure for one candidate (and its merge lineage) or the
  whole tenant. A hold is released by a person with a reason and never expires on its own.
- ``data_subject_links`` links a candidate to the AI HRMS data principal it belongs to, so
  platform privacy requests (export, erasure) find every record held here.
- Purge markers (``*_purged_at``) record that retention or erasure removed a value: the row stays
  for referential integrity and audit, the value does not.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0005_data_protection"
down_revision: str | None = "0004_provider_connectors"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "hiring_app"
TENANT_POLICY = (
    "USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid) "
    "WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid)"
)
NEW_TENANT_TABLES: tuple[str, ...] = (
    "tenant_data_keys",
    "tenant_retention_policies",
    "legal_holds",
    "data_subject_links",
)

SCHEMA = r"""
CREATE TABLE tenant_data_keys (
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    key_version integer NOT NULL CHECK (key_version >= 1),
    wrapped_data_key bytea NOT NULL CHECK (octet_length(wrapped_data_key) BETWEEN 32 AND 4096),
    wrapped_index_key bytea NOT NULL CHECK (octet_length(wrapped_index_key) BETWEEN 32 AND 4096),
    wrapper text NOT NULL CHECK (length(wrapper) BETWEEN 1 AND 64),
    created_at timestamptz NOT NULL DEFAULT now(),
    retired_at timestamptz,
    PRIMARY KEY (tenant_id, key_version)
);
CREATE UNIQUE INDEX uq_tenant_data_keys_active ON tenant_data_keys (tenant_id)
    WHERE retired_at IS NULL;

-- ----------------------------------------------------------------- encrypted columns

ALTER TABLE candidate_contacts
    ALTER COLUMN value_normalized DROP NOT NULL,
    ADD COLUMN value_ciphertext bytea,
    ADD COLUMN value_blind_index bytea CHECK (value_blind_index IS NULL
        OR octet_length(value_blind_index) = 32),
    ADD COLUMN value_masked text CHECK (value_masked IS NULL
        OR length(value_masked) BETWEEN 4 AND 16),
    ADD COLUMN value_key_version integer
        CHECK (value_key_version IS NULL OR value_key_version >= 1),
    -- Exactly one form of the value.
    ADD CONSTRAINT candidate_contacts_one_form
        CHECK ((value_normalized IS NULL) <> (value_ciphertext IS NULL)),
    ADD CONSTRAINT candidate_contacts_protected_complete
        CHECK ((value_ciphertext IS NULL) = (value_blind_index IS NULL)
            AND (value_ciphertext IS NULL) = (value_masked IS NULL)
            AND (value_ciphertext IS NULL) = (value_key_version IS NULL));
CREATE UNIQUE INDEX uq_candidate_contacts_blind_index
    ON candidate_contacts (tenant_id, kind, value_blind_index)
    WHERE value_blind_index IS NOT NULL;
CREATE INDEX ix_candidate_contacts_candidate ON candidate_contacts (tenant_id, candidate_id);

ALTER TABLE raw_source_records
    ALTER COLUMN payload DROP NOT NULL,
    ADD COLUMN payload_ciphertext bytea,
    ADD COLUMN payload_key_version integer
        CHECK (payload_key_version IS NULL OR payload_key_version >= 1),
    ADD COLUMN payload_purged_at timestamptz,
    ADD CONSTRAINT raw_source_records_payload_form CHECK (
        CASE WHEN payload_purged_at IS NULL
            THEN num_nonnulls(payload, payload_ciphertext) = 1
            ELSE num_nonnulls(payload, payload_ciphertext) = 0 END),
    ADD CONSTRAINT raw_source_records_payload_version
        CHECK ((payload_ciphertext IS NULL) = (payload_key_version IS NULL));
CREATE INDEX ix_raw_source_records_retention ON raw_source_records (tenant_id, received_at)
    WHERE payload_purged_at IS NULL;

-- 0003 requires "completed iff report IS NOT NULL"; the report may now be sealed or purged.
-- That constraint was unnamed, so it is found by its definition.
DO $$
DECLARE
    found_name text;
BEGIN
    FOR found_name IN
        SELECT conname FROM pg_constraint
         WHERE conrelid = 'interviews'::regclass AND contype = 'c'
           AND position('report IS NOT NULL' IN pg_get_constraintdef(oid)) > 0
    LOOP
        EXECUTE 'ALTER TABLE interviews DROP CONSTRAINT ' || quote_ident(found_name);
    END LOOP;
END
$$;

ALTER TABLE interviews
    ALTER COLUMN handoff DROP NOT NULL,
    ADD COLUMN handoff_ciphertext bytea,
    ADD COLUMN handoff_key_version integer
        CHECK (handoff_key_version IS NULL OR handoff_key_version >= 1),
    ADD COLUMN handoff_purged_at timestamptz,
    ADD COLUMN report_ciphertext bytea,
    ADD COLUMN report_key_version integer
        CHECK (report_key_version IS NULL OR report_key_version >= 1),
    ADD COLUMN report_purged_at timestamptz,
    ADD CONSTRAINT interviews_handoff_form CHECK (
        CASE WHEN handoff_purged_at IS NULL
            THEN num_nonnulls(handoff, handoff_ciphertext) = 1
            ELSE num_nonnulls(handoff, handoff_ciphertext) = 0 END),
    ADD CONSTRAINT interviews_handoff_version
        CHECK ((handoff_ciphertext IS NULL) = (handoff_key_version IS NULL)),
    ADD CONSTRAINT interviews_report_form CHECK (
        num_nonnulls(report, report_ciphertext) <= 1
        AND (report_purged_at IS NULL OR num_nonnulls(report, report_ciphertext) = 0)),
    ADD CONSTRAINT interviews_report_version
        CHECK ((report_ciphertext IS NULL) = (report_key_version IS NULL)),
    ADD CONSTRAINT interviews_completed_has_report CHECK ((state = 'completed')
        = (num_nonnulls(report, report_ciphertext, report_purged_at) > 0));

-- Stored Outreach requests are objects named by (application, forward version); this records the
-- key version the backfill last sealed them under (NULL: not checked since 0005).
ALTER TABLE applications
    ADD COLUMN request_objects_key_version integer
        CHECK (request_objects_key_version IS NULL OR request_objects_key_version >= 1);

ALTER TABLE candidate_cvs
    ADD COLUMN key_version integer CHECK (key_version IS NULL OR key_version >= 1),
    ADD COLUMN purged_at timestamptz,
    ADD CONSTRAINT candidate_cvs_purged_not_current CHECK (purged_at IS NULL OR NOT is_current);

-- Contact copies inside the normalized partner profile: candidate_contacts holds them.
UPDATE candidate_source_profiles
   SET normalized = normalized - 'emails' - 'phones'
 WHERE normalized ? 'emails' OR normalized ? 'phones';

-- ----------------------------------------------------------------- retention

CREATE TABLE retention_profiles (
    code text PRIMARY KEY CHECK (code ~ '^[a-z][a-z0-9_]{2,62}$'),
    data_class text NOT NULL,
    trigger_event text NOT NULL
        CHECK (trigger_event IN ('record_created', 'application_closed', 'interview_completed')),
    default_days integer NOT NULL CHECK (default_days BETWEEN 1 AND 36500),
    expiry_action text NOT NULL CHECK (expiry_action IN ('delete', 'anonymize')),
    on_erasure text NOT NULL CHECK (on_erasure IN ('delete', 'anonymize')),
    legal_reference text NOT NULL CHECK (btrim(legal_reference) <> ''),
    approval_status text NOT NULL DEFAULT 'default_pending_approval'
        CHECK (approval_status IN ('default_pending_approval', 'approved')),
    stores text[] NOT NULL
);
COMMENT ON TABLE retention_profiles IS
    'V2 task 12. Retention defaults for the data classes held by hiring-platform. Codes and '
    'periods follow AI HRMS platform.retention_profile (0082); every period is a default pending '
    'privacy/legal approval until approval_status says otherwise.';

INSERT INTO retention_profiles
    (code, data_class, trigger_event, default_days, expiry_action, on_erasure, legal_reference,
     stores) VALUES
    ('sourcing_raw_record', 'Sourcing raw record', 'record_created', 90, 'delete', 'delete',
     'DPDP Act 2023 s.8(7); job board licence terms; product default',
     ARRAY['raw_source_records.payload']),
    ('candidate_contact', 'Contact details (e-mail, phone)', 'application_closed', 365, 'delete',
     'delete', 'DPDP Act 2023 s.8(7); product default',
     ARRAY['candidate_contacts', 'objects:outreach-requests']),
    ('candidate_cv', 'CV file', 'application_closed', 180, 'delete', 'delete',
     'DPDP Act 2023 s.8(7); matches Candidate Engagement cv_retention_days default 180',
     ARRAY['candidate_cvs', 'objects:cv']),
    ('interview_transcript', 'Interview transcript and report', 'interview_completed', 180,
     'delete', 'delete', 'DPDP Act 2023 s.8(7); product default',
     ARRAY['interviews.report']),
    ('interview_schedule', 'Interview slot, calendar event, meeting link (handoff)',
     'interview_completed', 365, 'delete', 'delete', 'DPDP Act 2023 s.8(7); product default',
     ARRAY['interviews.handoff']);

CREATE TABLE tenant_retention_policies (
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    profile_code text NOT NULL REFERENCES retention_profiles(code),
    retention_days integer NOT NULL CHECK (retention_days BETWEEN 1 AND 36500),
    reason text NOT NULL CHECK (length(btrim(reason)) BETWEEN 1 AND 1000),
    set_by text NOT NULL CHECK (length(set_by) BETWEEN 1 AND 255),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, profile_code)
);

-- ----------------------------------------------------------------- legal holds

CREATE TABLE legal_holds (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    scope text NOT NULL CHECK (scope IN ('candidate', 'tenant')),
    candidate_id uuid,
    reference text NOT NULL CHECK (reference ~ '^[A-Za-z0-9][A-Za-z0-9._:/|-]{0,199}$'),
    reason text NOT NULL CHECK (length(btrim(reason)) BETWEEN 1 AND 1000),
    placed_by text NOT NULL CHECK (length(placed_by) BETWEEN 1 AND 255),
    placed_at timestamptz NOT NULL DEFAULT now(),
    released_by text,
    released_at timestamptz,
    release_reason text CHECK (release_reason IS NULL
        OR length(btrim(release_reason)) BETWEEN 1 AND 1000),
    FOREIGN KEY (tenant_id, candidate_id) REFERENCES candidates(tenant_id, id),
    CHECK ((scope = 'candidate') = (candidate_id IS NOT NULL)),
    CHECK ((released_at IS NULL) = (released_by IS NULL)),
    CHECK ((released_at IS NULL) = (release_reason IS NULL))
);
-- One open hold per matter and target; a second matter may hold the same target.
CREATE UNIQUE INDEX uq_legal_holds_open ON legal_holds
    (tenant_id, scope, COALESCE(candidate_id, '00000000-0000-0000-0000-000000000000'::uuid),
     reference)
    WHERE released_at IS NULL;
CREATE INDEX ix_legal_holds_open ON legal_holds (tenant_id) WHERE released_at IS NULL;

-- ----------------------------------------------------------------- data subjects

CREATE TABLE data_subject_links (
    tenant_id uuid NOT NULL,
    candidate_id uuid NOT NULL,
    principal_id uuid NOT NULL,
    linked_by text NOT NULL CHECK (length(linked_by) BETWEEN 1 AND 255),
    linked_at timestamptz NOT NULL DEFAULT now(),
    erased_at timestamptz,
    PRIMARY KEY (tenant_id, candidate_id),
    FOREIGN KEY (tenant_id, candidate_id) REFERENCES candidates(tenant_id, id)
);
CREATE INDEX ix_data_subject_links_principal ON data_subject_links (tenant_id, principal_id);
"""


def upgrade() -> None:
    op.execute(SCHEMA)
    for table in NEW_TENANT_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"CREATE POLICY tenant_isolation ON {table} {TENANT_POLICY}")
    # Keys are added and retired, never deleted or rewritten by the application.
    op.execute(f"GRANT SELECT, INSERT ON tenant_data_keys TO {APP_ROLE}")
    op.execute(f"GRANT UPDATE (retired_at) ON tenant_data_keys TO {APP_ROLE}")
    # Retention defaults are changed by migration only.
    op.execute("ALTER TABLE retention_profiles ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE retention_profiles FORCE ROW LEVEL SECURITY")
    op.execute("CREATE POLICY read_all ON retention_profiles FOR SELECT USING (true)")
    op.execute(f"GRANT SELECT ON retention_profiles TO {APP_ROLE}")
    op.execute(f"GRANT SELECT, INSERT, UPDATE ON tenant_retention_policies TO {APP_ROLE}")
    # Holds are released, never deleted.
    op.execute(f"GRANT SELECT, INSERT, UPDATE ON legal_holds TO {APP_ROLE}")
    op.execute(f"GRANT SELECT, INSERT, UPDATE ON data_subject_links TO {APP_ROLE}")


def downgrade() -> None:
    """Refuses while any value exists only as ciphertext or was purged: dropping those columns
    would destroy data that has no plaintext copy. Decrypting back is not supported."""

    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM candidate_contacts WHERE value_normalized IS NULL)
               OR EXISTS (SELECT 1 FROM raw_source_records WHERE payload IS NULL)
               OR EXISTS (SELECT 1 FROM interviews
                          WHERE handoff IS NULL OR report_ciphertext IS NOT NULL
                             OR report_purged_at IS NOT NULL)
               OR EXISTS (SELECT 1 FROM candidate_cvs
                          WHERE key_version IS NOT NULL OR purged_at IS NOT NULL) THEN
                RAISE EXCEPTION 'encrypted or purged data exists; 0005_data_protection cannot be '
                                'downgraded without losing it';
            END IF;
        END
        $$;
        """
    )
    for table in ("data_subject_links", "legal_holds", "tenant_retention_policies"):
        op.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
    op.execute("DROP TABLE IF EXISTS retention_profiles CASCADE")
    op.execute(
        """
        ALTER TABLE applications DROP COLUMN IF EXISTS request_objects_key_version;
        ALTER TABLE candidate_cvs
            DROP CONSTRAINT IF EXISTS candidate_cvs_purged_not_current,
            DROP COLUMN IF EXISTS purged_at,
            DROP COLUMN IF EXISTS key_version;
        ALTER TABLE interviews
            DROP CONSTRAINT IF EXISTS interviews_completed_has_report,
            DROP CONSTRAINT IF EXISTS interviews_report_version,
            DROP CONSTRAINT IF EXISTS interviews_report_form,
            DROP CONSTRAINT IF EXISTS interviews_handoff_version,
            DROP CONSTRAINT IF EXISTS interviews_handoff_form,
            DROP COLUMN IF EXISTS report_purged_at,
            DROP COLUMN IF EXISTS report_key_version,
            DROP COLUMN IF EXISTS report_ciphertext,
            DROP COLUMN IF EXISTS handoff_purged_at,
            DROP COLUMN IF EXISTS handoff_key_version,
            DROP COLUMN IF EXISTS handoff_ciphertext,
            ALTER COLUMN handoff SET NOT NULL,
            ADD CHECK ((state = 'completed') = (report IS NOT NULL));
        DROP INDEX IF EXISTS ix_raw_source_records_retention;
        ALTER TABLE raw_source_records
            DROP CONSTRAINT IF EXISTS raw_source_records_payload_version,
            DROP CONSTRAINT IF EXISTS raw_source_records_payload_form,
            DROP COLUMN IF EXISTS payload_purged_at,
            DROP COLUMN IF EXISTS payload_key_version,
            DROP COLUMN IF EXISTS payload_ciphertext,
            ALTER COLUMN payload SET NOT NULL;
        DROP INDEX IF EXISTS ix_candidate_contacts_candidate;
        DROP INDEX IF EXISTS uq_candidate_contacts_blind_index;
        ALTER TABLE candidate_contacts
            DROP CONSTRAINT IF EXISTS candidate_contacts_protected_complete,
            DROP CONSTRAINT IF EXISTS candidate_contacts_one_form,
            DROP COLUMN IF EXISTS value_key_version,
            DROP COLUMN IF EXISTS value_masked,
            DROP COLUMN IF EXISTS value_blind_index,
            DROP COLUMN IF EXISTS value_ciphertext,
            ALTER COLUMN value_normalized SET NOT NULL;
        """
    )
    op.execute("DROP TABLE IF EXISTS tenant_data_keys CASCADE")
