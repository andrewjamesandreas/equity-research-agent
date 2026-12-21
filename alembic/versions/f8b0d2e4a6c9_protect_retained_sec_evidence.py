"""Protect SEC packet content pinned by retained assessment batches.

Revision ID: f8b0d2e4a6c9
Revises: e7a9c1d3f5b7
"""

from alembic import op

revision = "f8b0d2e4a6c9"
down_revision = "e7a9c1d3f5b7"
branch_labels = None
depends_on = None

# Frozen copy of the SQL this revision applied. Do not edit or import live code.

CREATE_RETENTION_FUNCTION = """
CREATE FUNCTION protect_retained_sec_packet() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    old_packet_id uuid;
    new_packet_id uuid;
    retained_packet_id uuid;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        IF TG_TABLE_NAME = 'sec_evidence_packets' THEN
            old_packet_id := OLD.id;
        ELSE
            old_packet_id := OLD.packet_id;
        END IF;
    END IF;
    IF TG_OP <> 'DELETE' THEN
        IF TG_TABLE_NAME = 'sec_evidence_packets' THEN
            new_packet_id := NEW.id;
        ELSE
            new_packet_id := NEW.packet_id;
        END IF;
    END IF;
    -- Serialize child cleanup with the batch's foreign-key pin. Check both
    -- parents so moving a row cannot bypass retention in either packet.
    FOR retained_packet_id IN
        SELECT id FROM sec_evidence_packets
        WHERE id IN (old_packet_id, new_packet_id)
        ORDER BY id FOR UPDATE
    LOOP
        IF EXISTS (
            SELECT 1 FROM gold_question_assessment_batches
            WHERE packet_id = retained_packet_id
        ) THEN
            RAISE EXCEPTION 'SEC evidence packet is retained by an assessment batch'
                USING ERRCODE = '23514';
        END IF;
    END LOOP;
    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END;
$$
"""

DROP_RETENTION_FUNCTION = "DROP FUNCTION IF EXISTS protect_retained_sec_packet()"


def retention_trigger(table_name: str) -> str:
    """Protect packet content while allowing cleanup of unpinned packets."""
    operations = (
        "UPDATE OR DELETE"
        if table_name == "sec_evidence_packets"
        else "INSERT OR UPDATE OR DELETE"
    )
    return (
        f"CREATE TRIGGER {table_name}_retention BEFORE {operations} ON {table_name} "
        "FOR EACH ROW EXECUTE FUNCTION protect_retained_sec_packet()"
    )


PACKET_TABLES = (
    "sec_evidence_packets",
    "sec_evidence_packet_queries",
    "sec_evidence_packet_citations",
)


def upgrade() -> None:
    """Guard packet and child mutation without rewriting retained evidence."""
    op.execute(CREATE_RETENTION_FUNCTION)
    for table_name in PACKET_TABLES:
        op.execute(retention_trigger(table_name))


def downgrade() -> None:
    """Remove packet guards while keeping existing citation foreign keys."""
    for table_name in reversed(PACKET_TABLES):
        op.execute(f"DROP TRIGGER {table_name}_retention ON {table_name}")
    op.execute(DROP_RETENTION_FUNCTION)
