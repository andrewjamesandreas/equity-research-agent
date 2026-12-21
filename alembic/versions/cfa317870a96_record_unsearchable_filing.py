"""Record the SEC filing that prevented question search."""

from alembic import op
import sqlalchemy as sa

revision = "cfa317870a96"
down_revision = "458ca692ab71"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "sec_filing_processing_jobs",
        sa.Column("unsearchable_accession", sa.String(20), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("sec_filing_processing_jobs", "unsearchable_accession")
