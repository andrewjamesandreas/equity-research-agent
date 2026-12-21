"""Permit single-request financial memos on owned span-based assessments."""

from alembic import op

revision = "8109e3816a40"
down_revision = "79e34c11f652"
branch_labels = None
depends_on = None

# Frozen copy of the SQL this revision applied. Do not edit or import live code.

CREATE_FINANCIAL_MEMO_FUNCTION = """
CREATE FUNCTION guard_research_memo_run() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    job record;
    batch record;
    publication record;
    citation jsonb;
    assessments jsonb;
    financial record;
    financial_snapshot jsonb;
    locator jsonb;
    observation jsonb;
    formula_versions jsonb;
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF NOT EXISTS (SELECT 1 FROM research_job WHERE id = OLD.research_job_id) THEN
            RETURN OLD;
        END IF;
        RAISE EXCEPTION 'Selected memo runs cannot be deleted' USING ERRCODE = '23514';
    END IF;
    IF TG_OP = 'UPDATE' THEN
        IF OLD.status = 'completed' THEN
            RAISE EXCEPTION 'Completed memo output is immutable' USING ERRCODE = '23514';
        END IF;
        IF (NEW.id, NEW.research_job_id, NEW.assessment_set_id, NEW.financial_analysis_set_id, NEW.input_digest,
            NEW.input_snapshot, NEW.configuration_digest, NEW.configuration_snapshot, NEW.created_at)
            IS DISTINCT FROM
            (OLD.id, OLD.research_job_id, OLD.assessment_set_id, OLD.financial_analysis_set_id, OLD.input_digest,
            OLD.input_snapshot, OLD.configuration_digest, OLD.configuration_snapshot, OLD.created_at) THEN
            RAISE EXCEPTION 'Memo identity and original pins are immutable' USING ERRCODE = '23514';
        END IF;
    END IF;
    SELECT * INTO job FROM research_job WHERE id = NEW.research_job_id;
    SELECT * INTO publication FROM gold_question_assessment_sets WHERE id = NEW.assessment_set_id;
    SELECT * INTO batch FROM gold_question_assessment_batches WHERE id = publication.batch_id;
    assessments := NEW.input_snapshot;
    IF NEW.financial_analysis_set_id IS NOT NULL THEN
        assessments := NEW.input_snapshot->'assessment_input';
        SELECT * INTO financial FROM gold_financial_analysis_sets
            WHERE id = NEW.financial_analysis_set_id AND research_job_id = NEW.research_job_id;
        SELECT COALESCE(jsonb_agg(value ORDER BY value COLLATE "C"), '[]'::jsonb) INTO formula_versions
        FROM (
            SELECT item->>'formula_id' AS value FROM jsonb_array_elements(financial.snapshot->'calculations') item
            UNION
            SELECT item->>'formula_id' AS value FROM jsonb_array_elements(COALESCE(financial.snapshot->'peer_comparison'->'metrics', '[]'::jsonb)) item
        ) formulas;
        financial_snapshot := (NEW.input_snapshot->'financial_analysis'->>'snapshot_json')::jsonb;
        IF financial.id IS NULL
            OR NEW.input_snapshot->>'input_version' IS DISTINCT FROM 'research-memo-input/v2'
            OR NEW.input_snapshot->>'schema_version' IS DISTINCT FROM 'research-memo/v2'
            OR NEW.input_snapshot->>'validator_version' IS DISTINCT FROM 'memo-references/v2'
            OR NEW.configuration_snapshot->>'configuration_version' IS DISTINCT FROM 'memo-configuration/v2'
            OR NEW.configuration_snapshot->>'input_version' IS DISTINCT FROM 'research-memo-input/v2'
            OR NEW.configuration_snapshot->>'schema_version' IS DISTINCT FROM 'research-memo/v2'
            OR NEW.configuration_snapshot->>'validator_version' IS DISTINCT FROM 'memo-references/v2'
            OR NEW.configuration_snapshot->'allowed_tools' IS DISTINCT FROM '["get_cited_passage", "get_financial_evidence"]'::jsonb
            OR NEW.input_snapshot->>'content_digest' IS DISTINCT FROM NEW.input_digest
            OR NEW.input_snapshot->'financial_analysis'->>'analysis_set_id' IS DISTINCT FROM financial.id::text
            OR NEW.input_snapshot->'financial_analysis'->>'research_job_id' IS DISTINCT FROM job.id::text
            OR NEW.input_snapshot->'financial_analysis'->>'schema_version' IS DISTINCT FROM 'financial_analysis/v1'
            OR NEW.input_snapshot->'financial_analysis'->'allowed_evidence' IS DISTINCT FROM financial.references
            OR NEW.input_snapshot->'financial_analysis'->'formula_versions' IS DISTINCT FROM formula_versions
            OR financial_snapshot->>'id' IS DISTINCT FROM financial.id::text
            OR financial_snapshot->>'research_job_id' IS DISTINCT FROM job.id::text
            OR (financial_snapshot->>'published_at')::timestamptz IS DISTINCT FROM financial.published_at
            OR financial_snapshot->'content' IS DISTINCT FROM financial.snapshot
            OR financial_snapshot->'references' IS DISTINCT FROM financial.references THEN
            RAISE EXCEPTION 'Memo requires its exact owned financial publication and versions' USING ERRCODE = '23514';
        END IF;
        FOR citation IN SELECT value FROM jsonb_array_elements(NEW.cited_financial_evidence) LOOP
            SELECT value INTO locator FROM jsonb_array_elements(financial.references)
                WHERE value->>'id' = citation->>'id';
            CASE locator->>'kind'
                WHEN 'statement' THEN observation := financial.snapshot->'preparation'->'inputs'->'financial_drafts'->(locator->>'position')::int;
                WHEN 'quote' THEN observation := financial.snapshot->'preparation'->'inputs'->'quote';
                WHEN 'ttm' THEN observation := financial.snapshot->'ttm_snapshots'->(locator->>'position')::int;
                WHEN 'calculation' THEN observation := financial.snapshot->'calculations'->(locator->>'position')::int;
                WHEN 'peer_metric' THEN observation := financial.snapshot->'peer_comparison'->'metrics'->(locator->>'position')::int;
                ELSE observation := NULL;
            END CASE;
            IF locator IS NULL OR observation IS NULL OR citation IS DISTINCT FROM jsonb_build_object(
                'id', locator->'id', 'set_id', financial.id::text, 'kind', locator->'kind',
                'observation', observation, 'sources', financial.snapshot->'sources',
                'ttm_snapshots', financial.snapshot->'ttm_snapshots') THEN
                RAISE EXCEPTION 'Memo financial citation must match owned authoritative evidence' USING ERRCODE = '23514';
            END IF;
        END LOOP;
    ELSIF NEW.input_snapshot ? 'input_version' OR NEW.cited_financial_evidence <> '[]'::jsonb THEN
        RAISE EXCEPTION 'Historical memo cannot select financial input or citations' USING ERRCODE = '23514';
    END IF;
    IF job.id IS NULL OR batch.research_job_id IS DISTINCT FROM job.id
        OR (assessments->>'assessment_set_id') IS DISTINCT FROM publication.id::text
        OR (assessments->'context'->>'research_job_id') IS DISTINCT FROM job.id::text
        OR (assessments->'context'->>'owner_user_id') IS DISTINCT FROM job.user_id::text
        OR (assessments->'context'->>'assessment_batch_id') IS DISTINCT FROM batch.id::text THEN
        RAISE EXCEPTION 'Memo requires its owned published assessment set' USING ERRCODE = '23514';
    END IF;
    IF job.status NOT IN ('pending', 'running') THEN
        RAISE EXCEPTION 'Memo writes require an active ResearchJob' USING ERRCODE = '23514';
    END IF;
    FOR citation IN SELECT value FROM jsonb_array_elements(NEW.cited_passages) LOOP
        IF NOT EXISTS (
            SELECT 1 FROM gold_question_cited_passages AS passage
            WHERE passage.id::text = citation->>'passage_id'
            AND publication.assessment_ids @> jsonb_build_array(passage.assessment_id::text)
            AND passage.snapshot = citation
        ) THEN
            RAISE EXCEPTION 'Memo cited passage must match its owned authoritative source' USING ERRCODE = '23514';
        END IF;
    END LOOP;
    RETURN NEW;
END;
$$
"""

