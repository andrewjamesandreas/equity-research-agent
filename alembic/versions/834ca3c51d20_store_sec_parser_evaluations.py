"""Store local SEC parser measurement history."""

import sqlalchemy as sa
from alembic import op

revision = "834ca3c51d20"
down_revision = "62bdadbb7125"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "sec_parser_evaluation_runs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("change", sa.Text(), nullable=False),
        sa.Column("identity", sa.JSON(), nullable=False),
        sa.Column("identity_digest", sa.String(64), nullable=False, index=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("training", sa.JSON()),
        sa.Column("test", sa.JSON()),
        sa.Column("error", sa.Text()),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
    )


def downgrade() -> None:
    op.drop_table("sec_parser_evaluation_runs")
