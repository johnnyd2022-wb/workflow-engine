"""Link each Customs product profile to the workflow that makes it, by id (IMG-COMPLIANT).

Additive and reversible: two nullable columns, a composite foreign key and an index. No data is
copied (the photo stays Core's). The backfill links a profile only when exactly one workflow in the
same organisation has a final output whose name matches; every other profile stays unlinked and
shows a placeholder until a person picks the workflow in Customs settings.
"""

from collections import defaultdict
from uuid import UUID

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "alcohol_product_workflow_001"
down_revision = "cache_generations_003"
branch_labels = None
depends_on = None

TABLE = "compliance_alcohol_product_profiles"


def backfill_profiles(connection, org_id=None):
    """Import a legacy label only when it has exactly one workflow candidate in its org."""
    last_steps = connection.execute(
        sa.text("""
            SELECT DISTINCT ON (s.process_id) s.process_id, s.org_id, s.outputs
            FROM steps s
            JOIN processes p ON p.id = s.process_id AND p.org_id = s.org_id
            WHERE CAST(:org_id AS uuid) IS NULL OR s.org_id = CAST(:org_id AS uuid)
            ORDER BY s.process_id, COALESCE(s.position, 0) DESC, COALESCE(s.step_number, 0) DESC
        """),
        {"org_id": org_id},
    )
    candidates = defaultdict(lambda: defaultdict(set))
    for process, org, outputs in last_steps:
        for output in outputs if isinstance(outputs, list) else ():
            name = output.get("name") if isinstance(output, dict) else None
            if not isinstance(name, str) or not name.strip():
                continue
            try:
                output_id = UUID(str(output.get("id")))
            except ValueError:
                output_id = None
            candidates[(org, name.strip().casefold())][process].add(output_id)
    profiles = connection.execute(
        sa.text("""
            SELECT id, org_id, inventory_name
            FROM compliance_alcohol_product_profiles
            WHERE process_id IS NULL
            AND (CAST(:org_id AS uuid) IS NULL OR org_id = CAST(:org_id AS uuid))
        """),
        {"org_id": org_id},
    )
    updates = []
    for profile, org, name in profiles:
        workflows = candidates.get((org, name.strip().casefold()), {})
        if len(workflows) == 1:
            process, outputs = next(iter(workflows.items()))
            updates.append(
                {"profile": profile, "process": process, "output": next(iter(outputs)) if len(outputs) == 1 else None}
            )
    if updates:
        connection.execute(
            sa.text(
                "UPDATE compliance_alcohol_product_profiles SET process_id = :process, output_id = :output WHERE id = :profile"
            ),
            updates,
        )


def upgrade():
    op.add_column(TABLE, sa.Column("process_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column(TABLE, sa.Column("output_id", postgresql.UUID(as_uuid=True), nullable=True))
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
    backfill_profiles(op.get_bind())


def downgrade():
    op.drop_index("ix_compliance_alcohol_product_process", table_name=TABLE)
    op.drop_constraint("fk_compliance_alcohol_product_workflow", TABLE, type_="foreignkey")
    op.drop_column(TABLE, "output_id")
    op.drop_column(TABLE, "process_id")
