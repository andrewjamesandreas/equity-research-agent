"""Delete ResearchJobs that own retired assessment or memo data.

A ResearchJob owns retired data when its Question Assessment Batch is not pinned
to citation preset span_ids/v1, or its Research Memo run saved a retired writer:
memo-configuration/v1, a non-empty ``allowed_tools`` (the evidence-lookup
writer), no ``prompt_version``, or financial-memo/v1 through v6. Selection reads
the saved configuration snapshots. The whole job goes, with every row that
depends on it, because a partial delete would leave a job claiming completion
without its records. Assessment evaluation runs of a retired assessment
configuration go too.

Immutability guards reject these deletes, so the upgrade disables the user
triggers of the affected tables for its own transaction and deletes children
first. Foreign keys stay enforced, so an unhandled reference fails the upgrade.
Surviving rows that recorded a deleted row as their reuse source or evaluation
parent lose that pointer. Object storage is untouched: stored filing bytes
belong to shared SEC filing documents.

With the legacy rows gone, the failed-diagnostics check on question executions
is validated. Downgrade marks that check NOT VALID again; the deleted records
cannot be restored.

Revision ID: 15c41c762431
Revises: b3c213aa67af
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.engine import Connection

revision = "15c41c762431"
down_revision = "b3c213aa67af"
branch_labels = None
depends_on = None

_FAILED_DIAGNOSTICS = "ck_question_execution_failed_diagnostics"
_FAILED_DIAGNOSTICS_CHECK = (
    "status <> 'failed' OR (failure_snapshot IS NOT NULL AND completed_at IS NOT "
    "NULL AND started_at IS NOT NULL AND model_messages IS NULL AND "
    "proposal_snapshot IS NULL)"
)

# Tables whose immutability or retention triggers reject deleting owned rows.
_GUARDED_TABLES = (
    "gold_research_memo_runs",
    "gold_question_assessment_batches",
    "gold_question_assessment_sets",
    "gold_question_executions",
    "gold_question_assessments",
    "gold_question_cited_passages",
    "gold_question_evidence_findings",
    "gold_question_finding_passages",
    "financial_acquisitions",
    "financial_acquisition_checks",
    "financial_payload_selections",
    "financial_payload_selection_members",
    "financial_ttm_selections",
    "financial_unavailability",
    "gold_financial_analysis_sets",
    "bronze_provider_payloads",
    "bronze_ttm_snapshots",
    "bronze_peer_sets",
    "sec_evidence_packets",
    "sec_evidence_packet_queries",
    "sec_evidence_packet_citations",
)

_SELECT_RETIRED_JOBS = """
CREATE TEMPORARY TABLE retired_research_jobs ON COMMIT DROP AS
SELECT research_job_id AS id FROM gold_question_assessment_batches
WHERE configuration_snapshot->'citation'->>'preset' IS DISTINCT FROM 'span_ids/v1'
UNION
SELECT research_job_id FROM gold_research_memo_runs
WHERE configuration_snapshot->>'configuration_version' = 'memo-configuration/v1'
    OR jsonb_array_length(
        COALESCE(configuration_snapshot->'allowed_tools', '[]'::jsonb)
    ) > 0
    OR configuration_snapshot->>'prompt_version' IS NULL
    OR configuration_snapshot->>'prompt_version' ~ '^financial-memo/v[1-6]$'
"""

_RETIRED = "SELECT id FROM retired_research_jobs"
_RETIRED_MEMO_RUNS = (
    f"SELECT id FROM gold_research_memo_runs WHERE research_job_id IN ({_RETIRED})"
)
_RETIRED_EVALUATION_RUNS = """
SELECT id FROM assessment_evaluation_runs
WHERE snapshot->'assessment_configuration'->'citation'->>'preset'
    IS DISTINCT FROM 'span_ids/v1'
