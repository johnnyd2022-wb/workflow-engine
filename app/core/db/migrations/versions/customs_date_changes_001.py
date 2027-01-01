"""Corrections to Customs licence and area dates (WB CCA-LICENCE-FIX-DATES).

Adds one empty table and changes no rows. Downgrade refuses while the table holds any correction: without them biz-e
can't tell what a licence covered when an entry was lodged, and sales a correction brought in would never be charged.

Revision ID: customs_date_changes_001
Revises: stocktake_other_wastage_001
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "customs_date_changes_001"
down_revision = "stocktake_other_wastage_001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "customs_date_changes",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", UUID(as_uuid=True), sa.ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("licence_id", UUID(as_uuid=True), nullable=False),
        sa.Column(
            "coverage_id", UUID(as_uuid=True), sa.ForeignKey("customs_coverage.id", ondelete="RESTRICT"), nullable=True
        ),
        sa.Column("old_from", sa.Date(), nullable=False),
        sa.Column("old_until", sa.Date(), nullable=True),
        sa.Column("new_from", sa.Date(), nullable=False),
        sa.Column("new_until", sa.Date(), nullable=True),
        sa.Column("reason", sa.String(500), nullable=False),
        sa.Column("changed_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("changed_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["org_id", "licence_id"],
            ["customs_licences.org_id", "customs_licences.id"],
            name="fk_customs_date_change_licence",
            ondelete="RESTRICT",
        ),
    )
    op.create_index("ix_customs_date_changes_org_licence", "customs_date_changes", ["org_id", "licence_id"])


def downgrade() -> None:
    if op.get_bind().execute(sa.text("SELECT 1 FROM customs_date_changes LIMIT 1")).first():
        raise RuntimeError("Customs licence dates have been corrected; dropping the record of it could lose duty owed")
    op.drop_table("customs_date_changes")
