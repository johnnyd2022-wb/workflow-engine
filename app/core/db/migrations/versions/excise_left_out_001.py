"""Late removals a person left out of an excise entry (WB EXCISE-LATE-NOT-IN-TOTAL).

Adds one empty table and changes no rows. Downgrade refuses while the table holds any decision: without them,
sales already dealt with would be owed again.

Revision ID: excise_left_out_001
Revises: not_alcohol_products_001
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "excise_left_out_001"
down_revision = "not_alcohol_products_001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "excise_left_out_removals",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", UUID(as_uuid=True), sa.ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("licence_id", UUID(as_uuid=True), nullable=True),
        sa.Column("belongs_to", sa.Date(), nullable=False),
        sa.Column("removal", JSONB(), nullable=False),
        sa.Column("reason", sa.String(500), nullable=False),
        sa.Column("left_out_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("left_out_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("put_back_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("put_back_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["org_id", "licence_id"],
            ["customs_licences.org_id", "customs_licences.id"],
            name="fk_excise_left_out_org_licence",
            ondelete="RESTRICT",
        ),
    )
    op.create_index("ix_excise_left_out_org_licence", "excise_left_out_removals", ["org_id", "licence_id"])


def downgrade() -> None:
    if op.get_bind().execute(sa.text("SELECT 1 FROM excise_left_out_removals LIMIT 1")).first():
        raise RuntimeError(
            "Late sales have been left out of excise entries; dropping them would charge their duty again"
        )
    op.drop_table("excise_left_out_removals")
