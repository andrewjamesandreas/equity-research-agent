"""Record SEC filings a processing job skipped because SEC kept failing."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "3c5e7a9b1d24"
down_revision = "a9029f4129c4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "sec_filing_processing_jobs",
        sa.Column(
            "unavailable_filings",
            JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )


def downgrade() -> None:
    op.drop_column("sec_filing_processing_jobs", "unavailable_filings")
