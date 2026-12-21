"""Persist Question Assessment Batch request and token reservations.

Revision ID: e7a9c1d3f5b7
Revises: c9e1f3a5b7d0
"""

from alembic import op
import sqlalchemy as sa

revision = "e7a9c1d3f5b7"
down_revision = "c9e1f3a5b7d0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add composite targets and one durable row for each dispatched request."""
    op.create_unique_constraint(
        "uq_question_execution_id_batch",
        "gold_question_executions",
        ["id", "batch_id"],
    )
    op.create_unique_constraint(
        "uq_question_attempt_id_execution",
        "gold_question_execution_attempts",
        ["id", "execution_id"],
    )
    op.create_table(
        "gold_question_batch_budget_reservations",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("batch_id", sa.UUID(), nullable=False),
        sa.Column("execution_id", sa.UUID(), nullable=False),
        sa.Column("question_execution_attempt_id", sa.UUID(), nullable=False),
        sa.Column("reserved_input_tokens", sa.Integer(), nullable=False),
        sa.Column("reserved_output_tokens", sa.Integer(), nullable=False),
        sa.Column("actual_input_tokens", sa.Integer(), nullable=True),
        sa.Column("actual_output_tokens", sa.Integer(), nullable=True),
        sa.Column(
            "reserved_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("reconciled_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "reserved_input_tokens >= 0",
            name="ck_question_batch_budget_reserved_input",
        ),
        sa.CheckConstraint(
            "reserved_output_tokens > 0",
            name="ck_question_batch_budget_reserved_output",
        ),
        sa.CheckConstraint(
            "actual_input_tokens IS NULL OR actual_input_tokens >= 0",
            name="ck_question_batch_budget_actual_input",
        ),
        sa.CheckConstraint(
            "actual_output_tokens IS NULL OR actual_output_tokens >= 0",
            name="ck_question_batch_budget_actual_output",
        ),
        sa.ForeignKeyConstraint(
            ["execution_id", "batch_id"],
            ["gold_question_executions.id", "gold_question_executions.batch_id"],
            name="fk_question_batch_budget_execution",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["question_execution_attempt_id", "execution_id"],
            [
                "gold_question_execution_attempts.id",
                "gold_question_execution_attempts.execution_id",
            ],
            name="fk_question_batch_budget_attempt",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_gold_question_batch_budget_reservations_batch_id",
        "gold_question_batch_budget_reservations",
        ["batch_id"],
    )


def downgrade() -> None:
    """Remove request reservations and their supporting composite constraints."""
    op.drop_index(
        "ix_gold_question_batch_budget_reservations_batch_id",
        table_name="gold_question_batch_budget_reservations",
    )
    op.drop_table("gold_question_batch_budget_reservations")
    op.drop_constraint(
        "uq_question_attempt_id_execution",
        "gold_question_execution_attempts",
        type_="unique",
    )
    op.drop_constraint(
        "uq_question_execution_id_batch",
        "gold_question_executions",
        type_="unique",
    )
