"""Keep the original financial outcome when resuming a memo."""

import sqlalchemy as sa
from alembic import op

revision = "5dc08f18ab31"
down_revision = "4ac92e17b670"
branch_labels = None
depends_on = None

_TABLE = "gold_research_memo_interruptions"
_FINANCIAL_FK = "fk_memo_interruption_financial_unavailability"
_OUTCOME_CHECK = "ck_memo_interruption_financial_outcome"
_OWNER_CHECK = "ck_memo_interruption_unavailability_ownership"


def upgrade() -> None:
    op.alter_column(_TABLE, "financial_analysis_set_id", nullable=True)
    op.add_column(_TABLE, sa.Column("financial_unavailability_job_id", sa.Uuid()))
    op.create_foreign_key(
        _FINANCIAL_FK,
        _TABLE,
        "financial_unavailability",
        ["financial_unavailability_job_id"],
        ["research_job_id"],
    )
    op.create_check_constraint(
        _OUTCOME_CHECK,
        _TABLE,
        "(financial_analysis_set_id IS NULL) <> (financial_unavailability_job_id IS NULL)",
    )
    op.create_check_constraint(
        _OWNER_CHECK,
        _TABLE,
        "financial_unavailability_job_id IS NULL OR financial_unavailability_job_id = research_job_id",
    )


def downgrade() -> None:
    # Refuse to change the schema while filings-only interruptions need it.
    op.alter_column(_TABLE, "financial_analysis_set_id", nullable=False)
    op.drop_constraint(_OWNER_CHECK, _TABLE, type_="check")
    op.drop_constraint(_OUTCOME_CHECK, _TABLE, type_="check")
    op.drop_constraint(_FINANCIAL_FK, _TABLE, type_="foreignkey")
    op.drop_column(_TABLE, "financial_unavailability_job_id")
