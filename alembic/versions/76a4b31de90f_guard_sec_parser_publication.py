"""Pin worker parser claims and guard publication of versioned filing chunks."""

import sqlalchemy as sa
from alembic import op

revision = "76a4b31de90f"
down_revision = "bc37257ef431"
branch_labels = None
depends_on = None

# Frozen copy of the SQL this revision applied. Do not edit or import live code.

CREATE_PARSER_GUARD = """
CREATE FUNCTION guard_sec_parser_publication() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.chunker_policy_id <> 'sec_document'
        OR NEW.chunker_policy_version !~ '^v[0-9]+$'
        OR NEW.chunker_policy_version ~ '^v([1-9]|1[0-9]|2[0-5])$'
    THEN
        RETURN NEW;
    END IF;
    IF NEW.parser_version IS NULL
        OR (NEW.chunker_policy_version, NEW.parser_version) NOT IN (('v26', 'linked-quarterly/v26'))
        OR NEW.parser_attempt IS DISTINCT FROM NEW.attempt_count
    THEN
        RAISE EXCEPTION 'SEC parser does not satisfy publication policy for this attempt'
            USING ERRCODE = '23514';
    END IF;
    IF coalesce(NEW.chunk_count, 0) < 1 OR NEW.chunk_count <> (
        SELECT count(*) FROM regulatory_filing_chunks WHERE chunking_operation_id = NEW.id
    ) THEN
        RAISE EXCEPTION 'SEC publication requires a complete nonempty chunk set'
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$
"""

CREATE_PARSER_GUARD_TRIGGER = """
CREATE TRIGGER sec_parser_publication_guard
BEFORE INSERT OR UPDATE OF status ON regulatory_filing_chunking_operations
FOR EACH ROW WHEN (NEW.status = 'completed') EXECUTE FUNCTION guard_sec_parser_publication()
"""

DROP_PARSER_GUARD = "DROP FUNCTION IF EXISTS guard_sec_parser_publication()"

_CLAIMS = (
    ("research_job", "ck_research_job_parser_claim"),
    ("sec_filing_processing_jobs", "ck_sec_processing_job_parser_claim"),
)


def upgrade() -> None:
    for table, constraint in _CLAIMS:
        op.add_column(table, sa.Column("required_parser_version", sa.String(80)))
        op.add_column(table, sa.Column("worker_parser_version", sa.String(80)))
        op.create_check_constraint(
            constraint,
            table,
            "status <> 'running' OR required_parser_version IS NULL OR "
            "worker_parser_version IS NOT DISTINCT FROM required_parser_version",
        )
    op.execute(CREATE_PARSER_GUARD)
    op.execute(CREATE_PARSER_GUARD_TRIGGER)


def downgrade() -> None:
    op.execute(
        "DROP TRIGGER sec_parser_publication_guard ON regulatory_filing_chunking_operations"
    )
    op.execute(DROP_PARSER_GUARD)
    for table, constraint in reversed(_CLAIMS):
        op.drop_constraint(constraint, table, type_="check")
        op.drop_column(table, "worker_parser_version")
        op.drop_column(table, "required_parser_version")
