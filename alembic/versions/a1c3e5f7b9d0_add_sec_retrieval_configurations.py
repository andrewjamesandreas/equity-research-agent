"""Register immutable, scoped SEC retrieval configuration snapshots.

Revision ID: a1c3e5f7b9d0
Revises: d5a7c9e1f3b6
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "a1c3e5f7b9d0"
down_revision = "d5a7c9e1f3b6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "sec_retrieval_configurations",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column("configuration_id", sa.String(), nullable=False),
        sa.Column("version", sa.String(), nullable=False),
        sa.Column("execution_settings", postgresql.JSONB(), nullable=False),
        sa.Column("execution_digest", sa.String(64), nullable=False),
        sa.Column("scope", sa.String(), nullable=False),
        sa.Column("owner_user_id", sa.Uuid(), nullable=True),
        sa.Column("provenance", postgresql.JSONB(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["owner_user_id"], ["user.id"], ondelete="RESTRICT"),
        sa.CheckConstraint(
            "(scope = 'application_default' AND owner_user_id IS NULL) OR "
            "(scope = 'user_private' AND owner_user_id IS NOT NULL)",
            name="ck_sec_retrieval_configuration_scope",
        ),
        sa.CheckConstraint(
            "execution_digest ~ '^[0-9a-f]{64}$'",
            name="ck_sec_retrieval_configuration_digest",
        ),
        sa.CheckConstraint(
            "length(btrim(configuration_id)) > 0 AND length(btrim(version)) > 0",
            name="ck_sec_retrieval_configuration_identity",
        ),
        sa.UniqueConstraint(
            "scope",
            "owner_user_id",
            "configuration_id",
            "version",
            "provenance",
            name="uq_sec_retrieval_configuration_record",
            postgresql_nulls_not_distinct=True,
        ),
    )
    # Keep migration DDL frozen independently of the runtime metadata hooks.
    op.execute("""
        CREATE FUNCTION reject_sec_retrieval_configuration_update() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'SEC retrieval configurations are immutable'
                USING ERRCODE = '23514';
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER sec_retrieval_configuration_immutable
        BEFORE UPDATE ON sec_retrieval_configurations
        FOR EACH ROW EXECUTE FUNCTION reject_sec_retrieval_configuration_update()
    """)


def downgrade() -> None:
    op.drop_table("sec_retrieval_configurations")
    op.execute("DROP FUNCTION reject_sec_retrieval_configuration_update()")
