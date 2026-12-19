"""Optional workflow output link on Hub offers. Downgrade removes link preferences."""

import sqlalchemy as sa
from alembic import op

revision = "hub_product_001"
down_revision = "planning_lot_links_001"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("hub_offers", sa.Column("product_output_id", sa.UUID(), nullable=True))
    op.add_column("hub_offers", sa.Column("stock_visibility", sa.String(10), nullable=True))
    op.add_column("hub_offers", sa.Column("empty_action", sa.String(10), nullable=True))


def downgrade():
    for column in ("empty_action", "stock_visibility", "product_output_id"):
        op.drop_column("hub_offers", column)
