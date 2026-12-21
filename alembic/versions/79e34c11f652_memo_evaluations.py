"""Record detached memo evaluation attempts and reviews."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "79e34c11f652"
down_revision = "2d4f6a8c0e12"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create durable evaluation attempts and their reviews."""
    op.create_table(
        "memo_evaluation_attempts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "source_run_id",
            sa.Uuid(),
            sa.ForeignKey("gold_research_memo_runs.id"),
            nullable=False,
        ),
        sa.Column("baseline_id", sa.Uuid()),
        sa.Column("retry_of", sa.Uuid()),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("draft_digest", sa.String(64)),
        *(
            sa.Column(name, JSONB(), nullable=False)
            for name in (
                "configuration",
                "artifacts",
                "aliases",
                "citations",
                "result",
                "gateway",
            )
        ),
        sa.UniqueConstraint("id", "source_run_id"),
        sa.UniqueConstraint("id", "draft_digest"),
        sa.ForeignKeyConstraint(
            ["baseline_id", "source_run_id"],
            ["memo_evaluation_attempts.id", "memo_evaluation_attempts.source_run_id"],
        ),
        sa.ForeignKeyConstraint(
            ["retry_of", "source_run_id"],
            ["memo_evaluation_attempts.id", "memo_evaluation_attempts.source_run_id"],
        ),
        sa.CheckConstraint("status in ('started','failed','accepted')"),
    )
    op.create_index(
        "ix_memo_evaluation_attempts_source_run_id",
        "memo_evaluation_attempts",
        ["source_run_id"],
    )
    op.create_table(
        "memo_evaluation_reviews",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("attempt_id", sa.Uuid(), nullable=False),
        sa.Column("draft_digest", sa.String(64), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("review", JSONB(), nullable=False),
        sa.ForeignKeyConstraint(
            ["attempt_id", "draft_digest"],
            ["memo_evaluation_attempts.id", "memo_evaluation_attempts.draft_digest"],
        ),
    )
    op.create_index(
        "ix_memo_evaluation_reviews_attempt_id",
        "memo_evaluation_reviews",
        ["attempt_id"],
    )


def downgrade() -> None:
    """Remove the evaluation review and attempt tables."""
    op.drop_table("memo_evaluation_reviews")
    op.drop_table("memo_evaluation_attempts")
