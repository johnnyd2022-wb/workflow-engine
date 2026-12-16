"""Invoice items for Biz-E invoices (spec sales_without_xero, founder decision 5, SALES-NX-ITEMS).

New ``sales_invoice_items``: per org, an item code (unique, case ignored), description, unit price
(GST exclusive), GST or not, and an optional product (composite FK to the org's own
``product_mappings`` row). Invoice lines gain an optional ``invoice_item_id`` (composite FK, so a
line can only name its own org's item; NO ACTION, so an item on a line is archived, never deleted).

Additive only. Downgrade refuses while any invoice line names an item (dropping the column would
silently forget which item each line was picked from) or any item is saved, archived ones included.
It locks both tables before checking, so nothing can be saved between the checks and the drop.

Revision ID: sales_nx_items_001
Revises: sales_nx_invoices_002
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "sales_nx_items_001"
down_revision = "sales_nx_invoices_002"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "sales_invoice_items",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", UUID(as_uuid=True), sa.ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("code", sa.String(30), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("unit_price", sa.Numeric(18, 4), nullable=False),
        sa.Column("gst", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("product_mapping_id", UUID(as_uuid=True), nullable=True),
        sa.Column("archived_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("created_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("updated_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.UniqueConstraint("org_id", "id", name="uq_sales_invoice_items_org_id"),
        # NO ACTION: a product on an item can't be deleted (turn it off instead); deleting a whole org
        # cascades to both tables without tripping over the order.
        sa.ForeignKeyConstraint(
            ["org_id", "product_mapping_id"],
            ["product_mappings.org_id", "product_mappings.id"],
            name="fk_sales_invoice_items_org_mapping",
        ),
        sa.CheckConstraint("unit_price >= 0", name="ck_sales_invoice_items_price"),
        sa.CheckConstraint("length(btrim(code)) > 0", name="ck_sales_invoice_items_code"),
    )
    op.create_index("ix_sales_invoice_items_org_id", "sales_invoice_items", ["org_id"])
    op.create_index(
        "uq_sales_invoice_items_org_code",
        "sales_invoice_items",
        ["org_id", sa.text("lower(code)")],
        unique=True,
    )

    op.add_column("xero_invoice_line_items", sa.Column("invoice_item_id", UUID(as_uuid=True), nullable=True))
    op.create_foreign_key(
        "fk_xero_invoice_line_org_invoice_item",
        "xero_invoice_line_items",
        "sales_invoice_items",
        ["org_id", "invoice_item_id"],
        ["org_id", "id"],
    )
    op.create_index(
        "ix_xero_invoice_line_items_invoice_item_id",
        "xero_invoice_line_items",
        ["invoice_item_id"],
        postgresql_where=sa.text("invoice_item_id IS NOT NULL"),
    )


def downgrade():
    conn = op.get_bind()
    # Both guards below are only true while nothing can write: an item saved, or a line pointed at
    # one, between a count and the DROP would be dropped with the table. Take the locks the DDL takes
    # anyway before counting, so a save started now waits and then fails on the missing table instead
    # of committing into it; the locks last until the migration's transaction ends. A busy app makes
    # the downgrade fail fast rather than queue every request behind it.
    conn.execute(sa.text("SET LOCAL lock_timeout = '10s'"))
    conn.execute(sa.text("LOCK TABLE sales_invoice_items, xero_invoice_line_items IN ACCESS EXCLUSIVE MODE"))
    used = conn.execute(
        sa.text("SELECT count(*) FROM xero_invoice_line_items WHERE invoice_item_id IS NOT NULL")
    ).scalar()
    if used:
        raise RuntimeError(
            f"{used} invoice line(s) were picked from invoice items. Clear invoice_item_id on them before "
            "downgrading sales_nx_items_001."
        )
    # A catalog saved before its first invoice (archived items too) is settings someone typed in:
    # dropping the table would lose it for good, and upgrading again brings back an empty one.
    saved = conn.execute(sa.text("SELECT count(*) FROM sales_invoice_items")).scalar()
    if saved:
        raise RuntimeError(
            f"{saved} invoice item(s) are saved in Sales settings, archived ones included. Export and "
            "delete them before downgrading sales_nx_items_001."
        )
    op.drop_index("ix_xero_invoice_line_items_invoice_item_id", table_name="xero_invoice_line_items")
    op.drop_constraint("fk_xero_invoice_line_org_invoice_item", "xero_invoice_line_items", type_="foreignkey")
    op.drop_column("xero_invoice_line_items", "invoice_item_id")
    op.drop_table("sales_invoice_items")
