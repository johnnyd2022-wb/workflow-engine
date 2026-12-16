"""Credit notes issued in Biz-E (spec sales_without_xero, SALES-NX-CREDITS).

`xero_credit_notes` gains a `source` ('xero' | 'bize'; every existing row is backfilled to 'xero' by
the column's server default, founder decision 1), a nullable `xero_tenant_id` (still required for
Xero rows by CHECK), the Biz-E customer (`contact_id`) and credited invoice (`invoice_id`), lifecycle
columns, and a per-org unique index on Biz-E numbers. Lines gain their GST (`tax_type`,
`tax_amount`). `sales_invoice_settings` gains the credit-note number sequence (`CN-`, F2).
Biz-E credit notes are never sent to Xero (founder decision 1).

Additive only. Downgrade refuses while any Biz-E credit note exists.

Revision ID: sales_nx_credits_001
Revises: sales_nx_invoices_002
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "sales_nx_credits_001"
down_revision = "sales_nx_invoices_002"
branch_labels = None
depends_on = None


def upgrade():
    # A constant server default is catalogue-only in Postgres 11+: existing rows read 'xero', no rewrite.
    op.add_column("xero_credit_notes", sa.Column("source", sa.String(10), nullable=False, server_default="xero"))
    op.add_column(
        "xero_credit_notes",
        sa.Column(
            "contact_id", UUID(as_uuid=True), sa.ForeignKey("xero_contacts.id", ondelete="SET NULL"), nullable=True
        ),
    )
    # NO ACTION: an invoice with a credit note against it can't be deleted (only drafts are, and a
    # draft is never credited).
    op.add_column(
        "xero_credit_notes",
        sa.Column("invoice_id", UUID(as_uuid=True), sa.ForeignKey("xero_invoices.id"), nullable=True),
    )
    op.add_column("xero_credit_notes", sa.Column("reference", sa.String(255), nullable=True))
    op.add_column("xero_credit_notes", sa.Column("authorised_at", sa.TIMESTAMP(timezone=True), nullable=True))
    op.add_column(
        "xero_credit_notes",
        sa.Column("authorised_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
    )
    op.add_column("xero_credit_notes", sa.Column("voided_at", sa.TIMESTAMP(timezone=True), nullable=True))
    op.alter_column("xero_credit_notes", "xero_tenant_id", existing_type=sa.String(100), nullable=True)
    # Every existing row is a Xero row with a tenant, so both checks hold on upgrade.
    op.create_check_constraint("ck_xero_credit_notes_source", "xero_credit_notes", "source IN ('xero', 'bize')")
    op.create_check_constraint(
        "ck_xero_credit_notes_tenant_unless_bize",
        "xero_credit_notes",
        "source = 'bize' OR xero_tenant_id IS NOT NULL",
    )
    op.create_index(
        "uq_xero_credit_notes_org_bize_number",
        "xero_credit_notes",
        ["org_id", "number"],
        unique=True,
        postgresql_where=sa.text("source = 'bize' AND number IS NOT NULL"),
    )
    op.create_index(
        "ix_xero_credit_notes_invoice_id",
        "xero_credit_notes",
        ["invoice_id"],
        postgresql_where=sa.text("invoice_id IS NOT NULL"),
    )

    op.add_column("xero_credit_note_lines", sa.Column("tax_type", sa.String(20), nullable=True))
    op.add_column("xero_credit_note_lines", sa.Column("tax_amount", sa.Numeric(18, 4), nullable=True))

    op.add_column(
        "sales_invoice_settings",
        sa.Column("credit_note_prefix", sa.String(10), nullable=False, server_default="CN-"),
    )
    op.add_column(
        "sales_invoice_settings",
        sa.Column("next_credit_note_number", sa.Integer(), nullable=False, server_default="1"),
    )
    op.create_check_constraint(
        "ck_sales_invoice_settings_next_credit_note_number",
        "sales_invoice_settings",
        "next_credit_note_number >= 1",
    )


def downgrade():
    conn = op.get_bind()
    bize = conn.execute(sa.text("SELECT count(*) FROM xero_credit_notes WHERE source = 'bize'")).scalar()
    if bize:
        # Restoring NOT NULL on xero_tenant_id would need these credit notes deleted or a tenant
        # invented; neither is a downgrade's call.
        raise RuntimeError(
            f"{bize} credit note(s) were issued in Biz-E. Remove them (and any returns recorded against "
            "them) before downgrading sales_nx_credits_001."
        )
    op.drop_constraint("ck_sales_invoice_settings_next_credit_note_number", "sales_invoice_settings", type_="check")
    op.drop_column("sales_invoice_settings", "next_credit_note_number")
    op.drop_column("sales_invoice_settings", "credit_note_prefix")
    op.drop_column("xero_credit_note_lines", "tax_amount")
    op.drop_column("xero_credit_note_lines", "tax_type")
    op.drop_index("ix_xero_credit_notes_invoice_id", table_name="xero_credit_notes")
    op.drop_index("uq_xero_credit_notes_org_bize_number", table_name="xero_credit_notes")
    op.drop_constraint("ck_xero_credit_notes_tenant_unless_bize", "xero_credit_notes", type_="check")
    op.drop_constraint("ck_xero_credit_notes_source", "xero_credit_notes", type_="check")
    op.alter_column("xero_credit_notes", "xero_tenant_id", existing_type=sa.String(100), nullable=False)
    for column in ("voided_at", "authorised_by", "authorised_at", "reference", "invoice_id", "contact_id", "source"):
        op.drop_column("xero_credit_notes", column)
