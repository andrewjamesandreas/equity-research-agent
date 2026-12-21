"""Add the operator switch that pauses new ResearchJob admission.

Revision ID: a9029f4129c4
Revises: 7a18e405cf92
"""

from alembic import op
import sqlalchemy as sa

revision = "a9029f4129c4"
down_revision = "7a18e405cf92"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the singleton switch, open, so admissions can lock its row."""
    op.create_table(
        "research_submission_control",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("paused", sa.Boolean(), nullable=False),
        sa.Column("reason", sa.String(500), nullable=True),
        sa.Column("changed_by", sa.String(100), nullable=True),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("id = 1", name="ck_research_submission_control_singleton"),
    )
    op.execute("INSERT INTO research_submission_control (id, paused) VALUES (1, false)")


def downgrade() -> None:
    op.drop_table("research_submission_control")
