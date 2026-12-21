"""Where new invoices are issued: Xero or Biz-E (founder decision 9, SALES-NX-ROUTING).

New ``sales_invoice_routing``: one row per org holding the choice made in Sales settings
("Issue invoices in: Xero | Biz-E | ask each time"). Additive only. This migration writes no rows, so every org keeps
the default (Xero while connected, Biz-E otherwise), which is today's behaviour.

The downgrade refuses while any org has made a choice. Dropping the choice would quietly send an org
that chose Biz-E back to issuing in Xero.

Revision ID: sales_nx_routing_001
Revises: sales_nx_invoices_002
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "sales_nx_routing_001"
down_revision = "sales_nx_invoices_002"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "sales_invoice_routing",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", UUID(as_uuid=True), sa.ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("issue_invoices_in", sa.String(10), nullable=True),
        sa.Column("connect_prompt_answered_for", sa.String(100), nullable=True),
        sa.Column("updated_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("updated_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.UniqueConstraint("org_id", name="uq_sales_invoice_routing_org"),
        sa.CheckConstraint(
            "issue_invoices_in IS NULL OR issue_invoices_in IN ('xero', 'bize', 'ask')",
            name="ck_sales_invoice_routing_issue_in",
        ),
    )


def downgrade():
    conn = op.get_bind()
    chosen = conn.execute(
        sa.text("SELECT count(*) FROM sales_invoice_routing WHERE issue_invoices_in IS NOT NULL")
    ).scalar()
    if chosen:
        raise RuntimeError(
            f"{chosen} organisation(s) chose where their invoices are issued. Dropping the table would "
            "quietly change where their next invoice goes. Clear the choices first."
        )
    op.drop_table("sales_invoice_routing")
