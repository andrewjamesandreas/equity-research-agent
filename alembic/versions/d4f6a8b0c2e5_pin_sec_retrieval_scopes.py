"""Persist latest-filings retrieval pins without changing historical packets.

Revision ID: d4f6a8b0c2e5
Revises: c3e5f7a9b1d2
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "d4f6a8b0c2e5"
down_revision = "c3e5f7a9b1d2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "sec_retrieval_scopes",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("research_job_id", sa.Uuid(), nullable=False),
        sa.Column("processing_job_id", sa.Uuid(), nullable=False),
        sa.Column("configuration_record_id", sa.Uuid(), nullable=False),
        sa.Column("configuration_execution_digest", sa.String(64), nullable=False),
        sa.Column("cutoff", sa.DateTime(timezone=True), nullable=False),
        sa.Column("content_digest", sa.String(64), nullable=False),
        sa.Column("snapshot", postgresql.JSONB(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint("research_job_id", name="uq_sec_retrieval_scope_job"),
        sa.UniqueConstraint(
            "id", "research_job_id", name="uq_sec_retrieval_scope_identity"
        ),
        sa.ForeignKeyConstraint(
            ["research_job_id", "processing_job_id"],
            ["research_job.id", "research_job.sec_filing_processing_job_id"],
            name="fk_sec_scope_authoritative_job",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["research_job_id", "configuration_record_id"],
            ["research_job.id", "research_job.sec_retrieval_configuration_id"],
            name="fk_sec_scope_configuration",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["configuration_record_id", "configuration_execution_digest"],
            [
                "sec_retrieval_configurations.id",
                "sec_retrieval_configurations.execution_digest",
            ],
            name="fk_sec_scope_configuration_digest",
            ondelete="RESTRICT",
        ),
    )
    # No backfill: NULL remains historical provenance rather than a new selection.
    op.add_column(
        "sec_evidence_packets",
        sa.Column("retrieval_scope_id", sa.Uuid(), nullable=True),
    )
    op.create_foreign_key(
        "fk_sec_packet_retrieval_scope",
        "sec_evidence_packets",
        "sec_retrieval_scopes",
        ["retrieval_scope_id", "research_job_id"],
        ["id", "research_job_id"],
        ondelete="RESTRICT",
    )
    op.execute("""
        CREATE FUNCTION reject_sec_retrieval_scope_update() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'SEC retrieval scopes are immutable' USING ERRCODE = '23514';
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER sec_retrieval_scope_immutable BEFORE UPDATE ON sec_retrieval_scopes
        FOR EACH ROW EXECUTE FUNCTION reject_sec_retrieval_scope_update()
    """)


def downgrade() -> None:
    op.drop_constraint(
        "fk_sec_packet_retrieval_scope", "sec_evidence_packets", type_="foreignkey"
    )
    op.drop_column("sec_evidence_packets", "retrieval_scope_id")
    op.drop_table("sec_retrieval_scopes")
    op.execute("DROP FUNCTION reject_sec_retrieval_scope_update()")
