"""Record final unavailability beside complete financial publications."""

import sqlalchemy as sa
from alembic import op

revision = "3a69d7b24f81"
down_revision = "877041d3517c"
branch_labels = None
depends_on = None

# Frozen copy of the SQL this revision applied. Do not edit or import live code.

CATEGORY_CHECK_SQL = "category IN ('statement_history', 'quote', 'peer_set', 'ttm')"

REASON_CHECK_SQL = "reason IN ('missing_coverage', 'credential_failure', 'subscription_excluded', 'access_denied', 'provider_rate_limited', 'provider_service_failure', 'provider_transport', 'provider_deadline')"

CREATE_GUARD = """
CREATE FUNCTION guard_financial_availability() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    job_status text;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'Financial unavailability is immutable' USING ERRCODE = '23514';
    END IF;
    SELECT status INTO job_status FROM research_job WHERE id = NEW.research_job_id FOR UPDATE;
    IF job_status IS NULL OR job_status NOT IN ('pending', 'running') THEN
        RAISE EXCEPTION 'Financial unavailability requires an active ResearchJob' USING ERRCODE = '23514';
    END IF;
    IF (TG_TABLE_NAME = 'financial_unavailability' AND EXISTS (
        SELECT 1 FROM gold_financial_analysis_sets WHERE research_job_id = NEW.research_job_id
    )) OR (TG_TABLE_NAME = 'gold_financial_analysis_sets' AND EXISTS (
        SELECT 1 FROM financial_unavailability WHERE research_job_id = NEW.research_job_id
    )) THEN
        RAISE EXCEPTION 'ResearchJob already has a final financial outcome' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$
"""

CREATE_PUBLICATION_TRIGGER = """
CREATE TRIGGER financial_availability_publication_guard BEFORE INSERT
ON gold_financial_analysis_sets FOR EACH ROW EXECUTE FUNCTION guard_financial_availability()
"""

CREATE_UNAVAILABILITY_TRIGGER = """
CREATE TRIGGER financial_unavailability_guard BEFORE INSERT OR UPDATE OR DELETE
ON financial_unavailability FOR EACH ROW EXECUTE FUNCTION guard_financial_availability()
"""

DROP_GUARD = "DROP FUNCTION guard_financial_availability()"

DROP_PUBLICATION_TRIGGER = """
DROP TRIGGER financial_availability_publication_guard ON gold_financial_analysis_sets
"""


def upgrade() -> None:
    op.create_table(
        "financial_unavailability",
        sa.Column(
            "research_job_id",
            sa.Uuid(),
            sa.ForeignKey("financial_acquisitions.research_job_id"),
            primary_key=True,
        ),
        sa.Column("reason", sa.String(32), nullable=False),
        sa.Column("category", sa.String(24), nullable=False),
        sa.Column("http_status", sa.Integer()),
        sa.CheckConstraint(REASON_CHECK_SQL, name="ck_financial_unavailability_reason"),
        sa.CheckConstraint(
            CATEGORY_CHECK_SQL, name="ck_financial_unavailability_category"
        ),
        sa.CheckConstraint(
            "http_status IS NULL OR http_status BETWEEN 400 AND 599",
            name="ck_financial_unavailability_http_status",
        ),
    )
    op.execute(CREATE_GUARD)
    op.execute(CREATE_UNAVAILABILITY_TRIGGER)
    op.execute(CREATE_PUBLICATION_TRIGGER)


def downgrade() -> None:
    op.execute(DROP_PUBLICATION_TRIGGER)
    op.drop_table("financial_unavailability")
    op.execute(DROP_GUARD)
