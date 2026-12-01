"""Link each Customs product profile to the workflow that makes it, by id (IMG-COMPLIANT).

Additive and reversible: one nullable column, a composite foreign key and an index. No data is
copied (the photo stays Core's). The backfill links a profile only when exactly one workflow in the
same organisation has a final output whose name matches; every other profile stays unlinked and
shows a placeholder until a person picks the workflow in Customs settings.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "alcohol_product_workflow_001"
down_revision = "cache_generations_003"
branch_labels = None
depends_on = None

TABLE = "compliance_alcohol_product_profiles"

# The final step is the workflow's last by (position, step_number), as go_live._ordered_steps
# orders them. Only NULL links are filled, and only where the match is unambiguous.
# ``:org_id`` limits it to one organisation (tests); the migration passes NULL for all.
BACKFILL_SQL = """
WITH last_steps AS (
    SELECT DISTINCT ON (s.process_id) s.process_id, s.org_id, s.outputs
    FROM steps s
    ORDER BY s.process_id, COALESCE(s.position, 0) DESC, COALESCE(s.step_number, 0) DESC
),
candidates AS (
    SELECT p.id AS profile_id, ls.process_id
    FROM compliance_alcohol_product_profiles p
    JOIN last_steps ls ON ls.org_id = p.org_id
    CROSS JOIN LATERAL jsonb_array_elements(
        CASE WHEN jsonb_typeof(ls.outputs::jsonb) = 'array' THEN ls.outputs::jsonb ELSE '[]'::jsonb END
    ) AS output
    WHERE p.process_id IS NULL
      AND (CAST(:org_id AS uuid) IS NULL OR p.org_id = CAST(:org_id AS uuid))
      AND lower(btrim(output->>'name')) = lower(btrim(p.inventory_name))
    GROUP BY p.id, ls.process_id
),
unambiguous AS (
    SELECT profile_id, (array_agg(process_id))[1] AS process_id
    FROM candidates
    GROUP BY profile_id
    HAVING count(*) = 1
)
UPDATE compliance_alcohol_product_profiles AS p
SET process_id = u.process_id
FROM unambiguous u
WHERE p.id = u.profile_id
"""


def upgrade():
    op.add_column(TABLE, sa.Column("process_id", postgresql.UUID(as_uuid=True), nullable=True))
    # SET NULL (process_id) clears only the link when a workflow is deleted, never org_id.
    op.execute(
        """
        ALTER TABLE compliance_alcohol_product_profiles
        ADD CONSTRAINT fk_compliance_alcohol_product_workflow
        FOREIGN KEY (org_id, process_id) REFERENCES processes (org_id, id)
        ON DELETE SET NULL (process_id)
        """
    )
    op.create_index("ix_compliance_alcohol_product_process", TABLE, ["org_id", "process_id"])
    op.get_bind().execute(sa.text(BACKFILL_SQL), {"org_id": None})


def downgrade():
    op.drop_index("ix_compliance_alcohol_product_process", table_name=TABLE)
    op.drop_constraint("fk_compliance_alcohol_product_workflow", TABLE, type_="foreignkey")
    op.drop_column(TABLE, "process_id")
