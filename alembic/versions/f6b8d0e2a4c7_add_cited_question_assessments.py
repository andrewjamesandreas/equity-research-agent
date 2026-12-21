"""Persist cited findings, passages and successful question proposal audits.

Revision ID: f6b8d0e2a4c7
Revises: e5a7c9d1f3b6
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "f6b8d0e2a4c7"
down_revision = "e5a7c9d1f3b6"
branch_labels = None
depends_on = None

# Frozen copy of the SQL this revision applied. Do not edit or import live code.

CREATE_PUBLICATION_FUNCTION = """
CREATE FUNCTION validate_cited_question_publication() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    batch record;
    execution record;
    assessment record;
    expected jsonb;
    passage jsonb;
    source jsonb;
    chunk_text text;
BEGIN
    IF TG_TABLE_NAME = 'gold_question_assessment_batches' THEN
        SELECT j.user_id, j.ticker, p.question_set_snapshot INTO assessment
            FROM research_job j JOIN sec_evidence_packets p ON p.research_job_id = j.id
            WHERE j.id = NEW.research_job_id AND p.id = NEW.packet_id;
        expected := jsonb_build_object(
            'research_job_id', NEW.research_job_id, 'owner_user_id', assessment.user_id,
            'ticker', assessment.ticker, 'packet_id', NEW.packet_id,
            'assessment_batch_id', NEW.id, 'question_execution_id', NULL, 'attempt_id', NULL);
        IF assessment.user_id IS NULL OR NEW.run_context IS DISTINCT FROM expected
           OR NEW.question_set_snapshot IS DISTINCT FROM assessment.question_set_snapshot
        THEN
            RAISE EXCEPTION 'Assessment batch differs from its owned packet or job context' USING ERRCODE = '23514';
        END IF;
    ELSIF TG_TABLE_NAME = 'gold_question_executions' THEN
        SELECT * INTO batch FROM gold_question_assessment_batches WHERE id = NEW.batch_id;
        IF batch.id IS NULL
           OR NOT EXISTS (SELECT 1 FROM jsonb_array_elements(batch.question_set_snapshot->'questions') q
                          WHERE q = NEW.input_snapshot->'question' AND q->>'question_id' = NEW.question_id)
           OR NEW.input_snapshot->'context' IS DISTINCT FROM
                (batch.run_context || jsonb_build_object('assessment_batch_id', NULL))
           OR NEW.run_context IS DISTINCT FROM
                (batch.run_context || jsonb_build_object('question_execution_id', NEW.id, 'attempt_id', NEW.attempt_id))
           OR NEW.input_snapshot->>'question_set_digest' IS DISTINCT FROM batch.question_set_digest
           OR NEW.completed_at < NEW.started_at
           OR NEW.origin NOT IN ('model', 'deterministic_empty_evidence')
           OR (NEW.status = 'completed' AND NEW.origin = 'model' AND (NEW.proposal_snapshot IS NULL OR NEW.model_messages IS NULL
               OR jsonb_typeof(NEW.model_messages) <> 'array' OR jsonb_array_length(NEW.model_messages) = 0))
           OR (NEW.origin = 'deterministic_empty_evidence' AND
               (NEW.proposal_snapshot IS NOT NULL OR NEW.input_snapshot->'evidence' IS DISTINCT FROM '[]'::jsonb))
        THEN
            RAISE EXCEPTION 'Question execution differs from its pinned input or successful audit' USING ERRCODE = '23514';
        END IF;
    ELSIF TG_TABLE_NAME = 'gold_question_assessments' THEN
        SELECT * INTO execution FROM gold_question_executions WHERE id = NEW.execution_id;
        IF execution.origin = 'model' THEN
            IF NEW.output_snapshot->>'assessment_id' IS DISTINCT FROM NEW.id::text
               OR NEW.output_snapshot->'context' IS DISTINCT FROM execution.run_context
               OR NEW.output_snapshot->>'input_digest' IS DISTINCT FROM execution.input_digest
               OR NEW.output_snapshot->'question' IS DISTINCT FROM execution.input_snapshot->'question'
            THEN
                RAISE EXCEPTION 'Question assessment differs from its execution identity' USING ERRCODE = '23514';
            END IF;
            FOR passage IN SELECT value FROM jsonb_array_elements(NEW.output_snapshot->'passages') LOOP
                SELECT e->'source' INTO source FROM jsonb_array_elements(execution.input_snapshot->'evidence') e
                    WHERE e->>'evidence_ref' = passage->>'evidence_ref';
                IF source IS NULL OR passage->'source' IS DISTINCT FROM source
                   OR passage->>'assessment_id' IS DISTINCT FROM NEW.id::text
                   OR passage->>'packet_id' IS DISTINCT FROM execution.run_context->>'packet_id'
                   OR passage->>'coordinate_space' IS DISTINCT FROM 'stored_chunk_text_unicode_code_points'
                   OR (passage->>'start_offset')::int < 0
                   OR (passage->>'end_offset')::int <= (passage->>'start_offset')::int
                   OR substring(source->>'content' FROM (passage->>'start_offset')::int + 1
                        FOR (passage->>'end_offset')::int - (passage->>'start_offset')::int)
                      IS DISTINCT FROM passage->>'exact_excerpt'
                THEN
                    RAISE EXCEPTION 'Question citation differs from supplied evidence' USING ERRCODE = '23514';
                END IF;
            END LOOP;
        END IF;
    ELSE
        SELECT * INTO assessment FROM gold_question_assessments WHERE id = NEW.assessment_id;
        IF TG_TABLE_NAME = 'gold_question_cited_passages' THEN
            expected := assessment.output_snapshot->'passages'->NEW.position;
            SELECT * INTO batch FROM gold_question_assessment_batches WHERE id = assessment.batch_id;
            SELECT c.chunk_content INTO chunk_text FROM regulatory_filing_chunks c
                WHERE c.chunk_id = NEW.chunk_id AND c.chunking_operation_id = NEW.chunking_operation_id;
            IF expected IS NULL OR expected IS DISTINCT FROM NEW.snapshot
               OR NEW.snapshot->>'passage_id' IS DISTINCT FROM NEW.id::text
               OR NEW.snapshot->>'assessment_id' IS DISTINCT FROM NEW.assessment_id::text
               OR NEW.packet_id IS DISTINCT FROM batch.packet_id
               OR NEW.snapshot->>'packet_id' IS DISTINCT FROM NEW.packet_id::text
               OR NEW.snapshot->'source'->>'chunk_id' IS DISTINCT FROM NEW.chunk_id
               OR NEW.snapshot->'source'->>'operation_id' IS DISTINCT FROM NEW.chunking_operation_id::text
               OR NEW.snapshot->'source'->>'document_id' IS DISTINCT FROM NEW.document_id::text
               OR NEW.snapshot->'source'->>'content' IS DISTINCT FROM chunk_text
               OR NOT EXISTS (
                    SELECT 1 FROM sec_evidence_packet_citations c
                    JOIN sec_evidence_packet_queries q ON q.id = c.query_id AND q.packet_id = c.packet_id
                    JOIN sec_filing_documents d ON d.id = c.filing_document_id
                    JOIN documents doc ON doc.id = d.id
                    WHERE c.packet_id = NEW.packet_id AND q.question_id = assessment.question_id
                      AND c.chunk_id = NEW.chunk_id AND c.chunking_operation_id = NEW.chunking_operation_id
                      AND c.filing_document_id = NEW.document_id
                      AND doc.content_sha256 = NEW.snapshot->'source'->>'document_sha256'
                      AND doc.source_url = NEW.snapshot->'source'->>'source_url')
            THEN
                RAISE EXCEPTION 'Cited passage differs from its assessment or authoritative source links' USING ERRCODE = '23514';
            END IF;
        ELSIF TG_TABLE_NAME = 'gold_question_evidence_findings' THEN
            expected := assessment.output_snapshot->'findings'->NEW.position;
            IF expected IS NULL OR expected IS DISTINCT FROM NEW.snapshot
               OR NEW.snapshot->>'finding_id' IS DISTINCT FROM NEW.id::text
               OR NEW.snapshot->>'assessment_id' IS DISTINCT FROM NEW.assessment_id::text
            THEN
                RAISE EXCEPTION 'Finding differs from its assessment' USING ERRCODE = '23514';
            END IF;
        ELSE
            SELECT snapshot->'passage_ids'->NEW.position INTO expected
                FROM gold_question_evidence_findings WHERE id = NEW.finding_id AND assessment_id = NEW.assessment_id;
            IF expected IS DISTINCT FROM to_jsonb(NEW.passage_id::text) THEN
                RAISE EXCEPTION 'Finding support differs from its assessment' USING ERRCODE = '23514';
            END IF;
        END IF;
    END IF;
    RETURN NEW;
