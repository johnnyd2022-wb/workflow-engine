"""NAMEID-STARTER-PACK backfill: workflows a starter pack made before it recorded itself.

Revision ID: nameid_starter_pack_fill_001
Revises: nameid_return_contact_fill_001
Create Date: 2026-12-07

Use the tenant's recorded pack creation event and the final step added by that request.
The event identifies the workflow after a rename and the step snapshot identifies the
original output even if it has since been edited. An apply that reused an existing workflow
is not creation evidence. Multiple recorded creations of the same pack in one org are left
for manual resolution.

The downgrade removes the markers from recorded workflows where they still hold what
this migration wrote.
"""

import sqlalchemy as sa
from alembic import op

revision = "nameid_starter_pack_fill_001"
down_revision = "nameid_return_contact_fill_001"
branch_labels = None
depends_on = None

RECORD = "nameid_starter_pack_backfill"


def upgrade():
    op.create_table(
        RECORD,
        sa.Column("process_id", sa.dialects.postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("starter_pack_id", sa.String(40), nullable=False),
        sa.Column("final_output_id", sa.String(64), nullable=True),
    )
    op.execute(
        sa.text(
            f"""
            WITH creations AS (
                SELECT p.id, p.org_id, e.payload->>'pack_id' AS pack_id, e.correlation_id, e.seq
                  FROM entity_events AS e
                  JOIN processes AS p ON p.id = e.entity_id AND p.org_id = e.org_id
                 WHERE e.entity_type = 'process'
                   AND e.event_type = 'process_templates.starter_pack_applied'
                   AND e.payload->'created' = 'true'::jsonb
                   AND e.payload->>'pack_id' IN ('spirits', 'beer', 'wine', 'cider', 'mead', 'rtd')
            ),
            unambiguous AS (
                SELECT *, count(*) OVER (PARTITION BY org_id, pack_id) AS pack_creations,
                          count(*) OVER (PARTITION BY id) AS workflow_creations
                  FROM creations
            )
            INSERT INTO {RECORD} (process_id, starter_pack_id, final_output_id)
            SELECT c.id, c.pack_id,
                   CASE WHEN original.output_id ~* '^[0-9a-f]{{8}}(-[0-9a-f]{{4}}){{3}}-[0-9a-f]{{12}}$'
                        THEN original.output_id END
              FROM unambiguous AS c
              JOIN processes AS p ON p.id = c.id AND p.org_id = c.org_id
              LEFT JOIN LATERAL (
                  SELECT e.payload #>> '{{step,outputs,0,id}}' AS output_id
                    FROM entity_events AS e
                   WHERE e.org_id = c.org_id AND e.entity_id = c.id AND e.entity_type = 'process'
                     AND e.correlation_id = c.correlation_id AND e.seq < c.seq
                     AND e.event_type = 'process.step_added'
                   ORDER BY e.seq DESC
                   LIMIT 1
              ) AS original ON true
             WHERE c.pack_creations = 1 AND c.workflow_creations = 1
               AND NOT (coalesce(p.settings, '{{}}'::jsonb) ?| ARRAY['starter_pack_id', 'starter_pack_final_output_id'])
               AND NOT EXISTS (
                   SELECT 1 FROM processes AS m
                    WHERE m.org_id = c.org_id AND m.settings->>'starter_pack_id' = c.pack_id)
            """
        )
    )
    op.execute(
        sa.text(
            f"""
            UPDATE processes AS p
               SET settings = coalesce(p.settings, '{{}}'::jsonb)
                   || jsonb_build_object('starter_pack_id', rec.starter_pack_id)
                   || CASE WHEN rec.final_output_id IS NULL THEN '{{}}'::jsonb
                           ELSE jsonb_build_object('starter_pack_final_output_id', rec.final_output_id) END
              FROM {RECORD} AS rec
             WHERE p.id = rec.process_id
            """
        )
    )


def downgrade():
    op.execute(
        sa.text(
            f"""
            UPDATE processes AS p
               SET settings = p.settings - 'starter_pack_id' - 'starter_pack_final_output_id'
              FROM {RECORD} AS rec
             WHERE p.id = rec.process_id
               AND p.settings->>'starter_pack_id' = rec.starter_pack_id
               AND (p.settings->>'starter_pack_final_output_id') IS NOT DISTINCT FROM rec.final_output_id
            """
        )
    )
    op.drop_table(RECORD)
