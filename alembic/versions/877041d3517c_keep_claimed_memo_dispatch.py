"""Retain a recovery token after its queue reservation reaches the writer."""

from alembic import op

revision = "877041d3517c"
down_revision = "630e92a1cd58"
branch_labels = None
depends_on = None

_TABLE = "gold_research_memo_interruptions"
_CONSTRAINT = "ck_memo_interruption_dispatch"


def upgrade() -> None:
    """Allow a claimed delivery to retain a token without a queue deadline."""
    op.drop_constraint(_CONSTRAINT, _TABLE, type_="check")
    op.create_check_constraint(
        _CONSTRAINT, _TABLE, "dispatch_expires_at IS NULL OR dispatch_token IS NOT NULL"
    )


def downgrade() -> None:
    """Restore the previous queue deadline shape without discarding delivery tokens."""
    op.execute(
        "UPDATE gold_research_memo_interruptions SET dispatch_expires_at = CURRENT_TIMESTAMP "
        "WHERE dispatch_token IS NOT NULL AND dispatch_expires_at IS NULL"
    )
    op.drop_constraint(_CONSTRAINT, _TABLE, type_="check")
    op.create_check_constraint(
        _CONSTRAINT, _TABLE, "(dispatch_token IS NULL) = (dispatch_expires_at IS NULL)"
    )
