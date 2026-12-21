"""Accept the v27 SEC parser for its own chunking policy."""

from alembic import op

revision = "7a18e405cf92"
down_revision = "cfa317870a96"
branch_labels = None
depends_on = None

# Frozen copy of the SQL this revision applied. Do not edit or import live code.

RESTORE_V26_PARSER_GUARD = """
CREATE OR REPLACE FUNCTION guard_sec_parser_publication() RETURNS trigger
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

V27_PARSER_GUARD = """
CREATE OR REPLACE FUNCTION guard_sec_parser_publication() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.chunker_policy_id <> 'sec_document'
        OR NEW.chunker_policy_version !~ '^v[0-9]+$'
        OR NEW.chunker_policy_version ~ '^v([1-9]|1[0-9]|2[0-5])$'
    THEN
        RETURN NEW;
    END IF;
    IF NEW.parser_version IS NULL
        OR (NEW.chunker_policy_version, NEW.parser_version) NOT IN (('v26', 'linked-quarterly/v26'), ('v27', 'current-report-layout/v27'))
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


def upgrade() -> None:
    op.execute(V27_PARSER_GUARD)


def downgrade() -> None:
    op.execute(RESTORE_V26_PARSER_GUARD)
