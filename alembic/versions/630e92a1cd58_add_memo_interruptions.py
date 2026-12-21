"""Save recoverable memo interruptions and fence retry delivery."""

import sqlalchemy as sa
from alembic import op

revision = "630e92a1cd58"
down_revision = "8109e3816a40"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the durable pre-claim recovery state."""
    op.create_table(
        "gold_research_memo_interruptions",
        sa.Column(
            "research_job_id",
            sa.Uuid(),
            sa.ForeignKey("research_job.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "assessment_set_id",
            sa.Uuid(),
            sa.ForeignKey("gold_question_assessment_sets.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "financial_analysis_set_id",
            sa.Uuid(),
            sa.ForeignKey("gold_financial_analysis_sets.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("reason", sa.String(40), nullable=False),
        sa.Column("dispatch_token", sa.Uuid()),
        sa.Column("dispatch_expires_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "(dispatch_token IS NULL) = (dispatch_expires_at IS NULL)",
            name="ck_memo_interruption_dispatch",
        ),
    )


def downgrade() -> None:
    """Remove memo interruption and retry reservations."""
    op.drop_table("gold_research_memo_interruptions")
