"""Keep the issuer's GST registration and number on each approved Biz-E invoice (SALES-NX-PRINT).

A reprint must say what the issued invoice said. Reading GST registration from Sales settings at print
time let a later change (de-registering, registering, a new GST number) rewrite every past invoice:
the title, the GST number and the GST column and total. Approval now copies both onto the invoice.

Two nullable columns on ``xero_invoices``. NULL means "not captured" (a draft, a Xero invoice, or a
Biz-E invoice approved before this revision); the print falls back to the settings for those.
Downgrade drops them: the GST amounts themselves stay on the invoice and its lines.

Revision ID: sales_nx_print_001
Revises: sales_nx_invoices_002
"""

import sqlalchemy as sa
from alembic import op

revision = "sales_nx_print_001"
down_revision = "sales_nx_invoices_002"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("xero_invoices", sa.Column("issuer_gst_registered", sa.Boolean(), nullable=True))
    op.add_column("xero_invoices", sa.Column("issuer_gst_number", sa.String(20), nullable=True))


def downgrade():
    op.drop_column("xero_invoices", "issuer_gst_number")
    op.drop_column("xero_invoices", "issuer_gst_registered")
