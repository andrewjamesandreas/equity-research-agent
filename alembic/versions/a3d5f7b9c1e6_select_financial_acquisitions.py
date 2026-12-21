"""Pin owned financial acquisition policies and retry-safe category selections.

Revision ID: a3d5f7b9c1e6
Revises: f7b9d1e3a5c7
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "a3d5f7b9c1e6"
down_revision = "f7b9d1e3a5c7"
branch_labels = None
depends_on = None

# Frozen copy of the SQL this revision applied. Do not edit or import live code.

CREATE_SELECTION_GUARD = """
CREATE OR REPLACE FUNCTION guard_financial_acquisition_selection()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF NEW IS NOT DISTINCT FROM OLD THEN RETURN NEW; END IF;
        IF TG_TABLE_NAME = 'financial_acquisitions' THEN
            IF (to_jsonb(NEW) - ARRAY['peer_set_id', 'peer_set_failure']) =
               (to_jsonb(OLD) - ARRAY['peer_set_id', 'peer_set_failure'])
               AND OLD.peer_set_id IS NULL AND OLD.peer_set_failure IS NULL THEN RETURN NEW; END IF;
        ELSIF TG_TABLE_NAME = 'financial_ttm_selections' THEN
            IF (to_jsonb(NEW) - 'bronze_snapshot_id') = (to_jsonb(OLD) - 'bronze_snapshot_id')
               AND OLD.bronze_snapshot_id IS NULL THEN RETURN NEW; END IF;
        END IF;
    END IF;
    RAISE EXCEPTION 'Financial acquisition selections are immutable'
        USING ERRCODE = '23514';
END;
$$
"""

CREATE_SOURCE_GUARD = """
CREATE OR REPLACE FUNCTION retain_selected_financial_source()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE retained boolean;
BEGIN
    IF TG_OP = 'UPDATE' AND NEW IS NOT DISTINCT FROM OLD THEN RETURN NEW; END IF;
    IF TG_TABLE_NAME = 'bronze_provider_payloads' THEN
        SELECT EXISTS(SELECT 1 FROM financial_payload_selection_members
                      WHERE payload_id = OLD.id) INTO retained;
    ELSIF TG_TABLE_NAME = 'bronze_peer_sets' THEN
        SELECT EXISTS(SELECT 1 FROM financial_acquisitions
                      WHERE peer_set_id = OLD.id) INTO retained;
    ELSE
        SELECT EXISTS(SELECT 1 FROM financial_ttm_selections
                      WHERE bronze_snapshot_id = OLD.id) INTO retained;
    END IF;
    IF retained THEN
        RAISE EXCEPTION 'Selected financial evidence is immutable'
            USING ERRCODE = '23514';
    END IF;
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
END;
$$
"""

CREATE_MEMBER_GUARD = """
CREATE OR REPLACE FUNCTION check_financial_payload_selection_count()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE selected_id uuid; expected integer; actual integer;
BEGIN
    IF TG_TABLE_NAME = 'financial_payload_selections' THEN
        selected_id := NEW.id;
    ELSE
        selected_id := NEW.selection_id;
    END IF;
    SELECT payload_count INTO expected FROM financial_payload_selections
        WHERE id = selected_id;
    SELECT count(*) INTO actual FROM financial_payload_selection_members
        WHERE selection_id = selected_id;
    IF actual IS DISTINCT FROM expected THEN
        RAISE EXCEPTION 'Financial payload selection membership is incomplete or changed'
            USING ERRCODE = '23514';
    END IF;
    RETURN NULL;
