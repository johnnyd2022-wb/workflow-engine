"""Sales waiting for stock as planning demand (S2S-PLAN-DEMAND).

``planning_demands.source`` may now be 'sale': one demand per product for approved sales that no stock has
been taken for yet. A check constraint changes; no row does. Downgrade refuses while such demand exists,
as planning_demand_sources_001 does, so it never loses where a planned batch came from.

Revision ID: planning_sales_demand_001
Revises: billing_001
"""

from alembic import op
from sqlalchemy import text

revision = "planning_sales_demand_001"
down_revision = "billing_001"
branch_labels = None
depends_on = None

NAME, TABLE = "ck_planning_demand_source", "planning_demands"


def upgrade():
    op.drop_constraint(NAME, TABLE, type_="check")
    op.create_check_constraint(NAME, TABLE, "source IN ('manual', 'contract', 'forecast', 'sale')")


def downgrade():
    if op.get_bind().execute(text("SELECT 1 FROM planning_demands WHERE source = 'sale' LIMIT 1")).first():
        raise RuntimeError("Sales demand is recorded; downgrading would lose where it came from")
    op.drop_constraint(NAME, TABLE, type_="check")
    op.create_check_constraint(NAME, TABLE, "source IN ('manual', 'contract', 'forecast')")
