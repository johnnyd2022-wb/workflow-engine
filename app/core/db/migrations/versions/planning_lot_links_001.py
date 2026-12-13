"""Explicit links for legacy finished lots in planning. No stock or lineage changes."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "planning_lot_links_001"
down_revision = "session_generation_001"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "planning_lot_links",
        sa.Column("lot_id", UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", UUID(as_uuid=True), sa.ForeignKey("organisations.id"), nullable=False),
        sa.Column("source_output_id", UUID(as_uuid=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["org_id", "lot_id"],
            ["inventory_items.org_id", "inventory_items.id"],
            name="fk_planning_lot_org",
            ondelete="CASCADE",
        ),
    )
    op.create_index("ix_planning_lot_links_org_id", "planning_lot_links", ["org_id"])
    op.create_index("ix_planning_lot_output", "planning_lot_links", ["org_id", "source_output_id"])


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM planning_lot_links)")):
        raise RuntimeError("Remove planning lot links before downgrading")
    op.drop_table("planning_lot_links")
