"""Expose retrieval mode and participating search methods on existing runs.

Revision ID: d5a7c9e1f3b6
Revises: 4b8c2d6e9f10
"""

from alembic import op
import sqlalchemy as sa

revision = "d5a7c9e1f3b6"
down_revision = "4b8c2d6e9f10"
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    runs = sa.table(
        "sec_retrieval_evaluation_runs",
        sa.column("id", sa.Uuid()),
        sa.column("policy_identities", sa.JSON()),
    )
    for run_id, policies in connection.execute(
        sa.select(runs.c.id, runs.c.policy_identities)
    ).all():
        if not isinstance(policies.get("retrieval"), dict):
            continue
        keyword = policies.get("keyword")
        keyword_enabled = bool(keyword and keyword.get("enabled", True))
        enriched = {
            **policies,
            "retrieval": {
                **policies["retrieval"],
                "mode": "hybrid" if keyword_enabled else "semantic",
                "search_methods": (
                    ["semantic", "keyword"] if keyword_enabled else ["semantic"]
                ),
            },
        }
        connection.execute(
            sa.update(runs)
            .where(runs.c.id == run_id)
            .values(policy_identities=enriched)
        )


def downgrade() -> None:
    connection = op.get_bind()
    runs = sa.table(
        "sec_retrieval_evaluation_runs",
        sa.column("id", sa.Uuid()),
        sa.column("policy_identities", sa.JSON()),
    )
    for run_id, policies in connection.execute(
        sa.select(runs.c.id, runs.c.policy_identities)
    ).all():
        if not isinstance(policies.get("retrieval"), dict):
            continue
        restored = {
            **policies,
            "retrieval": {
                key: value
                for key, value in policies["retrieval"].items()
                if key not in {"mode", "search_methods"}
            },
        }
        connection.execute(
            sa.update(runs)
            .where(runs.c.id == run_id)
            .values(policy_identities=restored)
        )
