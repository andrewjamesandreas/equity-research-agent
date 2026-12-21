"""Record review findings on completed SEC filing chunking operations."""

import sqlalchemy as sa
from alembic import op

revision = "62bdadbb7125"
down_revision = "5dc08f18ab31"
branch_labels = None
depends_on = None

_TABLE = "regulatory_filing_chunking_operations"


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column("review_detail", sa.String(2000), nullable=True))


def downgrade() -> None:
    op.drop_column(_TABLE, "review_detail")
