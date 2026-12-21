"""Preserve each fixed query's search-method ranks in SEC evidence packets."""

from alembic import op
import sqlalchemy as sa

revision = "4b8c2d6e9f10"
down_revision = "3f7a9b2c4d6e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Backfill existing outcomes as semantic and allow separate keyword lists."""
    op.add_column(
        "sec_evidence_packet_queries",
        sa.Column(
            "search_method", sa.String(8), nullable=False, server_default="semantic"
        ),
    )
    op.drop_constraint(
        "uq_sec_packet_query_id", "sec_evidence_packet_queries", type_="unique"
    )
    op.create_unique_constraint(
        "uq_sec_packet_query_id",
        "sec_evidence_packet_queries",
        ["packet_id", "query_id", "search_method"],
    )
    op.create_check_constraint(
        "ck_sec_packet_query_method",
        "sec_evidence_packet_queries",
        "search_method IN ('semantic', 'keyword')",
    )


def downgrade() -> None:
    """Restore semantic-only storage, refusing to discard keyword provenance."""
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM sec_evidence_packet_queries WHERE search_method <> 'semantic')"
        )
    ):
        raise ValueError("Cannot downgrade while keyword packet outcomes exist")
    op.drop_constraint(
        "ck_sec_packet_query_method", "sec_evidence_packet_queries", type_="check"
    )
    op.drop_constraint(
        "uq_sec_packet_query_id", "sec_evidence_packet_queries", type_="unique"
    )
    op.create_unique_constraint(
        "uq_sec_packet_query_id",
        "sec_evidence_packet_queries",
        ["packet_id", "query_id"],
    )
    op.drop_column("sec_evidence_packet_queries", "search_method")