END;
$$
"""

CREATE_CHILD_IMMUTABLE_FUNCTION = """
CREATE FUNCTION reject_question_citation_mutation() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' AND NOT EXISTS (SELECT 1 FROM gold_question_assessments WHERE id = OLD.assessment_id) THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION 'Completed question citations are immutable' USING ERRCODE = '23514';
END;
$$
"""

CREATE_EXECUTION_PUBLICATION_TRIGGER = """
CREATE TRIGGER question_execution_publication
BEFORE INSERT OR UPDATE ON gold_question_executions
FOR EACH ROW WHEN (NEW.status = 'completed') EXECUTE FUNCTION validate_cited_question_publication()
"""

CREATE_ASSESSMENT_PUBLICATION_TRIGGER = """
CREATE TRIGGER question_assessment_publication
BEFORE INSERT ON gold_question_assessments
FOR EACH ROW EXECUTE FUNCTION validate_cited_question_publication()
"""

CREATE_BATCH_PUBLICATION_TRIGGER = """
CREATE TRIGGER question_assessment_batch_publication
BEFORE INSERT ON gold_question_assessment_batches
FOR EACH ROW EXECUTE FUNCTION validate_cited_question_publication()
"""

DROP_PUBLICATION_FUNCTION = "DROP FUNCTION validate_cited_question_publication()"

DROP_CHILD_IMMUTABLE_FUNCTION = "DROP FUNCTION reject_question_citation_mutation()"

CREATE_DELETE_FUNCTION = """
CREATE FUNCTION reject_question_publication_delete() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_TABLE_NAME = 'gold_question_assessment_batches' THEN
        IF NOT EXISTS (SELECT 1 FROM research_job WHERE id = OLD.research_job_id) THEN
            RETURN OLD;
        END IF;
    ELSIF TG_TABLE_NAME = 'gold_question_executions' THEN
        IF NOT EXISTS (SELECT 1 FROM gold_question_assessment_batches WHERE id = OLD.batch_id) THEN
            RETURN OLD;
        END IF;
    ELSE
        IF NOT EXISTS (SELECT 1 FROM gold_question_executions WHERE id = OLD.execution_id) THEN
            RETURN OLD;
        END IF;
    END IF;
    RAISE EXCEPTION 'Completed question publication is immutable' USING ERRCODE = '23514';
