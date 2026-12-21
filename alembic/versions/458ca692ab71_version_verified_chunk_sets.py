"""Keep verified SEC chunk replacements alongside their originally cited evidence."""

from alembic import op
import sqlalchemy as sa

revision = "458ca692ab71"
down_revision = "76a4b31de90f"
branch_labels = None
depends_on = None

OPS = "regulatory_filing_chunking_operations"
SELECTED = "sec_filing_processing_job_documents"
KEY = "uq_regulatory_filing_chunking_operation_identity"
COLUMNS = [
    "filing_document_id",
    "chunker_policy_id",
    "chunker_policy_version",
    "chunker_strategy",
    "chunker_tokenizer",
    "chunker_max_tokens",
    "chunker_overlap_tokens",
]


def upgrade() -> None:
    op.add_column(
        OPS, sa.Column("generation", sa.Integer(), server_default="0", nullable=False)
    )
    op.add_column(
        OPS, sa.Column("verified_parser_version", sa.String(80), nullable=True)
    )
    op.drop_constraint(KEY, OPS, type_="unique")
    op.create_unique_constraint(KEY, OPS, [*COLUMNS, "generation"])
    op.add_column(
        SELECTED, sa.Column("chunking_operation_id", sa.Uuid(), nullable=True)
    )
    op.create_foreign_key(
        "fk_sec_selected_chunk_operation",
        SELECTED,
        OPS,
        ["chunking_operation_id", "filing_document_id"],
        ["id", "filing_document_id"],
    )


def downgrade() -> None:
    # The existing unique constraint deliberately refuses a downgrade when
    # two generations would collapse. Their retained citations must survive.
    op.drop_constraint(KEY, OPS, type_="unique")
    op.create_unique_constraint(KEY, OPS, COLUMNS)
    op.drop_constraint("fk_sec_selected_chunk_operation", SELECTED, type_="foreignkey")
    op.drop_column(SELECTED, "chunking_operation_id")
    op.drop_column(OPS, "verified_parser_version")
    op.drop_column(OPS, "generation")
