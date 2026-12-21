"""Pack size each Xero sale line was matched at

Revision ID: sale_line_pack_size_001
Revises: hub_product_001
Create Date: 2026-12-21

wb XERO-PACK-SIZE-RESYNC: a sale line (``crm_sales_fifo_allocations``) records the mapping's pack
size it was matched at, so a Xero re-sync after the pack size is edited leaves a past sale on the
batches it took. An existing line takes its mapping's size now only where its bottles are exactly
its Xero quantity times that size (proven); any other line keeps NULL ("size unknown"), which
matching holds for the owner rather than re-matching. Tasting sales keep NULL. Additive and
nullable; downgrade drops the column only.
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
    # Only a line whose bottles are exactly its Xero quantity x its mapping's size now is proven to
    # have sold at that size (Codex on !874): a size edited since the last match must not be
    # stamped onto it. Any other line keeps NULL, which matching treats as "size unknown" and holds
    # for the owner. Line keys follow SalesTraceabilityService: the Xero line id, else
    # "position:<n>" in (created_at, id) order.
    op.execute(
        """
        WITH lines AS (
            SELECT xi.org_id,
                   xi.xero_invoice_id,
                   li.quantity,
                   btrim(coalesce(
                       nullif(li.xero_line_item_id, ''),
                       'position:' || row_number() OVER (PARTITION BY li.invoice_id ORDER BY li.created_at, li.id)
                   )) AS line_key
              FROM xero_invoice_line_items li
              JOIN xero_invoices xi ON xi.id = li.invoice_id AND xi.org_id = li.org_id
        ),
        sales AS (
            SELECT org_id,
                   xero_invoice_id,
                   xero_line_key,
                   sum(quantity) AS units,
                   min(product_mapping_id::text) AS mapping_id,
                   count(DISTINCT product_mapping_id) AS mappings,
                   bool_or(product_mapping_id IS NULL) AS unmapped,
                   bool_or(tasting_allocation_id IS NOT NULL) AS at_outing
              FROM crm_sales_fifo_allocations
             GROUP BY org_id, xero_invoice_id, xero_line_key
        ),
        proven AS (
            SELECT s.org_id, s.xero_invoice_id, s.xero_line_key, m.units_per_line
              FROM sales s
              JOIN lines l
                ON l.org_id = s.org_id AND l.xero_invoice_id = s.xero_invoice_id AND l.line_key = s.xero_line_key
              JOIN product_mappings m ON m.org_id = s.org_id AND m.id::text = s.mapping_id
             WHERE s.mappings = 1
               AND NOT s.unmapped
               AND NOT s.at_outing
               AND s.units = l.quantity * m.units_per_line
        )
        UPDATE crm_sales_fifo_allocations a
           SET units_per_line = p.units_per_line
          FROM proven p
         WHERE a.org_id = p.org_id
           AND a.xero_invoice_id = p.xero_invoice_id
           AND a.xero_line_key = p.xero_line_key
        """
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_crm_sales_fifo_allocations_units_per_line_positive", "crm_sales_fifo_allocations", type_="check"
    )
    op.drop_column("crm_sales_fifo_allocations", "units_per_line")
