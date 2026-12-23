"""BILLING-INVOICES: what each customer pays Biz-E, and the invoice made for each period.

Additive. Downgrade drops both tables (the invoices themselves stay in xero_invoices)."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "billing_001"
down_revision = "sales_nx_credits_003"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "org_billing",
        sa.Column(
            "org_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organisations.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("plan_name", sa.String(100), nullable=True),
        sa.Column("price", sa.Numeric(12, 2), nullable=True),
        sa.Column("period", sa.String(10), nullable=False, server_default="month"),
        sa.Column("next_invoice_on", sa.Date(), nullable=True),
        sa.Column("billing_day", sa.Integer(), nullable=True),
        sa.Column("contact_name", sa.String(255), nullable=True),
        sa.Column("contact_email", sa.String(255), nullable=True),
        sa.Column(
            "issuer_contact_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("xero_contacts.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("updated_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.CheckConstraint("period IN ('month', 'year')", name="ck_org_billing_period"),
        sa.CheckConstraint("price IS NULL OR price >= 0", name="ck_org_billing_price"),
        sa.CheckConstraint("billing_day IS NULL OR billing_day BETWEEN 1 AND 31", name="ck_org_billing_day"),
        sa.CheckConstraint(
            "next_invoice_on IS NULL OR (plan_name IS NOT NULL AND price > 0 AND billing_day IS NOT NULL)",
            name="ck_org_billing_next_needs_plan",
        ),
        sa.UniqueConstraint("issuer_contact_id", name="uq_org_billing_issuer_contact"),
    )
    op.create_table(
        "org_billing_invoices",
        sa.Column(
            "org_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organisations.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("period_start", sa.Date(), primary_key=True),
        sa.Column("period_end", sa.Date(), nullable=False),
        sa.Column(
            "invoice_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("xero_invoices.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False),
    )


def downgrade():
    op.drop_table("org_billing_invoices")
    op.drop_table("org_billing")
