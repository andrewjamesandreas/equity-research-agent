"""Record the commit each parser comparison measured as its baseline."""

import sqlalchemy as sa
from alembic import op

revision = "a4d8e2c61f07"
down_revision = "15c41c762431"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "sec_parser_evaluation_comparisons",
        sa.Column("baseline_revision", sa.String(40)),
    )


def downgrade() -> None:
    op.drop_column("sec_parser_evaluation_comparisons", "baseline_revision")