"""


def _owned_by_retired_jobs(table: str) -> str:
    return f"DELETE FROM {table} WHERE research_job_id IN ({_RETIRED})"


def _detach_reuse_source(table: str, column: str) -> str:
    """Clear every pointer to a retired row that another row was copied from."""
    return (
        f"UPDATE {table} SET {column} = NULL WHERE {column} IN "
        f"(SELECT id FROM {table} WHERE research_job_id IN ({_RETIRED}))"
    )


# Children first. Cascades remove the rest: memo attempts with their runs;
# sets, executions, assessments and citations with their batches; packet
# queries and citations with their packets; retrieval scopes and processing
# jobs with the ResearchJob.
_DELETE_RETIRED_JOBS = (
    "DELETE FROM memo_evaluation_reviews WHERE (attempt_id, draft_digest) IN "
    "(SELECT id, draft_digest FROM memo_evaluation_attempts "
    f"WHERE source_run_id IN ({_RETIRED_MEMO_RUNS}))",
    f"DELETE FROM memo_evaluation_attempts WHERE source_run_id IN ({_RETIRED_MEMO_RUNS})",
    _owned_by_retired_jobs("gold_research_memo_interruptions"),
    _owned_by_retired_jobs("gold_research_memo_runs"),
    _owned_by_retired_jobs("gold_question_assessment_batches"),
    _owned_by_retired_jobs("financial_payload_selection_members"),
    _owned_by_retired_jobs("financial_payload_selections"),
    _owned_by_retired_jobs("financial_ttm_selections"),
    _detach_reuse_source("financial_acquisition_checks", "source_check_id"),
    _owned_by_retired_jobs("financial_acquisition_checks"),
    _owned_by_retired_jobs("financial_unavailability"),
    _owned_by_retired_jobs("gold_financial_analysis_sets"),
    _owned_by_retired_jobs("financial_acquisitions"),
    _owned_by_retired_jobs("silver_ttm_snapshots"),
    _detach_reuse_source("bronze_provider_payloads", "source_provider_payload_id"),
    _detach_reuse_source("bronze_ttm_snapshots", "source_ttm_snapshot_id"),
    _detach_reuse_source("bronze_peer_sets", "source_peer_set_id"),
    _owned_by_retired_jobs("bronze_provider_payloads"),
    _owned_by_retired_jobs("bronze_ttm_snapshots"),
    _owned_by_retired_jobs("bronze_peer_sets"),
    _owned_by_retired_jobs("silver_balance_sheets"),
    _owned_by_retired_jobs("silver_cash_flow_statements"),
    _owned_by_retired_jobs("silver_economic"),
    _owned_by_retired_jobs("silver_income_statements"),
    _owned_by_retired_jobs("silver_key_metrics"),
    _owned_by_retired_jobs("silver_market_data"),
    _owned_by_retired_jobs("manifest"),
    _owned_by_retired_jobs("research_allowance_events"),
    _owned_by_retired_jobs("sec_evidence_packets"),
    f"DELETE FROM research_job WHERE id IN ({_RETIRED})",
)

_DELETE_RETIRED_EVALUATION_RUNS = (
    "UPDATE assessment_evaluation_runs SET parent_run_id = NULL "
    f"WHERE parent_run_id IN ({_RETIRED_EVALUATION_RUNS})",
    "UPDATE assessment_evaluation_runs SET comparison_run_id = NULL "
    f"WHERE comparison_run_id IN ({_RETIRED_EVALUATION_RUNS})",
    f"DELETE FROM assessment_evaluation_runs WHERE id IN ({_RETIRED_EVALUATION_RUNS})",
)


def delete_retired_research_data(connection: Connection) -> None:
    """Delete retired jobs and evaluation runs in the caller's transaction."""
    connection.execute(sa.text(_SELECT_RETIRED_JOBS))
    _set_guards(connection, "DISABLE")
    for statement in _DELETE_RETIRED_JOBS + _DELETE_RETIRED_EVALUATION_RUNS:
        connection.execute(sa.text(statement))
    _set_guards(connection, "ENABLE")
    connection.execute(sa.text("DROP TABLE retired_research_jobs"))


def _set_guards(connection: Connection, action: str) -> None:
    for table in _GUARDED_TABLES:
        connection.execute(sa.text(f"ALTER TABLE {table} {action} TRIGGER USER"))


def upgrade() -> None:
    """Delete retired data, then validate the check its legacy rows blocked."""
    delete_retired_research_data(op.get_bind())
    op.execute(
        f"ALTER TABLE gold_question_executions VALIDATE CONSTRAINT {_FAILED_DIAGNOSTICS}"
    )


def downgrade() -> None:
    """Restore the NOT VALID check; deleted records are not restored."""
    op.drop_constraint(_FAILED_DIAGNOSTICS, "gold_question_executions", type_="check")
    op.create_check_constraint(
        _FAILED_DIAGNOSTICS,
        "gold_question_executions",
        _FAILED_DIAGNOSTICS_CHECK,
        postgresql_not_valid=True,
    )