END;
$$
"""

DROP_DELETE_FUNCTION = "DROP FUNCTION reject_question_publication_delete()"


def citation_triggers(table_name: str) -> tuple[str, str]:
    """DDL for the three fixed citation tables, used by metadata and migrations."""
    return (
        f"CREATE TRIGGER {table_name}_publication BEFORE INSERT ON {table_name} "
        "FOR EACH ROW EXECUTE FUNCTION validate_cited_question_publication()",
        f"CREATE TRIGGER {table_name}_immutable BEFORE UPDATE OR DELETE ON {table_name} "
        "FOR EACH ROW EXECUTE FUNCTION reject_question_citation_mutation()",
    )


def publication_delete_trigger(table_name: str) -> str:
    """Prevent independent deletion while permitting parent-owned cascades."""
    condition = (
        " WHEN (OLD.status IN ('completed', 'failed'))"
        if table_name == "gold_question_executions"
        else ""
    )
    return (
        f"CREATE TRIGGER {table_name}_delete BEFORE DELETE ON {table_name} "
        f"FOR EACH ROW{condition} EXECUTE FUNCTION reject_question_publication_delete()"
    )


def upgrade() -> None:
    """Add citation storage without rewriting existing deterministic completions."""
    op.add_column(
        "gold_question_executions",
        sa.Column("proposal_snapshot", postgresql.JSONB(none_as_null=True)),
    )
    op.create_table(
        "gold_question_cited_passages",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "assessment_id",
            sa.Uuid(),
            sa.ForeignKey("gold_question_assessments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column(
            "packet_id",
            sa.Uuid(),
            sa.ForeignKey("sec_evidence_packets.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("chunk_id", sa.String(), nullable=False),
        sa.Column("chunking_operation_id", sa.Uuid(), nullable=False),
        sa.Column("document_id", sa.Integer(), nullable=False),
        sa.Column("snapshot", postgresql.JSONB(), nullable=False),
        sa.UniqueConstraint(
            "assessment_id", "position", name="uq_question_passage_position"
        ),
        sa.UniqueConstraint("id", "assessment_id", name="uq_question_passage_parent"),
        sa.CheckConstraint("position >= 0", name="ck_question_passage_position"),
        sa.ForeignKeyConstraint(
            ["chunk_id", "chunking_operation_id"],
            [
                "regulatory_filing_chunks.chunk_id",
                "regulatory_filing_chunks.chunking_operation_id",
            ],
            name="fk_question_passage_chunk",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["chunking_operation_id", "document_id"],
            [
                "regulatory_filing_chunking_operations.id",
                "regulatory_filing_chunking_operations.filing_document_id",
            ],
            name="fk_question_passage_document",
            ondelete="RESTRICT",
        ),
    )
    op.create_table(
        "gold_question_evidence_findings",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "assessment_id",
            sa.Uuid(),
            sa.ForeignKey("gold_question_assessments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("snapshot", postgresql.JSONB(), nullable=False),
        sa.UniqueConstraint(
            "assessment_id", "position", name="uq_question_finding_position"
        ),
        sa.UniqueConstraint("id", "assessment_id", name="uq_question_finding_parent"),
        sa.CheckConstraint("position >= 0", name="ck_question_finding_position"),
    )
    op.create_table(
        "gold_question_finding_passages",
        sa.Column("finding_id", sa.Uuid(), primary_key=True),
        sa.Column("passage_id", sa.Uuid(), primary_key=True),
        sa.Column("assessment_id", sa.Uuid(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["finding_id", "assessment_id"],
            [
                "gold_question_evidence_findings.id",
                "gold_question_evidence_findings.assessment_id",
            ],
            name="fk_question_support_finding",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["passage_id", "assessment_id"],
            [
                "gold_question_cited_passages.id",
                "gold_question_cited_passages.assessment_id",
            ],
            name="fk_question_support_passage",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "finding_id", "position", name="uq_question_support_position"
        ),
        sa.CheckConstraint("position >= 0", name="ck_question_support_position"),
    )
    for statement in (
        CREATE_PUBLICATION_FUNCTION,
        CREATE_CHILD_IMMUTABLE_FUNCTION,
        CREATE_EXECUTION_PUBLICATION_TRIGGER,
        CREATE_BATCH_PUBLICATION_TRIGGER,
        CREATE_ASSESSMENT_PUBLICATION_TRIGGER,
        *citation_triggers("gold_question_cited_passages"),
        *citation_triggers("gold_question_evidence_findings"),
        *citation_triggers("gold_question_finding_passages"),
        CREATE_DELETE_FUNCTION,
        publication_delete_trigger("gold_question_assessment_batches"),
        publication_delete_trigger("gold_question_executions"),
        publication_delete_trigger("gold_question_assessments"),
    ):
        op.execute(statement)


def downgrade() -> None:
    """Remove the additive citation schema while preserving previous assessment tables."""
    op.drop_table("gold_question_finding_passages")
    op.drop_table("gold_question_evidence_findings")
    op.drop_table("gold_question_cited_passages")
    op.execute(
        "DROP TRIGGER question_assessment_publication ON gold_question_assessments"
    )
    op.execute(
        "DROP TRIGGER question_execution_publication ON gold_question_executions"
    )
    op.execute(
        "DROP TRIGGER question_assessment_batch_publication ON gold_question_assessment_batches"
    )
    op.execute(DROP_PUBLICATION_FUNCTION)
    op.execute(DROP_CHILD_IMMUTABLE_FUNCTION)
    for table_name in (
        "gold_question_assessment_batches",
        "gold_question_executions",
        "gold_question_assessments",
    ):
        op.execute(f"DROP TRIGGER {table_name}_delete ON {table_name}")
    op.execute(DROP_DELETE_FUNCTION)
    op.drop_column("gold_question_executions", "proposal_snapshot")
