"""The same sale in Xero and Biz-E counts once (SALES-NX-OVERLAP).

New ``crm_sale_overlaps``, and ``overlap`` on ``xero_invoices`` and ``xero_credit_notes``: set while a Xero
document is held out of sales, balances and stock because Biz-E has the same sale. Additive: every existing
row keeps NULL, which means it counts, as now.

The downgrade refuses while a Xero document is held: without the column it would count again beside the
Biz-E sale.

Revision ID: sales_nx_overlap_001
Revises: sales_nx_identity_001
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "sales_nx_overlap_001"
down_revision = "sales_nx_identity_001"
branch_labels = None
depends_on = None

PAIR = {
    "xero_invoice_id": "xero_invoices.id",
    "bize_invoice_id": "xero_invoices.id",
    "xero_credit_note_id": "xero_credit_notes.id",
    "bize_credit_note_id": "xero_credit_notes.id",
}
DOCUMENTS = ("xero_invoices", "xero_credit_notes")
HELD = """
    SELECT (SELECT count(*) FROM xero_invoices WHERE overlap IS NOT NULL)
         + (SELECT count(*) FROM xero_credit_notes WHERE overlap IS NOT NULL)
"""


def upgrade():
    uuid = UUID(as_uuid=True)
    for table in DOCUMENTS:
        op.add_column(table, sa.Column("overlap", sa.String(10), nullable=True))
        op.create_check_constraint(
            f"ck_{table}_overlap",
            table,
            "overlap IS NULL OR (source = 'xero' AND overlap IN ('pending', 'duplicate'))",
        )
    op.create_table(
        "crm_sale_overlaps",
        sa.Column("id", uuid, primary_key=True),
        sa.Column("org_id", uuid, sa.ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False),
        *(
            sa.Column(name, uuid, sa.ForeignKey(target, ondelete="CASCADE"), nullable=True)
            for name, target in PAIR.items()
        ),
        sa.Column("status", sa.String(10), nullable=False),
        sa.Column("evidence", JSONB, nullable=False),
        sa.Column("same_xero_total", sa.Numeric(18, 4), nullable=True),
        sa.Column("same_bize_total", sa.Numeric(18, 4), nullable=True),
        sa.Column("found_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("decided_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("decided_by", uuid, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.CheckConstraint(
            "status IN ('pending', 'duplicate', 'distinct', 'closed')", name="ck_crm_sale_overlaps_status"
        ),
        sa.CheckConstraint(
            "(xero_invoice_id IS NOT NULL AND bize_invoice_id IS NOT NULL"
            " AND xero_credit_note_id IS NULL AND bize_credit_note_id IS NULL)"
            " OR (xero_invoice_id IS NULL AND bize_invoice_id IS NULL"
            " AND xero_credit_note_id IS NOT NULL AND bize_credit_note_id IS NOT NULL)",
            name="ck_crm_sale_overlaps_pair",
        ),
    )
    op.create_index("ix_crm_sale_overlaps_org_id", "crm_sale_overlaps", ["org_id"])
    op.create_index("ix_crm_sale_overlaps_org_status", "crm_sale_overlaps", ["org_id", "status"])
    for name in PAIR:
        op.create_index(
            f"uq_crm_sale_overlaps_{name}",
            "crm_sale_overlaps",
            ["org_id", name],
            unique=True,
            postgresql_where=sa.text("status IN ('pending', 'duplicate')"),
        )


def downgrade():
    held = op.get_bind().execute(sa.text(HELD)).scalar()
    if held:
        raise RuntimeError(
            f"{held} Xero document(s) are held because Biz-E has the same sale. Without this column they would "
            "count twice. Settle them first."
        )
    op.drop_table("crm_sale_overlaps")
    for table in DOCUMENTS:
        op.drop_constraint(f"ck_{table}_overlap", table)
        op.drop_column(table, "overlap")
