"""Sales waiting for stock as planning demand (S2S-PLAN-DEMAND).

``planning_demands.source`` may now be 'sale': one demand per product for approved sales that no stock has
been taken for yet. ``planning_demands.sale_lines`` (null on every other source) remembers which invoice
lines it counts and which a person dismissed by cancelling it. No existing row changes. Downgrade refuses while such demand exists,
as planning_demand_sources_001 does, so it never loses where a planned batch came from.

Revision ID: planning_sales_demand_001
Revises: google_second_factor_001
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy import text
from sqlalchemy.dialects import postgresql

revision = "planning_sales_demand_001"
down_revision = "google_second_factor_001"
branch_labels = None
depends_on = None

NAME, TABLE = "ck_planning_demand_source", "planning_demands"


def upgrade():
    op.drop_constraint(NAME, TABLE, type_="check")
    op.create_check_constraint(NAME, TABLE, "source IN ('manual', 'contract', 'forecast', 'sale')")
    op.add_column(TABLE, sa.Column("sale_lines", postgresql.JSONB(), nullable=True))


def downgrade():
    if op.get_bind().execute(text("SELECT 1 FROM planning_demands WHERE source = 'sale' LIMIT 1")).first():
        raise RuntimeError("Sales demand is recorded; downgrading would lose where it came from")
    op.drop_column(TABLE, "sale_lines")
    op.drop_constraint(NAME, TABLE, type_="check")
    op.create_check_constraint(NAME, TABLE, "source IN ('manual', 'contract', 'forecast')")
