"""Pack size each Xero sale line was matched at

Revision ID: sale_line_pack_size_001
Revises: hub_product_001
Create Date: 2026-12-21

wb XERO-PACK-SIZE-RESYNC: a sale line (``crm_sales_fifo_allocations``) records the mapping's pack
size it was matched at, so a Xero re-sync after the pack size is edited leaves a past sale on the
batches it took. Existing rows take their mapping's size now: matching has kept every line equal to
its Xero quantity times that size, and a line that isn't is re-matched exactly as before. Tasting
sales are never re-matched and keep NULL. Additive and nullable; downgrade drops the column only.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "sale_line_pack_size_001"
down_revision: str | None = "hub_product_001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("crm_sales_fifo_allocations", sa.Column("units_per_line", sa.Integer(), nullable=True))
    op.create_check_constraint(
        "ck_crm_sales_fifo_allocations_units_per_line_positive",
        "crm_sales_fifo_allocations",
        "units_per_line IS NULL OR units_per_line >= 1",
    )
    op.execute(
        """
        UPDATE crm_sales_fifo_allocations a
           SET units_per_line = m.units_per_line
          FROM product_mappings m
         WHERE m.id = a.product_mapping_id
           AND m.org_id = a.org_id
           AND a.tasting_allocation_id IS NULL
        """
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_crm_sales_fifo_allocations_units_per_line_positive", "crm_sales_fifo_allocations", type_="check"
    )
    op.drop_column("crm_sales_fifo_allocations", "units_per_line")
