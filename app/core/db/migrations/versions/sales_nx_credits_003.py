"""Pack size recorded on Biz-E invoice lines (!852 re-check, SALES-NX-CREDITS).

A Biz-E credit is for a case as the invoice sold it. `xero_invoice_line_items.units_per_line` records
how many stock units one sold unit is, fixed when the invoice is approved; a credit line inherits it
from the invoice line it credits, so a pack size edited between the sale and the credit no longer
changes how much the credit can bring back. Existing mapped lines of approved Biz-E invoices are
backfilled from the size their sale was matched at (crm_sales_fifo_allocations.units_per_line), because
the mapping's may have been edited since. Where no sale line recorded one, or they disagree, the
mapping's current size is used. Drafts, unmapped lines and Xero lines stay NULL.

Additive only; the downgrade drops the column.

Revision ID: sales_nx_credits_003
Revises: sales_nx_credits_002
"""

import sqlalchemy as sa
from alembic import op

revision = "sales_nx_credits_003"
down_revision = "sales_nx_credits_002"
branch_labels = None
depends_on = None


BACKFILL = """
UPDATE xero_invoice_line_items AS l
   SET units_per_line = COALESCE(
         (SELECT min(a.units_per_line)
            FROM crm_sales_fifo_allocations AS a
           WHERE a.org_id = l.org_id
             AND a.xero_invoice_id = i.xero_invoice_id
             AND a.xero_line_key = l.xero_line_item_id
             AND a.product_mapping_id = m.id
          HAVING count(DISTINCT a.units_per_line) = 1),
         m.units_per_line,
         1)
  FROM product_mappings AS m, xero_invoices AS i
 WHERE m.org_id = l.org_id
   AND m.id = l.product_mapping_id
   AND i.id = l.invoice_id
   AND i.org_id = l.org_id
   AND i.source = 'bize'
   AND i.status <> 'DRAFT'
   AND l.units_per_line IS NULL
"""


def upgrade():
    op.add_column("xero_invoice_line_items", sa.Column("units_per_line", sa.Integer(), nullable=True))
    op.create_check_constraint(
        "ck_xero_invoice_line_items_units_per_line_positive", "xero_invoice_line_items", "units_per_line >= 1"
    )
    op.execute(BACKFILL)


def downgrade():
    op.drop_constraint("ck_xero_invoice_line_items_units_per_line_positive", "xero_invoice_line_items", type_="check")
    op.drop_column("xero_invoice_line_items", "units_per_line")
