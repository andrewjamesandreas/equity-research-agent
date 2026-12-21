"""Add expiring question claims and retained attempt lifecycles.

Revision ID: a7c9e1f3b5d8
Revises: f6b8d0e2a4c7
"""

from alembic import op
import sqlalchemy as sa

revision = "a7c9e1f3b5d8"
down_revision = "f6b8d0e2a4c7"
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


def upgrade() -> None:
    """Preserve historical completions while allowing claims before model calls."""
    op.add_column("gold_question_executions", sa.Column("claim_token", sa.Uuid()))
    op.add_column(
        "gold_question_executions",
        sa.Column("claim_expires_at", sa.DateTime(timezone=True)),
    )
    op.create_unique_constraint(
        "uq_question_execution_claim_token", "gold_question_executions", ["claim_token"]
    )
    op.create_check_constraint(
        "ck_question_execution_claim_pair",
        "gold_question_executions",
        "(claim_token IS NULL) = (claim_expires_at IS NULL)",
    )
    op.create_table(
        "gold_question_execution_attempts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "execution_id",
            sa.Uuid(),
            sa.ForeignKey("gold_question_executions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("token", sa.Uuid(), nullable=False, unique=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("failure_type", sa.String(200)),
        sa.CheckConstraint(
            "status IN ('running', 'completed', 'failed', 'expired')",
            name="ck_question_attempt_status",
        ),
        sa.CheckConstraint(
            "expires_at > started_at", name="ck_question_attempt_expiry"
        ),
        sa.CheckConstraint(
            "(status = 'running') = (finished_at IS NULL)",
            name="ck_question_attempt_finished",
        ),
    )
    op.create_index(
        "ix_gold_question_execution_attempts_execution_id",
        "gold_question_execution_attempts",
        ["execution_id"],
    )
    op.execute(
        CREATE_PUBLICATION_FUNCTION.replace(
            "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1
        )
    )


def downgrade() -> None:
    """Remove claims and attempt history, retaining prior executions and outputs."""
    op.drop_table("gold_question_execution_attempts")
    op.drop_constraint(
        "ck_question_execution_claim_pair", "gold_question_executions", type_="check"
    )
    op.drop_constraint(
        "uq_question_execution_claim_token", "gold_question_executions", type_="unique"
    )
    op.drop_column("gold_question_executions", "claim_expires_at")
    op.drop_column("gold_question_executions", "claim_token")
    previous_function = CREATE_PUBLICATION_FUNCTION.replace(
        "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1
    ).replace(
        "NEW.status = 'completed' AND NEW.origin = 'model'", "NEW.origin = 'model'"
    )
    op.execute(previous_function)
