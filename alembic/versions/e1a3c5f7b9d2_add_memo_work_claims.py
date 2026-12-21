"""Fence memo writers and retain expired and failed invocation diagnostics.

Revision ID: e1a3c5f7b9d2
Revises: d0f2a4c6e8b1
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "e1a3c5f7b9d2"
down_revision = "d0f2a4c6e8b1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Keep original runs and archive pre-claim failures before recovery."""
    op.add_column("gold_research_memo_runs", sa.Column("claim_token", sa.UUID()))
    op.add_column(
        "gold_research_memo_runs",
        sa.Column("claim_expires_at", sa.DateTime(timezone=True)),
    )
    op.create_check_constraint(
        "ck_memo_claim_pair",
        "gold_research_memo_runs",
        "(claim_token IS NULL) = (claim_expires_at IS NULL)",
    )
    op.create_table(
        "gold_research_memo_attempts",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("run_id", sa.UUID(), nullable=False),
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        sa.Column("token", sa.UUID()),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("failure_snapshot", postgresql.JSONB(none_as_null=True)),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(
            ["run_id"], ["gold_research_memo_runs.id"], ondelete="CASCADE"
        ),
        sa.UniqueConstraint("run_id", "attempt_number"),
        sa.UniqueConstraint("token"),
        sa.CheckConstraint("attempt_number > 0", name="ck_memo_attempt_number"),
        sa.CheckConstraint(
            "(token IS NULL) = (expires_at IS NULL)", name="ck_memo_attempt_claim_pair"
        ),
        sa.CheckConstraint(
            "(status = 'running' AND token IS NOT NULL AND completed_at IS NULL AND failure_snapshot IS NULL) OR "
            "(status = 'expired' AND token IS NOT NULL AND completed_at IS NOT NULL AND failure_snapshot IS NULL) OR "
            "(status = 'completed' AND token IS NOT NULL AND completed_at IS NOT NULL AND failure_snapshot IS NULL) OR "
            "(status = 'failed' AND completed_at IS NOT NULL AND failure_snapshot IS NOT NULL)",
            name="ck_memo_attempt_shape",
        ),
    )
    op.execute("""
        INSERT INTO gold_research_memo_attempts
            (id, run_id, attempt_number, status, started_at, completed_at, failure_snapshot)
        SELECT gen_random_uuid(), id, 1, 'failed', created_at, completed_at, failure_snapshot
        FROM gold_research_memo_runs WHERE status = 'failed'
    """)


def downgrade() -> None:
    """Remove empty claim storage; refuse to discard retained invocation history."""
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM gold_research_memo_attempts WHERE token IS NOT NULL) THEN
                RAISE EXCEPTION 'Cannot discard retained memo execution attempts';
            END IF;
        END $$
    """)
    op.drop_table("gold_research_memo_attempts")
    op.drop_constraint("ck_memo_claim_pair", "gold_research_memo_runs", type_="check")
    op.drop_column("gold_research_memo_runs", "claim_expires_at")
    op.drop_column("gold_research_memo_runs", "claim_token")
