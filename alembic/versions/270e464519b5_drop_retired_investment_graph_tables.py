"""Drop the retired investment-graph tables and their stored records.

The memo pipeline no longer reads or writes these tables. Upgrade drops them
children first. Downgrade recreates the empty tables as the initial schema
defined them; the dropped records cannot be restored.

Revision ID: 270e464519b5
Revises: c0fd611ce695
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "270e464519b5"
down_revision = "c0fd611ce695"
branch_labels = None
depends_on = None

_TABLES_CHILDREN_FIRST = (
    "gold_critique_responses",
    "gold_critiques",
    "gold_valuation_versions",
    "gold_review_rounds",
    "gold_model_transcript_entries",
    "gold_investment_decisions",
    "gold_agents",
    "gold_economic_snapshots",
    "gold_market_snapshots",
    "gold_agent_runs",
)


def upgrade() -> None:
    """Drop every graph table after the tables that reference it."""
    for table in _TABLES_CHILDREN_FIRST:
        op.drop_table(table)


def downgrade() -> None:
    """Recreate the empty graph tables, parents first."""
    _create_agent_runs()
    _create_decision_dimensions()
    _create_investment_decisions()
    _create_transcript_entries()
    _create_review_tables()


def _create_agent_runs() -> None:
    op.create_table(
        "gold_agent_runs",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("research_job_id", sa.UUID(), nullable=False),
        sa.Column("role", sa.String(length=30), nullable=False),
        sa.Column("configured_model", sa.String(length=100), nullable=False),
        sa.Column("execution_order", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("execution_order > 0", name="ck_agent_run_execution_order"),
        sa.ForeignKeyConstraint(
            ["research_job_id"], ["research_job.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "research_job_id",
            "execution_order",
            name="uq_agent_run_job_execution_order",
        ),
    )
    op.create_index(
        "ix_gold_agent_runs_research_job_id", "gold_agent_runs", ["research_job_id"]
    )


def _dimension_columns() -> list[sa.Column]:
    """Return the shared columns every legacy decision dimension carried."""
    return [
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("research_job_id", sa.UUID(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    ]


def _dimension_constraints() -> list[sa.Constraint]:
    return [
        sa.ForeignKeyConstraint(["research_job_id"], ["research_job.id"]),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
        sa.PrimaryKeyConstraint("id"),
    ]


def _create_dimension_indexes(table: str, *columns: str) -> None:
    for column in (*columns, "research_job_id", "user_id"):
        op.create_index(f"ix_{table}_{column}", table, [column])


def _create_decision_dimensions() -> None:
    op.create_table(
        "gold_agents",
        sa.Column("analyst_model", sa.String(length=30), nullable=False),
        sa.Column("portfolio_manager_model", sa.String(length=30), nullable=False),
        *_dimension_columns(),
        *_dimension_constraints(),
    )
    _create_dimension_indexes("gold_agents")
    op.create_table(
        "gold_economic_snapshots",
        sa.Column("country", sa.String(), nullable=False),
        sa.Column("equity_risk_premium", sa.Float(), nullable=True),
        sa.Column(
            "risk_free_rate",
            sa.Float(),
            nullable=True,
            comment="10-year government base rate",
        ),
        sa.Column("indicators", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "mapping_metadata", postgresql.JSONB(astext_type=sa.Text()), nullable=False
        ),
        *_dimension_columns(),
        *_dimension_constraints(),
    )
    _create_dimension_indexes("gold_economic_snapshots", "country")
    op.create_table(
        "gold_market_snapshots",
        sa.Column("symbol", sa.String(length=10), nullable=False),
        sa.Column(
            "market_beta",
            sa.Float(),
            nullable=True,
            comment="Reported market beta for the stock",
        ),
        sa.Column(
            "currency",
            sa.String(),
            nullable=False,
            comment="Currency of home country",
        ),
        sa.Column(
            "key_market_data",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
            comment=(
                "Key market data such as latest price, last dividend, average volume"
            ),
        ),
        sa.Column(
            "mapping_metadata", postgresql.JSONB(astext_type=sa.Text()), nullable=False
        ),
        *_dimension_columns(),
        *_dimension_constraints(),
    )
    _create_dimension_indexes("gold_market_snapshots", "symbol")


def _create_investment_decisions() -> None:
    op.create_table(
        "gold_investment_decisions",
        sa.Column("ticker", sa.String(length=10), nullable=False),
        sa.Column("recommendation", sa.String(length=10), nullable=False),
        sa.Column("conviction", sa.Integer(), nullable=False),
        sa.Column("rationale", sa.String(), nullable=False),
        sa.Column("pm_overlay", sa.String(), nullable=True),
        sa.Column(
            "approved_summary",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            comment="Full AnalystSummary snapshot",
        ),
        sa.Column("agent_run_id", sa.UUID(), nullable=False),
        sa.Column("agent_id", sa.Integer(), nullable=False),
        sa.Column("economic_id", sa.Integer(), nullable=False),
        sa.Column("market_id", sa.Integer(), nullable=False),
        *_dimension_columns(),
        sa.ForeignKeyConstraint(["agent_id"], ["gold_agents.id"]),
        sa.ForeignKeyConstraint(["agent_run_id"], ["gold_agent_runs.id"]),
        sa.ForeignKeyConstraint(["economic_id"], ["gold_economic_snapshots.id"]),
        sa.ForeignKeyConstraint(["market_id"], ["gold_market_snapshots.id"]),
        *_dimension_constraints(),
        sa.UniqueConstraint("agent_run_id"),
    )
    _create_dimension_indexes("gold_investment_decisions", "ticker")


def _create_transcript_entries() -> None:
    op.create_table(
        "gold_model_transcript_entries",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("research_job_id", sa.UUID(), nullable=False),
        sa.Column("agent_run_id", sa.UUID(), nullable=False),
        sa.Column("entry_order", sa.Integer(), nullable=False),
        sa.Column("message", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("entry_order > 0", name="ck_transcript_entry_order"),
        sa.ForeignKeyConstraint(
            ["agent_run_id"], ["gold_agent_runs.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["research_job_id"], ["research_job.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "agent_run_id", "entry_order", name="uq_transcript_entry_run_order"
        ),
    )
    for column in ("agent_run_id", "research_job_id"):
        op.create_index(
            f"ix_gold_model_transcript_entries_{column}",
            "gold_model_transcript_entries",
            [column],
        )


def _create_review_tables() -> None:
    op.create_table(
        "gold_review_rounds",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("research_job_id", sa.UUID(), nullable=False),
        sa.Column("portfolio_manager_agent_run_id", sa.UUID(), nullable=False),
        sa.Column("round_order", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("round_order > 0", name="ck_review_round_order"),
        sa.ForeignKeyConstraint(
            ["portfolio_manager_agent_run_id"],
            ["gold_agent_runs.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["research_job_id"], ["research_job.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("portfolio_manager_agent_run_id"),
        sa.UniqueConstraint(
            "research_job_id", "round_order", name="uq_review_round_job_order"
        ),
    )
    op.create_index(
        "ix_gold_review_rounds_research_job_id",
        "gold_review_rounds",
        ["research_job_id"],
    )
    op.create_table(
        "gold_valuation_versions",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("research_job_id", sa.UUID(), nullable=False),
        sa.Column("agent_run_id", sa.UUID(), nullable=False),
        sa.Column("version_order", sa.Integer(), nullable=False),
        sa.Column(
            "submission", postgresql.JSONB(astext_type=sa.Text()), nullable=False
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("version_order > 0", name="ck_valuation_version_order"),
        sa.ForeignKeyConstraint(
            ["agent_run_id"], ["gold_agent_runs.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["research_job_id"], ["research_job.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("agent_run_id"),
        sa.UniqueConstraint(
            "research_job_id", "version_order", name="uq_valuation_version_job_order"
        ),
    )
    op.create_index(
        "ix_gold_valuation_versions_research_job_id",
        "gold_valuation_versions",
        ["research_job_id"],
    )
    op.create_table(
        "gold_critiques",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("review_round_id", sa.UUID(), nullable=False),
        sa.Column("critique_order", sa.Integer(), nullable=False),
        sa.Column("category", sa.String(), nullable=False),
        sa.Column("concern", sa.String(), nullable=False),
        sa.Column("requested_change", sa.String(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("critique_order > 0", name="ck_critique_order"),
        sa.ForeignKeyConstraint(
            ["review_round_id"], ["gold_review_rounds.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "review_round_id", "critique_order", name="uq_critique_review_order"
        ),
    )
    op.create_index(
        "ix_gold_critiques_review_round_id", "gold_critiques", ["review_round_id"]
    )
    op.create_table(
        "gold_critique_responses",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("critique_id", sa.UUID(), nullable=False),
        sa.Column("valuation_version_id", sa.UUID(), nullable=False),
        sa.Column("disposition", sa.String(length=30), nullable=False),
        sa.Column("explanation", sa.String(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["critique_id"], ["gold_critiques.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["valuation_version_id"],
            ["gold_valuation_versions.id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "critique_id", "valuation_version_id", name="uq_critique_response_version"
        ),
    )
    for column in ("critique_id", "valuation_version_id"):
        op.create_index(
            f"ix_gold_critique_responses_{column}",
            "gold_critique_responses",
            [column],
        )
