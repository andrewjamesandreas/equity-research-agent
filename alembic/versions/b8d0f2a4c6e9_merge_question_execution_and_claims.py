"""Join bounded execution diagnostics with reclaimable question claims.

Revision ID: b8d0f2a4c6e9
Revises: a6d8f0c2e4b1, a7c9e1f3b5d8
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "b8d0f2a4c6e9"
down_revision = ("a6d8f0c2e4b1", "a7c9e1f3b5d8")
branch_labels = None
depends_on = None

# Frozen copy of the SQL this revision applied. Do not edit or import live code.

CREATE_EXECUTION_TRIGGER = """
CREATE TRIGGER question_execution_completed_immutable
BEFORE UPDATE ON gold_question_executions
FOR EACH ROW WHEN (OLD.status = 'completed')
EXECUTE FUNCTION reject_question_assessment_update()
"""


def upgrade() -> None:
    """Retain diagnostics per attempt so a fresh claim cannot erase old failures."""
    table = "gold_question_execution_attempts"
    op.add_column(
        table,
        sa.Column(
            "attempts_snapshot",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )
    op.add_column(
        table, sa.Column("failure_snapshot", postgresql.JSONB(none_as_null=True))
    )
    # Historical executions predate claims. Preserve their actual attempt IDs and
    # diagnostics without inventing a lease token or expiry that never existed.
    op.alter_column(table, "token", nullable=True)
    op.alter_column(table, "expires_at", nullable=True)
    op.create_check_constraint(
        "ck_question_attempt_claim_pair",
        table,
        "(token IS NULL) = (expires_at IS NULL)",
    )
    op.execute("""
        INSERT INTO gold_question_execution_attempts
            (id, execution_id, token, status, started_at, expires_at, finished_at,
             failure_type, attempts_snapshot, failure_snapshot)
        SELECT attempt_id, id, NULL, 'failed', started_at, NULL, completed_at,
               LEFT(failure_snapshot->>'error_type', 200), attempts_snapshot, failure_snapshot
        FROM gold_question_executions
        WHERE status = 'failed' AND failure_snapshot IS NOT NULL
        ON CONFLICT (id) DO NOTHING
    """)
    op.execute("""
        UPDATE gold_question_execution_attempts AS attempt
        SET attempts_snapshot = execution.attempts_snapshot,
            failure_snapshot = execution.failure_snapshot
        FROM gold_question_executions AS execution
        WHERE attempt.id = execution.attempt_id
    """)
    op.execute(
        "DROP TRIGGER question_execution_completed_immutable ON gold_question_executions"
    )
    op.execute(CREATE_EXECUTION_TRIGGER)


def downgrade() -> None:
    """Restore the two parent revisions' schemas and failed-execution guard."""
    op.execute(
        "DROP TRIGGER question_execution_completed_immutable ON gold_question_executions"
    )
    op.execute(
        CREATE_EXECUTION_TRIGGER.replace(
            "OLD.status = 'completed'", "OLD.status IN ('completed', 'failed')"
        )
    )
    table = "gold_question_execution_attempts"
    op.execute(f"DELETE FROM {table} WHERE token IS NULL")
    op.drop_constraint("ck_question_attempt_claim_pair", table, type_="check")
    op.alter_column(table, "token", nullable=False)
    op.alter_column(table, "expires_at", nullable=False)
    op.drop_column(table, "failure_snapshot")
    op.drop_column(table, "attempts_snapshot")
