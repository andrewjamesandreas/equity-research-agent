"""Add persistent browser sessions and credential revocation.

Revision ID: f8a0b2c4d6e1
Revises: e7f9a1b3c5d0
"""

from alembic import op
import sqlalchemy as sa

revision = "f8a0b2c4d6e1"
down_revision = "e7f9a1b3c5d0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "user",
        sa.Column(
            "credential_version", sa.Integer(), nullable=False, server_default="0"
        ),
    )
    op.create_table(
        "browser_sessions",
        sa.Column("token_digest", sa.String(64), primary_key=True),
        sa.Column(
            "user_id",
            sa.UUID(),
            sa.ForeignKey("user.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("credential_version", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index("ix_browser_sessions_user_id", "browser_sessions", ["user_id"])
    op.create_index(
        "ix_browser_sessions_expires_at", "browser_sessions", ["expires_at"]
    )


def downgrade() -> None:
    # Reapplying this migration must not restore version-zero JWTs which an
    # operator already revoked. Retain that security state on ordinary rollback.
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM "user" WHERE credential_version <> 0) THEN
            RAISE EXCEPTION 'Cannot discard retained credential revocation state';
        END IF;
    END $$""")
    op.drop_table("browser_sessions")
    op.drop_column("user", "credential_version")
