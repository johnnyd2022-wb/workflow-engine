"""Opt-in sharing of customer contact details with assistants.

Downgrade drops the preference. Upgrading again requires a fresh opt-in.
"""

import sqlalchemy as sa
from alembic import op

revision = "mcp_share_contacts_001"
down_revision = "hub_product_001"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "mcp_org_settings",
        sa.Column("share_customer_contacts", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade():
    op.drop_column("mcp_org_settings", "share_customer_contacts")
