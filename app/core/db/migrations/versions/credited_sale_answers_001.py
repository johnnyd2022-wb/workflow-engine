"""Whether the goods of a sale credited before it took any stock went out (WB CRM-MATCH-CREDITED-SALE).

Adds one empty table and changes no rows. Downgrade drops the table, and the answers in it.

Revision ID: credited_sale_answers_001
Revises: sales_channel_sites_001
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "credited_sale_answers_001"
down_revision = "sales_channel_sites_001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "crm_credited_sale_answers",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", UUID(as_uuid=True), sa.ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("xero_invoice_id", sa.String(100), nullable=False),
        sa.Column("xero_line_key", sa.String(160), nullable=False),
        sa.Column("units_sold", sa.Numeric(18, 4), nullable=False),
        sa.Column("units_credited", sa.Numeric(18, 4), nullable=False),
        sa.Column("units_not_sent", sa.Numeric(18, 4), nullable=False),
        sa.Column("answered_by", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("updated_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.UniqueConstraint("org_id", "xero_invoice_id", "xero_line_key", name="uq_credited_sale_answer_line"),
        sa.CheckConstraint(
            "units_not_sent >= 0 AND units_not_sent <= units_credited AND units_credited <= units_sold",
            name="ck_credited_sale_answer_units",
        ),
    )


def downgrade() -> None:
    op.drop_table("crm_credited_sale_answers")
