"""Link parser measurements to their evaluated merge target."""

import sqlalchemy as sa
from alembic import op

revision = "01c49a028fba"
down_revision = "834ca3c51d20"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "sec_parser_evaluation_comparisons",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "candidate_id",
            sa.Uuid(),
            sa.ForeignKey("sec_parser_evaluation_runs.id"),
            nullable=False,
        ),
        sa.Column(
            "baseline_id",
            sa.Uuid(),
            sa.ForeignKey("sec_parser_evaluation_runs.id"),
            nullable=False,
        ),
        sa.Column("target", sa.Text(), nullable=False),
        sa.Column("verdict", sa.String(32), nullable=False),
        sa.Column(
            "compared_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_table("sec_parser_evaluation_comparisons")
