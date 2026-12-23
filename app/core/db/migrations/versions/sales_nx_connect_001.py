"""Sales from a second Xero organisation count from a date (SALES-NX-CONNECT).

``xero_tenants.counts_from``: set when a business moves to another Xero organisation. Sales in the new one
dated before it are held (``overlap = 'earlier'``), because the earlier organisation's records already cover
that time. NULL, as every existing connection keeps, counts them all.

The downgrade refuses while a document is held this way: without the date it would count again.

Revision ID: sales_nx_connect_001
Revises: sales_nx_overlap_001
"""

import sqlalchemy as sa
from alembic import op

revision = "sales_nx_connect_001"
down_revision = "sales_nx_overlap_001"
branch_labels = None
depends_on = None

DOCUMENTS = ("xero_invoices", "xero_credit_notes")
HELD = """
    SELECT (SELECT count(*) FROM xero_invoices WHERE overlap = 'earlier')
         + (SELECT count(*) FROM xero_credit_notes WHERE overlap = 'earlier')
"""


def _allow(values: str) -> None:
    for table in DOCUMENTS:
        op.drop_constraint(f"ck_{table}_overlap", table)
        op.create_check_constraint(
            f"ck_{table}_overlap", table, f"overlap IS NULL OR (source = 'xero' AND overlap IN ({values}))"
        )


def upgrade():
    op.add_column("xero_tenants", sa.Column("counts_from", sa.Date(), nullable=True))
    _allow("'pending', 'duplicate', 'earlier'")


def downgrade():
    held = op.get_bind().execute(sa.text(HELD)).scalar()
    if held:
        raise RuntimeError(
            f"{held} Xero document(s) are held because they are dated before their Xero organisation's sales "
            "start counting. Without that date they would count. Settle them first."
        )
    _allow("'pending', 'duplicate'")
    op.drop_column("xero_tenants", "counts_from")
