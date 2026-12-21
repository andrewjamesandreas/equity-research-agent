"""Account for accepted jobs and retain owned submission identities.

Revision ID: a9b1c3d5e7f2
Revises: f8a0b2c4d6e1
"""

from alembic import op
import sqlalchemy as sa

revision = "a9b1c3d5e7f2"
down_revision = "f8a0b2c4d6e1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "trial_user_usage",
        sa.Column("runs_consumed", sa.Integer(), nullable=False, server_default="0"),
    )
    # Legacy counters were unused. Count durable jobs instead of assigning new
    # semantics to reserved/completed/failed counters or granting free retries.
    op.execute("""
        UPDATE trial_user_usage AS quota SET runs_consumed = (
            SELECT count(*) FROM research_job AS job WHERE job.user_id = quota.user_id
        )
    """)
    op.add_column("research_job", sa.Column("submission_id", sa.UUID(), nullable=True))
    op.add_column(
        "research_job", sa.Column("submission_digest", sa.String(64), nullable=True)
    )
    op.create_unique_constraint(
        "uq_research_job_owned_submission", "research_job", ["user_id", "submission_id"]
    )
    op.create_check_constraint(
        "ck_research_job_submission_identity",
        "research_job",
        "(submission_id IS NULL) = (submission_digest IS NULL)",
    )
    op.create_table(
        "research_allowance_events",
        sa.Column("id", sa.UUID(), primary_key=True),
        sa.Column("user_id", sa.UUID(), sa.ForeignKey("user.id"), nullable=False),
        sa.Column(
            "research_job_id", sa.UUID(), sa.ForeignKey("research_job.id"), unique=True
        ),
        sa.Column("delta", sa.Integer(), nullable=False),
        sa.Column("reason", sa.String(500), nullable=False),
        sa.Column("operator", sa.String(100), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint("delta != 0", name="ck_allowance_event_nonzero"),
        sa.CheckConstraint(
            "(research_job_id IS NULL) OR delta = -1", name="ck_allowance_event_charge"
        ),
    )
    op.create_index(
        "ix_research_allowance_events_user_id", "research_allowance_events", ["user_id"]
    )
    op.execute("""
        INSERT INTO research_allowance_events (id, user_id, research_job_id, delta, reason, operator)
        SELECT gen_random_uuid(), job.user_id, job.id, -1,
               'Historical ResearchJob at allowance migration', 'migration'
        FROM research_job AS job JOIN trial_user_usage AS quota ON quota.user_id = job.user_id
    """)


def downgrade() -> None:
    # Dropping accepted identities would make a previously charged replay look
    # new. Refuse until an operator explicitly archives the accounting history.
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM research_allowance_events WHERE research_job_id IS NULL OR operator != 'migration') THEN
            RAISE EXCEPTION 'Cannot discard retained research allowance accounting';
          END IF;
        END $$
    """)
    op.drop_table("research_allowance_events")
    op.drop_constraint(
        "ck_research_job_submission_identity", "research_job", type_="check"
    )
    op.drop_constraint(
        "uq_research_job_owned_submission", "research_job", type_="unique"
    )
    op.drop_column("research_job", "submission_digest")
    op.drop_column("research_job", "submission_id")
    op.drop_column("trial_user_usage", "runs_consumed")