CREATE_INLINE_MEMO_FUNCTION = """
CREATE FUNCTION guard_research_memo_run() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    job record;
    batch record;
    publication record;
    citation jsonb;
    assessments jsonb;
    financial record;
    financial_snapshot jsonb;
    locator jsonb;
    observation jsonb;
    formula_versions jsonb;
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF NOT EXISTS (SELECT 1 FROM research_job WHERE id = OLD.research_job_id) THEN
            RETURN OLD;
        END IF;
        RAISE EXCEPTION 'Selected memo runs cannot be deleted' USING ERRCODE = '23514';
    END IF;
    IF TG_OP = 'UPDATE' THEN
        IF OLD.status = 'completed' THEN
            RAISE EXCEPTION 'Completed memo output is immutable' USING ERRCODE = '23514';
        END IF;
        IF (NEW.id, NEW.research_job_id, NEW.assessment_set_id, NEW.financial_analysis_set_id, NEW.input_digest,
            NEW.input_snapshot, NEW.configuration_digest, NEW.configuration_snapshot, NEW.created_at)
            IS DISTINCT FROM
            (OLD.id, OLD.research_job_id, OLD.assessment_set_id, OLD.financial_analysis_set_id, OLD.input_digest,
            OLD.input_snapshot, OLD.configuration_digest, OLD.configuration_snapshot, OLD.created_at) THEN
            RAISE EXCEPTION 'Memo identity and original pins are immutable' USING ERRCODE = '23514';
        END IF;
    END IF;
    SELECT * INTO job FROM research_job WHERE id = NEW.research_job_id;
    SELECT * INTO publication FROM gold_question_assessment_sets WHERE id = NEW.assessment_set_id;
    SELECT * INTO batch FROM gold_question_assessment_batches WHERE id = publication.batch_id;
    assessments := NEW.input_snapshot;
    IF NEW.financial_analysis_set_id IS NOT NULL THEN
        assessments := NEW.input_snapshot->'assessment_input';
        SELECT * INTO financial FROM gold_financial_analysis_sets
            WHERE id = NEW.financial_analysis_set_id AND research_job_id = NEW.research_job_id;
        SELECT COALESCE(jsonb_agg(value ORDER BY value COLLATE "C"), '[]'::jsonb) INTO formula_versions
        FROM (
            SELECT item->>'formula_id' AS value FROM jsonb_array_elements(financial.snapshot->'calculations') item
            UNION
            SELECT item->>'formula_id' AS value FROM jsonb_array_elements(COALESCE(financial.snapshot->'peer_comparison'->'metrics', '[]'::jsonb)) item
        ) formulas;
        financial_snapshot := (NEW.input_snapshot->'financial_analysis'->>'snapshot_json')::jsonb;
        IF financial.id IS NULL
            OR NEW.input_snapshot->>'input_version' IS DISTINCT FROM 'research-memo-input/v2'
            OR NEW.input_snapshot->>'schema_version' IS DISTINCT FROM 'research-memo/v2'
            OR NEW.input_snapshot->>'validator_version' IS DISTINCT FROM 'memo-references/v2'
            OR NEW.configuration_snapshot->>'configuration_version' IS DISTINCT FROM 'memo-configuration/v2'
            OR NEW.configuration_snapshot->>'input_version' IS DISTINCT FROM 'research-memo-input/v2'
            OR NEW.configuration_snapshot->>'schema_version' IS DISTINCT FROM 'research-memo/v2'
            OR NEW.configuration_snapshot->>'validator_version' IS DISTINCT FROM 'memo-references/v2'
            OR (NEW.configuration_snapshot->'allowed_tools' IS DISTINCT FROM '["get_cited_passage", "get_financial_evidence"]'::jsonb AND (
                NEW.configuration_snapshot->'allowed_tools' IS DISTINCT FROM '[]'::jsonb
                OR NEW.configuration_snapshot->>'sec_input_version' IS DISTINCT FROM 'span-excerpts/v1'
                OR NEW.configuration_snapshot->>'financial_evidence_version' IS DISTINCT FROM 'inline-observations/v1'
                OR NEW.configuration_snapshot->'execution_limits'->'max_requests' IS DISTINCT FROM '1'::jsonb
                OR NEW.configuration_snapshot->'execution_limits'->'provider_retries' IS DISTINCT FROM '0'::jsonb
                OR NEW.configuration_snapshot->'execution_limits'->'output_retries' IS DISTINCT FROM '0'::jsonb
                OR batch.configuration_snapshot->'citation'->>'preset' IS DISTINCT FROM 'span_ids/v1'
            ))
            OR NEW.input_snapshot->>'content_digest' IS DISTINCT FROM NEW.input_digest
            OR NEW.input_snapshot->'financial_analysis'->>'analysis_set_id' IS DISTINCT FROM financial.id::text
            OR NEW.input_snapshot->'financial_analysis'->>'research_job_id' IS DISTINCT FROM job.id::text
            OR NEW.input_snapshot->'financial_analysis'->>'schema_version' IS DISTINCT FROM 'financial_analysis/v1'
            OR NEW.input_snapshot->'financial_analysis'->'allowed_evidence' IS DISTINCT FROM financial.references
            OR NEW.input_snapshot->'financial_analysis'->'formula_versions' IS DISTINCT FROM formula_versions
            OR financial_snapshot->>'id' IS DISTINCT FROM financial.id::text
            OR financial_snapshot->>'research_job_id' IS DISTINCT FROM job.id::text
            OR (financial_snapshot->>'published_at')::timestamptz IS DISTINCT FROM financial.published_at
            OR financial_snapshot->'content' IS DISTINCT FROM financial.snapshot
            OR financial_snapshot->'references' IS DISTINCT FROM financial.references THEN
            RAISE EXCEPTION 'Memo requires its exact owned financial publication and versions' USING ERRCODE = '23514';
        END IF;
        FOR citation IN SELECT value FROM jsonb_array_elements(NEW.cited_financial_evidence) LOOP
            SELECT value INTO locator FROM jsonb_array_elements(financial.references)
                WHERE value->>'id' = citation->>'id';
            CASE locator->>'kind'
                WHEN 'statement' THEN observation := financial.snapshot->'preparation'->'inputs'->'financial_drafts'->(locator->>'position')::int;
                WHEN 'quote' THEN observation := financial.snapshot->'preparation'->'inputs'->'quote';
                WHEN 'ttm' THEN observation := financial.snapshot->'ttm_snapshots'->(locator->>'position')::int;
                WHEN 'calculation' THEN observation := financial.snapshot->'calculations'->(locator->>'position')::int;
                WHEN 'peer_metric' THEN observation := financial.snapshot->'peer_comparison'->'metrics'->(locator->>'position')::int;
                ELSE observation := NULL;
            END CASE;
            IF locator IS NULL OR observation IS NULL OR citation IS DISTINCT FROM jsonb_build_object(
                'id', locator->'id', 'set_id', financial.id::text, 'kind', locator->'kind',
                'observation', observation, 'sources', financial.snapshot->'sources',
                'ttm_snapshots', financial.snapshot->'ttm_snapshots') THEN
                RAISE EXCEPTION 'Memo financial citation must match owned authoritative evidence' USING ERRCODE = '23514';
            END IF;
        END LOOP;
    ELSIF NEW.input_snapshot ? 'input_version' OR NEW.cited_financial_evidence <> '[]'::jsonb THEN
        RAISE EXCEPTION 'Historical memo cannot select financial input or citations' USING ERRCODE = '23514';
    END IF;
    IF job.id IS NULL OR batch.research_job_id IS DISTINCT FROM job.id
        OR (assessments->>'assessment_set_id') IS DISTINCT FROM publication.id::text
        OR (assessments->'context'->>'research_job_id') IS DISTINCT FROM job.id::text
        OR (assessments->'context'->>'owner_user_id') IS DISTINCT FROM job.user_id::text
        OR (assessments->'context'->>'assessment_batch_id') IS DISTINCT FROM batch.id::text THEN
        RAISE EXCEPTION 'Memo requires its owned published assessment set' USING ERRCODE = '23514';
    END IF;
    IF job.status NOT IN ('pending', 'running') THEN
        RAISE EXCEPTION 'Memo writes require an active ResearchJob' USING ERRCODE = '23514';
    END IF;
    FOR citation IN SELECT value FROM jsonb_array_elements(NEW.cited_passages) LOOP
        IF NOT EXISTS (
            SELECT 1 FROM gold_question_cited_passages AS passage
            WHERE passage.id::text = citation->>'passage_id'
            AND publication.assessment_ids @> jsonb_build_array(passage.assessment_id::text)
            AND passage.snapshot = citation
        ) THEN
            RAISE EXCEPTION 'Memo cited passage must match its owned authoritative source' USING ERRCODE = '23514';
        END IF;
    END LOOP;
    RETURN NEW;
END;
$$
"""


def upgrade() -> None:
    """Accept new inline writer policies alongside historical lookup policies."""
    op.execute(
        CREATE_INLINE_MEMO_FUNCTION.replace(
            "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1
        )
    )


def downgrade() -> None:
    """Restore lookup-only validation when every retained financial run supports it."""
    op.execute("LOCK TABLE gold_research_memo_runs IN SHARE ROW EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (
            SELECT 1 FROM gold_research_memo_runs
            WHERE financial_analysis_set_id IS NOT NULL
            AND configuration_snapshot->'allowed_tools' = '[]'::jsonb
        ) THEN
            RAISE EXCEPTION 'Cannot restore the lookup-only memo guard with retained inline memo runs';
        END IF;
    END $$""")
    op.execute(
        CREATE_FINANCIAL_MEMO_FUNCTION.replace(
            "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1
        )
    )
