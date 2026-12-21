"""Version SEC evidence packets so RRF runs do not reuse diverse rankings."""

from alembic import op
import sqlalchemy as sa

revision = "8c5d6e7f9012"
down_revision = "7a1b2c3d4e5f"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "sec_evidence_packets",
        sa.Column(
            "retrieval_policy_id",
            sa.String(),
            nullable=False,
            server_default="legacy_diverse",
        ),
    )
    op.add_column(
        "sec_evidence_packets",
        sa.Column(
            "retrieval_policy_version",
            sa.String(),
            nullable=False,
            server_default="v1",
        ),
    )
    op.add_column(
        "sec_evidence_packets",
        sa.Column("rrf_k", sa.Integer(), nullable=False, server_default="0"),
    )
    op.drop_constraint(
        "uq_sec_evidence_packet_identity", "sec_evidence_packets", type_="unique"
    )
    op.create_unique_constraint(
        "uq_sec_evidence_packet_identity",
        "sec_evidence_packets",
        [
            "research_job_id",
            "question_set_id",
            "question_set_version",
            "retrieval_policy_id",
            "retrieval_policy_version",
            "rrf_k",
        ],
    )
    op.create_check_constraint(
        "ck_sec_packet_rrf_k", "sec_evidence_packets", "rrf_k >= 0"
    )
    op.alter_column("sec_evidence_packets", "retrieval_policy_id", server_default="rrf")
    op.alter_column("sec_evidence_packets", "rrf_k", server_default="60")


def downgrade() -> None:
    op.drop_constraint("ck_sec_packet_rrf_k", "sec_evidence_packets", type_="check")
    op.drop_constraint(
        "uq_sec_evidence_packet_identity", "sec_evidence_packets", type_="unique"
    )
    op.create_unique_constraint(
        "uq_sec_evidence_packet_identity",
        "sec_evidence_packets",
        ["research_job_id", "question_set_id", "question_set_version"],
    )
    op.drop_column("sec_evidence_packets", "rrf_k")
    op.drop_column("sec_evidence_packets", "retrieval_policy_version")
    op.drop_column("sec_evidence_packets", "retrieval_policy_id")
