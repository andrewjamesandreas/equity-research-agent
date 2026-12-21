"""Persist bounded question model attempts and terminal failures.

Revision ID: a6d8f0c2e4b1
Revises: f6b8d0e2a4c7
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "a6d8f0c2e4b1"
down_revision = "f6b8d0e2a4c7"
branch_labels = None
depends_on = None

# Frozen copy of the SQL this revision applied. Do not edit or import live code.

CREATE_EXECUTION_TRIGGER = """
CREATE TRIGGER question_execution_completed_immutable
BEFORE UPDATE ON gold_question_executions
FOR EACH ROW WHEN (OLD.status = 'completed')
EXECUTE FUNCTION reject_question_assessment_update()
"""


def publication_delete_trigger(table_name: str) -> str:
    """Prevent independent deletion while permitting parent-owned cascades."""
    condition = (
        " WHEN (OLD.status IN ('completed', 'failed'))"
        if table_name == "gold_question_executions"
        else ""
    )
    return (
        f"CREATE TRIGGER {table_name}_delete BEFORE DELETE ON {table_name} "
        f"FOR EACH ROW{condition} EXECUTE FUNCTION reject_question_publication_delete()"
    )


def upgrade() -> None:
    op.add_column(
        "gold_question_executions",
        sa.Column(
            "attempts_snapshot",
            postgresql.JSONB(),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )
    op.add_column(
        "gold_question_executions",
        sa.Column("failure_snapshot", postgresql.JSONB(none_as_null=True)),
    )
    op.create_check_constraint(
        "ck_question_execution_failed_diagnostics",
        "gold_question_executions",
        "status <> 'failed' OR (failure_snapshot IS NOT NULL AND completed_at IS NOT NULL "
        "AND started_at IS NOT NULL AND model_messages IS NULL AND proposal_snapshot IS NULL)",
        # Legacy failed rows have no diagnostics. Preserve their unknown history;
        # enforce complete diagnostics on new writes without fabricating a backfill.
        postgresql_not_valid=True,
    )
    op.create_check_constraint(
        "ck_question_execution_no_completed_failure",
        "gold_question_executions",
        "status <> 'completed' OR failure_snapshot IS NULL",
    )
    op.execute(
        "DROP TRIGGER question_execution_completed_immutable ON gold_question_executions"
    )
    op.execute(
        CREATE_EXECUTION_TRIGGER.replace(
            "OLD.status = 'completed'", "OLD.status IN ('completed', 'failed')"
        )
    )
    op.execute(
        "DROP TRIGGER gold_question_executions_delete ON gold_question_executions"
    )
    op.execute(publication_delete_trigger("gold_question_executions"))


def downgrade() -> None:
    op.execute(
        "DROP TRIGGER gold_question_executions_delete ON gold_question_executions"
    )
    op.execute(
        "CREATE TRIGGER gold_question_executions_delete BEFORE DELETE ON "
        "gold_question_executions FOR EACH ROW WHEN (OLD.status = 'completed') "
        "EXECUTE FUNCTION reject_question_publication_delete()"
    )
    op.execute(
        "DROP TRIGGER question_execution_completed_immutable ON gold_question_executions"
    )
    op.execute(
        "CREATE TRIGGER question_execution_completed_immutable BEFORE UPDATE ON "
        "gold_question_executions FOR EACH ROW WHEN (OLD.status = 'completed') "
        "EXECUTE FUNCTION reject_question_assessment_update()"
    )
    op.drop_constraint(
        "ck_question_execution_no_completed_failure",
        "gold_question_executions",
        type_="check",
    )
    op.drop_constraint(
        "ck_question_execution_failed_diagnostics",
        "gold_question_executions",
        type_="check",
    )
    op.drop_column("gold_question_executions", "failure_snapshot")
    op.drop_column("gold_question_executions", "attempts_snapshot")