END;
$$
"""

SELECTION_TABLES = (
    "financial_acquisitions",
    "financial_payload_selections",
    "financial_payload_selection_members",
    "financial_ttm_selections",
)

SOURCE_TABLES = (
    "bronze_provider_payloads",
    "bronze_peer_sets",
    "bronze_ttm_snapshots",
)

MEMBER_TABLES = (
    "financial_payload_selections",
    "financial_payload_selection_members",
)


def create_guards() -> tuple[str, ...]:
    """Install after all selected and source tables exist in the current schema."""
    return (
        CREATE_SELECTION_GUARD,
        CREATE_SOURCE_GUARD,
        CREATE_MEMBER_GUARD,
        *(
            f"CREATE TRIGGER {table}_immutable BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION guard_financial_acquisition_selection()"
            for table in SELECTION_TABLES
        ),
        *(
            f"CREATE TRIGGER {table}_financial_retention BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION retain_selected_financial_source()"
            for table in SOURCE_TABLES
        ),
        *(
            f"CREATE CONSTRAINT TRIGGER {table}_complete AFTER INSERT ON {table} "
            "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW "
            "EXECUTE FUNCTION check_financial_payload_selection_count()"
            for table in MEMBER_TABLES
        ),
    )


def drop_guards() -> tuple[str, ...]:
    """Remove triggers before their tables and foreign keys during downgrade."""
    return (
        *(f"DROP TRIGGER {table}_complete ON {table}" for table in MEMBER_TABLES),
        *(
            f"DROP TRIGGER {table}_financial_retention ON {table}"
            for table in SOURCE_TABLES
        ),
        *(f"DROP TRIGGER {table}_immutable ON {table}" for table in SELECTION_TABLES),
        "DROP FUNCTION check_financial_payload_selection_count()",
        "DROP FUNCTION retain_selected_financial_source()",
        "DROP FUNCTION guard_financial_acquisition_selection()",
    )


def _created_at() -> sa.Column:
    return sa.Column(
        "created_at",
        sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.func.now(),
    )


def upgrade() -> None:
    """Add empty selection storage without changing existing jobs or evidence."""
    op.create_unique_constraint(
        "uq_bronze_provider_payload_job",
        "bronze_provider_payloads",
        ["id", "research_job_id"],
    )
    op.create_unique_constraint(
        "uq_bronze_peer_set_job", "bronze_peer_sets", ["id", "research_job_id"]
    )
    op.create_table(
        "financial_acquisitions",
        sa.Column(
            "research_job_id",
            sa.UUID(),
            sa.ForeignKey("research_job.id"),
            primary_key=True,
        ),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("policy", postgresql.JSONB(), nullable=False),
        sa.Column("peer_set_id", sa.Integer(), nullable=True),
        sa.Column(
            "peer_set_failure", postgresql.JSONB(none_as_null=True), nullable=True
        ),
        _created_at(),
        sa.UniqueConstraint("id", name="uq_financial_acquisition_id"),
        sa.CheckConstraint(
            "peer_set_id IS NULL OR peer_set_failure IS NULL",
            name="ck_financial_peer_outcome",
        ),
        sa.ForeignKeyConstraint(
            ["peer_set_id", "research_job_id"],
            ["bronze_peer_sets.id", "bronze_peer_sets.research_job_id"],
            name="fk_financial_acquisition_owned_peers",
        ),
    )
    op.create_table(
        "financial_payload_selections",
        sa.Column("id", sa.UUID(), primary_key=True),
        sa.Column(
            "research_job_id",
            sa.UUID(),
            sa.ForeignKey("financial_acquisitions.research_job_id"),
            nullable=False,
        ),
        sa.Column("category", sa.String(), nullable=False),
        sa.Column("payload_count", sa.Integer(), nullable=False),
        _created_at(),
        sa.UniqueConstraint(
            "research_job_id", "category", name="uq_financial_payload_category"
        ),
        sa.UniqueConstraint(
            "id", "research_job_id", name="uq_financial_payload_selection_job"
        ),
        sa.CheckConstraint(
            "category IN ('statement_history', 'quote')",
            name="ck_financial_payload_category",
        ),
        sa.CheckConstraint(
            "payload_count > 0 AND (category != 'quote' OR payload_count = 1)",
            name="ck_financial_payload_count",
        ),
    )
    op.create_table(
        "financial_ttm_selections",
        sa.Column("id", sa.UUID(), primary_key=True),
        sa.Column(
            "research_job_id",
            sa.UUID(),
            sa.ForeignKey("financial_acquisitions.research_job_id"),
            nullable=False,
        ),
        sa.Column("symbol", sa.String(32), nullable=False),
        sa.Column("bronze_snapshot_id", sa.Integer(), nullable=True),
        _created_at(),
        sa.UniqueConstraint(
            "research_job_id", "symbol", name="uq_financial_ttm_company"
        ),
        sa.ForeignKeyConstraint(
            ["bronze_snapshot_id", "research_job_id"],
            ["bronze_ttm_snapshots.id", "bronze_ttm_snapshots.research_job_id"],
            name="fk_financial_ttm_owned_bronze",
        ),
    )
    op.create_table(
        "financial_payload_selection_members",
        sa.Column("selection_id", sa.UUID(), primary_key=True),
        sa.Column("research_job_id", sa.UUID(), nullable=False),
        sa.Column("payload_id", sa.Integer(), primary_key=True),
        sa.ForeignKeyConstraint(
            ["selection_id", "research_job_id"],
            [
                "financial_payload_selections.id",
                "financial_payload_selections.research_job_id",
            ],
            name="fk_financial_payload_member_selection",
        ),
        sa.ForeignKeyConstraint(
            ["payload_id", "research_job_id"],
            ["bronze_provider_payloads.id", "bronze_provider_payloads.research_job_id"],
            name="fk_financial_payload_member_owned_bronze",
        ),
    )
    for statement in create_guards():
        op.execute(statement)


def downgrade() -> None:
    """Remove selection storage while retaining jobs and their source evidence."""
    for statement in drop_guards():
        op.execute(statement)
    for table in (
        "financial_payload_selection_members",
        "financial_ttm_selections",
        "financial_payload_selections",
        "financial_acquisitions",
    ):
        op.drop_table(table)
    op.drop_constraint("uq_bronze_peer_set_job", "bronze_peer_sets", type_="unique")
    op.drop_constraint(
        "uq_bronze_provider_payload_job", "bronze_provider_payloads", type_="unique"
    )
