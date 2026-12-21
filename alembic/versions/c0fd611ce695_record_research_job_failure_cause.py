"""Record why each ResearchJob failed on the job itself.

Revision ID: c0fd611ce695
Revises: b7d2e4f6a8c1
"""

from alembic import op
import sqlalchemy as sa

revision = "c0fd611ce695"
down_revision = "b7d2e4f6a8c1"
branch_labels = None
depends_on = None

_CAUSES = (
    "unsupported_legacy_job",
    "dispatch_failed",
    "sec_unavailable",
    "sec_filing_unsearchable",
    "sec_preparation_failed",
    "worker_stopped",
    "preparation_failed",
    "retired_research_format",
    "memo_failed",
)

_WORKER_STOPPED_DETAIL = (
    "The worker preparing SEC evidence stopped before it finished. "
    "Start a new research job."
)
"""The SEC job detail an operator saved before causes were recorded."""

# Each statement fills only jobs still without a cause, in the order the
# previous message reconstruction preferred: the SEC filing, then a worker
# stopped by an operator, then a retired memo writer.
BACKFILL_STATEMENTS = (
    """
    UPDATE research_job AS job
    SET failure_cause = CASE
            WHEN sec.unsearchable_cause = 'sec_unavailable' THEN 'sec_unavailable'
            ELSE 'sec_filing_unsearchable'
        END,
        failure_detail = 'Recorded from the SEC job when failure causes were added: '
            || left(coalesce(sec.failure_detail, 'no SEC job detail'), 1900)
    FROM sec_filing_processing_jobs AS sec
    WHERE job.status = 'failed'
      AND job.failure_cause IS NULL
      AND sec.id = job.sec_filing_processing_job_id
      AND sec.research_job_id = job.id
      AND sec.user_id = job.user_id
      AND sec.unsearchable_accession ~ '^[0-9]{10}-[0-9]{2}-[0-9]{6}$'
    """,
    f"""
    UPDATE research_job AS job
    SET failure_cause = 'worker_stopped',
        failure_detail = 'Recorded from the SEC job when failure causes were added: '
            || sec.failure_detail
    FROM sec_filing_processing_jobs AS sec
    WHERE job.status = 'failed'
      AND job.failure_cause IS NULL
      AND sec.id = job.sec_filing_processing_job_id
      AND sec.research_job_id = job.id
      AND sec.user_id = job.user_id
      AND sec.unsearchable_accession IS NULL
      AND sec.failure_detail = '{_WORKER_STOPPED_DETAIL}'
    """,
    """
    UPDATE research_job AS job
    SET failure_cause = 'retired_research_format',
        failure_detail = 'Recorded from the saved memo run or assessment batch '
            'when failure causes were added: the memo needs a retired writer'
    WHERE job.status = 'failed'
      AND job.failure_cause IS NULL
      AND job.workflow_version = 'financial_memo/v2'
      AND (
        EXISTS (
            SELECT 1 FROM gold_research_memo_runs AS run
            WHERE run.research_job_id = job.id
              AND (
                run.configuration_snapshot->>'configuration_version'
                    <> 'memo-configuration/v2'
                OR jsonb_array_length(run.configuration_snapshot->'allowed_tools') > 0
              )
        )
        OR (
            NOT EXISTS (
                SELECT 1 FROM gold_research_memo_runs AS run
                WHERE run.research_job_id = job.id
            )
            AND EXISTS (
                SELECT 1
                FROM gold_question_assessment_sets AS assessment_set
                JOIN gold_question_assessment_batches AS batch
                  ON batch.id = assessment_set.batch_id
                WHERE batch.research_job_id = job.id
                  AND batch.configuration_snapshot->'citation'->>'preset'
                      IS DISTINCT FROM 'span_ids/v1'
            )
        )
      )
    """,
)
"""Recover the causes the API previously rebuilt from SEC and memo evidence.

Other failed jobs keep a null cause and the generic failure message.
"""


def backfill_failure_causes() -> None:
    """Save the cause of earlier failures whose message came from saved evidence."""
    for statement in BACKFILL_STATEMENTS:
        op.execute(statement)


def upgrade() -> None:
    op.add_column(
        "research_job", sa.Column("failure_cause", sa.String(40), nullable=True)
    )
    op.add_column(
        "research_job", sa.Column("failure_detail", sa.String(2000), nullable=True)
    )
    op.create_check_constraint(
        "ck_research_job_failure_cause",
        "research_job",
        "failure_cause IN (" + ", ".join(f"'{cause}'" for cause in _CAUSES) + ")",
    )
    op.create_check_constraint(
        "ck_research_job_failure_record",
        "research_job",
        "(failure_cause IS NULL) = (failure_detail IS NULL) "
        "AND (failure_cause IS NULL OR status = 'failed')",
    )
    backfill_failure_causes()


def downgrade() -> None:
    op.drop_constraint("ck_research_job_failure_record", "research_job", type_="check")
    op.drop_constraint("ck_research_job_failure_cause", "research_job", type_="check")
    op.drop_column("research_job", "failure_detail")
    op.drop_column("research_job", "failure_cause")
