"""Outbox trace context.

Revision ID: 0006_outbox_trace_context
Revises: 0005_data_protection
Create Date: 2026-12-07

V2 task 12.1 (P5-REQ-006 criterion 3: trace context crosses the outbox).

``outbox_commands.trace_context`` holds the W3C ``traceparent`` (and ``tracestate`` when present)
of the span that enqueued the command, so the worker that runs the command continues the same
trace. It is NULL when the enqueuing code was not traced. The CHECK keeps it to those two keys with
bounded string values: it can never carry baggage or anything else a caller put in a carrier.

The application role's table-level grants on ``outbox_commands`` (0001) already cover the column.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0006_outbox_trace_context"
down_revision: str | None = "0005_data_protection"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE outbox_commands
            ADD COLUMN trace_context jsonb
            CONSTRAINT outbox_commands_trace_context_shape CHECK (
                trace_context IS NULL OR (
                    jsonb_typeof(trace_context) = 'object'
                    AND trace_context ?& ARRAY['traceparent']
                    AND (trace_context - 'traceparent' - 'tracestate') = '{}'::jsonb
                    AND jsonb_typeof(trace_context -> 'traceparent') = 'string'
                    AND length(trace_context ->> 'traceparent') <= 512
                    AND (
                        NOT trace_context ? 'tracestate'
                        OR (
                            jsonb_typeof(trace_context -> 'tracestate') = 'string'
                            AND length(trace_context ->> 'tracestate') <= 512
                        )
                    )
                )
            )
        """
    )


def downgrade() -> None:
    op.execute("ALTER TABLE outbox_commands DROP COLUMN IF EXISTS trace_context")
