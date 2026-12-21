"""Persist terminal SEC retrieval evaluation runs and question results."""

from alembic import op
import sqlalchemy as sa

revision = "7a1b2c3d4e5f"
down_revision = "6e8f1a2b3c4d"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "sec_retrieval_evaluation_runs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("identity_digest", sa.String(64), nullable=False, unique=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("evaluator_version", sa.String(32), nullable=False),
        sa.Column("matching_policy_id", sa.String(64), nullable=False),
        sa.Column("matching_policy_version", sa.String(32), nullable=False),
        sa.Column("inputs", sa.JSON(), nullable=False),
        sa.Column("policy_identities", sa.JSON(), nullable=False),
        sa.Column("aggregate_metrics", sa.JSON(), nullable=True),
        sa.Column("error_detail", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_table(
        "sec_retrieval_question_results",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("run_id", sa.Uuid(), sa.ForeignKey("sec_retrieval_evaluation_runs.id"), nullable=False),
        sa.Column("question_id", sa.String(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("rankings", sa.JSON(), nullable=True),
        sa.Column("metrics", sa.JSON(), nullable=True),
        sa.Column("error_detail", sa.Text(), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("run_id", "question_id"),
    )


def downgrade() -> None:
    op.drop_table("sec_retrieval_question_results")
    op.drop_table("sec_retrieval_evaluation_runs")
