"""Products a person has said are not alcohol, so excise leaves them out (WB EXCISE-NOT-ALCOHOL).

Adds one empty table and changes no rows: until somebody marks a product, every entry reads as before.
Downgrade drops the table, and the marks in it.

Revision ID: not_alcohol_products_001
Revises: credited_sale_answers_001
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "not_alcohol_products_001"
down_revision = "credited_sale_answers_001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "compliance_not_alcohol_products",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", UUID(as_uuid=True), sa.ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("output_id", UUID(as_uuid=True), nullable=False),
        sa.Column("marked_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("marked_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.UniqueConstraint("org_id", "output_id", name="uq_not_alcohol_product_output"),
    )


def downgrade() -> None:
    op.drop_table("compliance_not_alcohol_products")
