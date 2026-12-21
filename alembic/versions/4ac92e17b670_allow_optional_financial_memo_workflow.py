"""Allow ResearchJobs to opt into optional financial evidence."""

from alembic import op

revision = "4ac92e17b670"
down_revision = "3a69d7b24f81"
branch_labels = None
depends_on = None

_CONSTRAINT = "ck_research_job_workflow_version"


def upgrade() -> None:
    op.drop_constraint(_CONSTRAINT, "research_job", type_="check")
    op.create_check_constraint(
        _CONSTRAINT,
        "research_job",
        "workflow_version IN ('legacy_graph/v1', 'financial_memo/v1', 'financial_memo/v2')",
    )


def downgrade() -> None:
    op.drop_constraint(_CONSTRAINT, "research_job", type_="check")
    op.create_check_constraint(
        _CONSTRAINT,
        "research_job",
        "workflow_version IN ('legacy_graph/v1', 'financial_memo/v1')",
    )
