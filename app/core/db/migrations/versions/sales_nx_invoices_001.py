"""Native Biz-E invoices (spec sales_without_xero, SALES-NX-INVOICES).

`xero_invoices` gains a `source` ('xero' | 'bize'; every existing row is backfilled to 'xero' by the
column's server default, founder decision 1), a nullable `xero_tenant_id` (still required for Xero
rows by CHECK), lifecycle columns, and a per-org unique index on Biz-E numbers. Lines gain an
optional product (`product_mapping_id`, composite FK so a line can't point at another org's
mapping). New: `sales_invoice_settings` (one row per org: identity and numbering).
Biz-E invoices are never sent to Xero (founder decision 1, 2026-12-16): no push columns.

Additive only. Downgrade refuses while any Biz-E invoice exists.

Revision ID: sales_nx_invoices_001
Revises: merge_packsize_contacts_001
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "sales_nx_invoices_001"
down_revision = "merge_packsize_contacts_001"
branch_labels = None
depends_on = None


def upgrade():
    # A constant server default is catalogue-only in Postgres 11+: existing rows read 'xero', no rewrite.
    op.add_column("xero_invoices", sa.Column("source", sa.String(10), nullable=False, server_default="xero"))
    op.add_column("xero_invoices", sa.Column("authorised_at", sa.TIMESTAMP(timezone=True), nullable=True))
    op.add_column(
        "xero_invoices",
        sa.Column("authorised_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
    )
    op.add_column("xero_invoices", sa.Column("voided_at", sa.TIMESTAMP(timezone=True), nullable=True))
    # Marked paid by hand (founder decision 4): when, and by whom. The invoice is read-only after.
    op.add_column("xero_invoices", sa.Column("paid_marked_at", sa.TIMESTAMP(timezone=True), nullable=True))
    op.add_column(
        "xero_invoices",
        sa.Column("paid_marked_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
    )
    op.alter_column("xero_invoices", "xero_tenant_id", existing_type=sa.String(100), nullable=True)
    # Every existing row is a Xero row with a tenant, so both checks hold on upgrade.
    op.create_check_constraint("ck_xero_invoices_source", "xero_invoices", "source IN ('xero', 'bize')")
    op.create_check_constraint(
        "ck_xero_invoices_tenant_unless_bize", "xero_invoices", "source = 'bize' OR xero_tenant_id IS NOT NULL"
    )
    op.create_index(
        "uq_xero_invoices_org_bize_number",
        "xero_invoices",
        ["org_id", "invoice_number"],
        unique=True,
        postgresql_where=sa.text("source = 'bize' AND invoice_number IS NOT NULL"),
    )

    op.add_column("xero_invoice_line_items", sa.Column("product_mapping_id", UUID(as_uuid=True), nullable=True))
    # NO ACTION (checked at statement end), not RESTRICT: a mapping on a line still can't be deleted,
    # and deleting a whole org cascades to both tables without tripping over the order.
    op.create_foreign_key(
        "fk_xero_invoice_line_org_mapping",
        "xero_invoice_line_items",
        "product_mappings",
        ["org_id", "product_mapping_id"],
        ["org_id", "id"],
    )
    op.create_index(
        "ix_xero_invoice_line_items_product_mapping_id",
        "xero_invoice_line_items",
        ["product_mapping_id"],
        postgresql_where=sa.text("product_mapping_id IS NOT NULL"),
    )

    op.create_table(
        "sales_invoice_settings",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "org_id", UUID(as_uuid=True), sa.ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("legal_name", sa.String(255), nullable=True),
        sa.Column("trading_name", sa.String(255), nullable=True),
        sa.Column("gst_registered", sa.Boolean(), nullable=True),
        sa.Column("gst_number", sa.String(20), nullable=True),
        sa.Column("address", sa.Text(), nullable=True),
        sa.Column("email", sa.String(255), nullable=True),
        sa.Column("phone", sa.String(50), nullable=True),
        sa.Column("payment_instructions", sa.Text(), nullable=True),
        sa.Column("footer_note", sa.Text(), nullable=True),
        sa.Column("number_prefix", sa.String(10), nullable=False, server_default="BZ-"),
        sa.Column("next_number", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("default_due_days", sa.Integer(), nullable=True),
        sa.Column("logo", sa.LargeBinary(), nullable=True),
        sa.Column("logo_mime", sa.String(20), nullable=True),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("updated_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.UniqueConstraint("org_id", name="uq_sales_invoice_settings_org"),
        sa.CheckConstraint("next_number >= 1", name="ck_sales_invoice_settings_next_number"),
        sa.CheckConstraint(
            "default_due_days IS NULL OR default_due_days BETWEEN 0 AND 365",
            name="ck_sales_invoice_settings_due_days",
        ),
    )


def downgrade():
    conn = op.get_bind()
    bize = conn.execute(sa.text("SELECT count(*) FROM xero_invoices WHERE source = 'bize'")).scalar()
    if bize:
        # Restoring NOT NULL on xero_tenant_id would need these invoices deleted or a tenant invented;
        # neither is a downgrade's call.
        raise RuntimeError(
            f"{bize} invoice(s) were issued in Biz-E. Remove them (and their stock allocations) before "
            "downgrading sales_nx_invoices_001."
        )
    op.drop_table("sales_invoice_settings")
    op.drop_index("ix_xero_invoice_line_items_product_mapping_id", table_name="xero_invoice_line_items")
    op.drop_constraint("fk_xero_invoice_line_org_mapping", "xero_invoice_line_items", type_="foreignkey")
    op.drop_column("xero_invoice_line_items", "product_mapping_id")
    op.drop_index("uq_xero_invoices_org_bize_number", table_name="xero_invoices")
    op.drop_constraint("ck_xero_invoices_tenant_unless_bize", "xero_invoices", type_="check")
    op.drop_constraint("ck_xero_invoices_source", "xero_invoices", type_="check")
    op.alter_column("xero_invoices", "xero_tenant_id", existing_type=sa.String(100), nullable=False)
    for column in ("paid_marked_by", "paid_marked_at", "voided_at", "authorised_by", "authorised_at", "source"):
        op.drop_column("xero_invoices", column)
