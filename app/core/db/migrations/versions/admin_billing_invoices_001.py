"""A view of the invoices biz-e has sent each customer, for the staff admin site (WB ADMIN-DB-ROLE).

``xero_invoices`` holds every organisation's own sales invoices as well as the ones biz-e sends. The admin site's
database role may read this view and not that table, so it sees what biz-e billed and nothing a customer billed.
It holds no data of its own; downgrade drops it.
No column is called ``org_id``: the data export treats anything with one as a table to export.

A later migration that changes the type of a column named here has to drop and recreate the view.

Revision ID: admin_billing_invoices_001
Revises: admin_access_events_001
"""

from alembic import op

revision = "admin_billing_invoices_001"
down_revision = "admin_access_events_001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE VIEW admin_billing_invoices AS
        SELECT b.org_id AS billed_org_id, c.org_id AS issuer_org_id, i.id, i.invoice_number, i.date, i.due_date,
               i.total, i.amount_due, i.amount_paid, i.currency_code
        FROM org_billing b
        JOIN xero_contacts c ON c.id = b.issuer_contact_id
        JOIN xero_invoices i ON i.contact_id = c.id AND i.org_id = c.org_id
        WHERE i.source = 'bize' AND i.status IN ('AUTHORISED', 'PAID')
        """
    )


def downgrade() -> None:
    op.execute("DROP VIEW admin_billing_invoices")
