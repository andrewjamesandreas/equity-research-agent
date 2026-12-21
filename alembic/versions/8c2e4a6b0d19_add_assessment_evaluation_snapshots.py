"""Add evaluation-owned assessment run and checkpoint records."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "8c2e4a6b0d19"
down_revision = "f9b1c3d5e7a2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "assessment_evaluation_runs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "parent_run_id", sa.Uuid(), sa.ForeignKey("assessment_evaluation_runs.id")
        ),
        sa.Column(
            "comparison_run_id",
            sa.Uuid(),
            sa.ForeignKey("assessment_evaluation_runs.id"),
        ),
        sa.Column("configuration_id", sa.String(), nullable=False),
        sa.Column("configuration_version", sa.String(), nullable=False),
        sa.Column("configuration_digest", sa.String(64), nullable=False),
        sa.Column("benchmark_id", sa.String(), nullable=False),
        sa.Column("benchmark_digest", sa.String(64), nullable=False),
        sa.Column("method_version", sa.String(), nullable=False),
        sa.Column("method_description", sa.Text(), nullable=False),
        sa.Column("snapshot", JSONB(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("error_detail", sa.Text()),
        sa.CheckConstraint(
            "status IN ('running', 'reviewing', 'complete', 'failed')",
            name="assessment_evaluation_run_status",
        ),
    )
    op.create_table(
        "assessment_evaluation_cases",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "run_id",
            sa.Uuid(),
            sa.ForeignKey("assessment_evaluation_runs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("case_id", sa.String(), nullable=False),
        sa.Column("case_order", sa.Integer(), nullable=False),
        sa.Column("input_digest", sa.String(64), nullable=False),
        sa.Column("output_digest", sa.String(64)),
        sa.Column("snapshot", JSONB(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("run_id", "case_id"),
        sa.UniqueConstraint("run_id", "case_order"),
        sa.UniqueConstraint("id", "output_digest"),
        sa.CheckConstraint("case_order >= 0", name="assessment_evaluation_case_order"),
        sa.CheckConstraint(
            "status IN ('pending', 'completed', 'failed')",
            name="assessment_evaluation_case_status",
        ),
    )
    op.create_table(
        "assessment_evaluation_attempts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "case_record_id",
            sa.Uuid(),
            sa.ForeignKey("assessment_evaluation_cases.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("phase", sa.String(16), nullable=False),
        sa.Column("attempt_order", sa.Integer(), nullable=False),
        sa.Column("invocation_id", sa.Uuid(), nullable=False),
        sa.Column("outcome", sa.String(), nullable=False),
        sa.Column("snapshot", JSONB(), nullable=False),
        sa.UniqueConstraint("case_record_id", "phase", "attempt_order"),
        sa.CheckConstraint(
            "attempt_order > 0", name="assessment_evaluation_attempt_order"
        ),
        sa.CheckConstraint(
            "phase IN ('assessment', 'review')",
            name="assessment_evaluation_attempt_phase",
        ),
    )
    op.create_table(
        "assessment_evaluation_reviews",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("case_record_id", sa.Uuid(), nullable=False),
        sa.Column("review_order", sa.Integer(), nullable=False),
        sa.Column("output_digest", sa.String(64), nullable=False),
        sa.Column("rubric_version", sa.String(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("snapshot", JSONB(), nullable=False),
        sa.Column(
            "completed_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["case_record_id", "output_digest"],
            [
                "assessment_evaluation_cases.id",
                "assessment_evaluation_cases.output_digest",
            ],
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("case_record_id", "review_order"),
        sa.CheckConstraint(
            "review_order > 0", name="assessment_evaluation_review_order"
        ),
    )
    op.create_table(
        "assessment_evaluation_summaries",
        sa.Column(
            "run_id",
            sa.Uuid(),
            sa.ForeignKey("assessment_evaluation_runs.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("snapshot", JSONB(), nullable=False),
        sa.Column(
            "completed_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_table("assessment_evaluation_summaries")
    op.drop_table("assessment_evaluation_reviews")
    op.drop_table("assessment_evaluation_attempts")
    op.drop_table("assessment_evaluation_cases")
    op.drop_table("assessment_evaluation_runs")
