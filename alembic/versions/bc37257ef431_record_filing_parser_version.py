"""Record the actual parser on each operation and its consuming run."""

import sqlalchemy as sa
from alembic import op

revision = "bc37257ef431"
down_revision = "01c49a028fba"
branch_labels = None
depends_on = None

_TABLES = ("regulatory_filing_chunking_operations", "sec_filing_processing_job_documents")


def upgrade() -> None:
    op.add_column(_TABLES[0], sa.Column("parser_attempt", sa.Integer(), nullable=True))
    for table in _TABLES:
        op.add_column(table, sa.Column("parser_version", sa.String(80), nullable=True))


def downgrade() -> None:
    op.drop_column(_TABLES[0], "parser_attempt")
    for table in reversed(_TABLES):
        op.drop_column(table, "parser_version")
