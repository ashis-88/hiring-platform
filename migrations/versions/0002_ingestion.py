"""Ingestion support: per-profile normalized data, candidate merges, run heartbeats, manual runs.

Revision ID: 0002_ingestion
Revises: 0001_initial
Create Date: 2025-08-31

- ``candidate_source_profiles.normalized`` keeps the latest normalized ``sourced-candidate-v1`` per
  partner profile. Candidate fields are recomputed from these, which is what makes the merge
  result independent of ingestion order.
- ``candidates.merged_into`` marks a candidate absorbed by a duplicate resolution.
- ``sourcing_runs.updated_at`` is a heartbeat; a running run whose heartbeat is stale is resumed
  from its stored cursor.
- ``sourcing_queries.pending_trigger`` records a recruiter's manual run request.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0002_ingestion"
down_revision: str | None = "0001_initial"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE candidate_source_profiles
            ADD COLUMN normalized jsonb NOT NULL DEFAULT '{}';
        ALTER TABLE candidates
            ADD COLUMN merged_into uuid,
            ADD CONSTRAINT fk_candidates_merged_into
                FOREIGN KEY (tenant_id, merged_into) REFERENCES candidates(tenant_id, id),
            ADD CONSTRAINT ck_candidates_not_merged_into_self CHECK (merged_into <> id);
        ALTER TABLE sourcing_runs
            ADD COLUMN updated_at timestamptz NOT NULL DEFAULT now();
        ALTER TABLE sourcing_queries
            ADD COLUMN pending_trigger text CHECK (pending_trigger IN ('manual'));
        CREATE UNIQUE INDEX uq_duplicate_flags_open_pair
            ON candidate_duplicate_flags (tenant_id, LEAST(candidate_a, candidate_b),
                                          GREATEST(candidate_a, candidate_b))
            WHERE status = 'open';
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP INDEX IF EXISTS uq_duplicate_flags_open_pair;
        ALTER TABLE sourcing_queries DROP COLUMN IF EXISTS pending_trigger;
        ALTER TABLE sourcing_runs DROP COLUMN IF EXISTS updated_at;
        ALTER TABLE candidates DROP CONSTRAINT IF EXISTS ck_candidates_not_merged_into_self;
        ALTER TABLE candidates DROP CONSTRAINT IF EXISTS fk_candidates_merged_into;
        ALTER TABLE candidates DROP COLUMN IF EXISTS merged_into;
        ALTER TABLE candidate_source_profiles DROP COLUMN IF EXISTS normalized;
        """
    )
