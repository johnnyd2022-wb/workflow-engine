"""When somebody finished setting up a Xero connection (SALES-NX-ONBOARD).

``xero_tenants.setup_finished_at``: NULL until the steps after connecting are done, so the setup page can be
left and picked up again. Every connection that exists already is in use, so it counts as finished and nobody
is asked to set it up again.

Revision ID: sales_nx_onboard_001
Revises: sales_nx_connect_001
"""

import sqlalchemy as sa
from alembic import op

revision = "sales_nx_onboard_001"
down_revision = "sales_nx_connect_001"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("xero_tenants", sa.Column("setup_finished_at", sa.TIMESTAMP(timezone=True), nullable=True))
    op.execute("UPDATE xero_tenants SET setup_finished_at = now()")


def downgrade():
    op.drop_column("xero_tenants", "setup_finished_at")
