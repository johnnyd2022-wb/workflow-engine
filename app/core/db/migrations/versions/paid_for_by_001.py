"""Who paid for stock as it is added (WB LIVE-COGS-PAIDBY).

Revision ID: paid_for_by_001
Revises: not_alcohol_products_001

Two new tables: the short list of payers a business sets up (``paid_for_choices``) and who paid for each
delivery of stock (``stock_receipt_payers``, one row per ``cost_flows`` receipt). Nothing existing changes.
Downgrade refuses while either holds rows: a person typed them and there is no other copy.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "paid_for_by_001"
down_revision = "not_alcohol_products_001"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "paid_for_choices",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("org_id", UUID, sa.ForeignKey("organisations.id"), nullable=False),
        sa.Column("name", sa.String(60), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("org_id", "id", name="uq_paid_for_choices_org_id"),
        sa.CheckConstraint("length(btrim(name)) BETWEEN 1 AND 60", name="ck_paid_for_choices_name"),
    )
    op.create_index("ix_paid_for_choices_org_id", "paid_for_choices", ["org_id"])
    op.create_index(
        "uq_paid_for_choices_active_name",
        "paid_for_choices",
        ["org_id", sa.text("lower(btrim(name))")],
        unique=True,
        postgresql_where=sa.text("is_active"),
    )
    op.create_table(
        "stock_receipt_payers",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("org_id", UUID, sa.ForeignKey("organisations.id"), nullable=False),
        sa.Column("cost_flow_id", UUID, nullable=False),
        sa.Column("choice_id", UUID, nullable=False),
        sa.Column("recorded_by_user_id", UUID, nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("org_id", "cost_flow_id", name="uq_stock_receipt_payers_receipt"),
        sa.ForeignKeyConstraint(
            ["org_id", "cost_flow_id"],
            ["cost_flows.org_id", "cost_flows.id"],
            name="fk_stock_receipt_payers_receipt",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "choice_id"],
            ["paid_for_choices.org_id", "paid_for_choices.id"],
            name="fk_stock_receipt_payers_choice",
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "recorded_by_user_id"],
            ["users.org_id", "users.id"],
            name="fk_stock_receipt_payers_recorder",
            ondelete="SET NULL (recorded_by_user_id)",
        ),
    )
    op.create_index("ix_stock_receipt_payers_org_id", "stock_receipt_payers", ["org_id"])
    op.create_index("ix_stock_receipt_payers_choice", "stock_receipt_payers", ["org_id", "choice_id"])


def downgrade():
    bind = op.get_bind()
    # Every payer names a stored choice, so an empty paid_for_choices means both tables are empty.
    if bind.execute(sa.text("SELECT 1 FROM paid_for_choices LIMIT 1")).first():
        raise RuntimeError("paid_for_choices contains rows; downgrading would lose them")
    op.drop_index("ix_stock_receipt_payers_choice", table_name="stock_receipt_payers")
    op.drop_index("ix_stock_receipt_payers_org_id", table_name="stock_receipt_payers", if_exists=True)
    op.drop_table("stock_receipt_payers")
    op.drop_index("uq_paid_for_choices_active_name", table_name="paid_for_choices")
    op.drop_index("ix_paid_for_choices_org_id", table_name="paid_for_choices", if_exists=True)
    op.drop_table("paid_for_choices")
