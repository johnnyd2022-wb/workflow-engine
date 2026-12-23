"""S2S 7.2b: who owns the finished goods a contract order makes.

Additive. Every existing order stays the producer's, so nothing changes until someone chooses."""

import sqlalchemy as sa
from alembic import op

revision = "contract_goods_owner_001"
down_revision = "planning_input_demand_001"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "contract_orders",
        sa.Column("finished_goods_owner", sa.String(20), nullable=False, server_default="producer"),
    )
    op.create_check_constraint(
        "ck_contract_order_goods_owner", "contract_orders", "finished_goods_owner IN ('producer','customer')"
    )


def downgrade():
    op.drop_constraint("ck_contract_order_goods_owner", "contract_orders", type_="check")
    op.drop_column("contract_orders", "finished_goods_owner")
