"""Which site each sales channel (a Xero tracking option) ships from (WB S2S-SITES-PER-SITE).

Adds one empty table and changes no rows: until somebody links an option, every sale takes stock from the main
site, as before. Downgrade drops the table, and the links in it.

Revision ID: sales_channel_sites_001
Revises: admin_billing_invoices_001
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "sales_channel_sites_001"
down_revision = "admin_billing_invoices_001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "crm_sales_channel_sites",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", UUID(as_uuid=True), sa.ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("tracking_option_id", sa.String(64), nullable=False),
        sa.Column("category_name", sa.String(255), nullable=False),
        sa.Column("option_name", sa.String(255), nullable=False),
        sa.Column("site_id", UUID(as_uuid=True), nullable=False),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("updated_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.UniqueConstraint("org_id", "tracking_option_id", name="uq_sales_channel_site_option"),
        sa.ForeignKeyConstraint(
            ["org_id", "site_id"], ["sites.org_id", "sites.id"], name="fk_sales_channel_site", ondelete="CASCADE"
        ),
    )


def downgrade() -> None:
    op.drop_table("crm_sales_channel_sites")
