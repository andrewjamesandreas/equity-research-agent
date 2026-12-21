"""Bind new SEC packets to the ResearchJob's immutable configuration.

Revision ID: c3e5f7a9b1d2
Revises: b2d4f6a8c0e1
"""

from alembic import op
import sqlalchemy as sa

revision = "c3e5f7a9b1d2"
down_revision = "b2d4f6a8c0e1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # NULL is historical provenance, never an inferred champion assignment.
    op.add_column(
        "sec_evidence_packets",
        sa.Column("configuration_record_id", sa.Uuid(), nullable=True),
    )
    op.add_column(
        "sec_evidence_packets",
        sa.Column("configuration_execution_digest", sa.String(64), nullable=True),
    )
    op.create_unique_constraint(
        "uq_research_job_id_sec_configuration",
        "research_job",
        ["id", "sec_retrieval_configuration_id"],
    )
    op.create_unique_constraint(
        "uq_sec_configuration_id_digest",
        "sec_retrieval_configurations",
        ["id", "execution_digest"],
    )
    op.create_check_constraint(
        "ck_sec_packet_configuration_identity",
        "sec_evidence_packets",
        "(configuration_record_id IS NULL AND configuration_execution_digest IS NULL) OR (configuration_record_id IS NOT NULL AND configuration_execution_digest IS NOT NULL)",
    )
    op.create_foreign_key(
        "fk_sec_packet_job_configuration",
        "sec_evidence_packets",
        "research_job",
        ["research_job_id", "configuration_record_id"],
        ["id", "sec_retrieval_configuration_id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_sec_packet_configuration_digest",
        "sec_evidence_packets",
        "sec_retrieval_configurations",
        ["configuration_record_id", "configuration_execution_digest"],
        ["id", "execution_digest"],
        ondelete="RESTRICT",
    )
    op.execute("""
        CREATE FUNCTION require_sec_packet_configuration() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.configuration_record_id IS DISTINCT FROM (
                SELECT sec_retrieval_configuration_id FROM research_job
                WHERE id = NEW.research_job_id
            ) THEN
                RAISE EXCEPTION 'Packet configuration must match ResearchJob pin'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER sec_packet_configuration_required
        BEFORE INSERT OR UPDATE OF configuration_record_id, research_job_id
        ON sec_evidence_packets
        FOR EACH ROW EXECUTE FUNCTION require_sec_packet_configuration()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER sec_packet_configuration_required ON sec_evidence_packets")
    op.execute("DROP FUNCTION require_sec_packet_configuration()")
    op.drop_constraint(
        "fk_sec_packet_configuration_digest", "sec_evidence_packets", type_="foreignkey"
    )
    op.drop_constraint(
        "fk_sec_packet_job_configuration", "sec_evidence_packets", type_="foreignkey"
    )
    op.drop_constraint(
        "ck_sec_packet_configuration_identity", "sec_evidence_packets", type_="check"
    )
    op.drop_constraint(
        "uq_sec_configuration_id_digest", "sec_retrieval_configurations", type_="unique"
    )
    op.drop_constraint(
        "uq_research_job_id_sec_configuration", "research_job", type_="unique"
    )
    op.drop_column("sec_evidence_packets", "configuration_execution_digest")
    op.drop_column("sec_evidence_packets", "configuration_record_id")
