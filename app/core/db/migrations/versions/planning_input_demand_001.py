"""What planned batches need from another workflow, as planning demand (S2S-PLAN-INTERMEDIATES-DEMAND).

``planning_demands.source`` may now be 'input'. No existing row changes. Downgrade refuses while such demand
exists, as planning_sales_demand_001 does, so it never loses where a planned batch came from.

Revision ID: planning_input_demand_001
Revises: planning_sales_demand_001
"""

from alembic import op
from sqlalchemy import text

revision = "planning_input_demand_001"
down_revision = "planning_sales_demand_001"
branch_labels = None
depends_on = None

NAME, TABLE = "ck_planning_demand_source", "planning_demands"


def upgrade():
    op.drop_constraint(NAME, TABLE, type_="check")
    op.create_check_constraint(NAME, TABLE, "source IN ('manual', 'contract', 'forecast', 'sale', 'input')")


def downgrade():
    if op.get_bind().execute(text("SELECT 1 FROM planning_demands WHERE source = 'input' LIMIT 1")).first():
        raise RuntimeError("Demand from planned batches is recorded; downgrading would lose where it came from")
    op.drop_constraint(NAME, TABLE, type_="check")
    op.create_check_constraint(NAME, TABLE, "source IN ('manual', 'contract', 'forecast', 'sale')")
