"""Which site a stocktake counted, and which stock records each reason wrote (S2S-SITES-PER-SITE).

A NULL site means the whole business: every stocktake so far, and every one while multiple sites are
off. NULL stock records mean the reason was given before they were kept. No rows change.

Revision ID: stocktake_sites_001
Revises: stocktake_site_places_001
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "stocktake_sites_001"
down_revision = "stocktake_site_places_001"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("stocktakes", sa.Column("site_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.create_foreign_key(
        "fk_stocktakes_org_site", "stocktakes", "sites", ["org_id", "site_id"], ["org_id", "id"], ondelete="RESTRICT"
    )
    op.create_index("ix_stocktakes_org_site", "stocktakes", ["org_id", "site_id"])
    op.add_column("stocktake_resolutions", sa.Column("stock_records", postgresql.ARRAY(sa.Text()), nullable=True))
    op.add_column(
        "stocktake_resolutions", sa.Column("before_recount", sa.Boolean(), nullable=False, server_default="false")
    )


def downgrade():
    # Without the site, a count of one site would read as a count of the whole business.
    if op.get_bind().execute(sa.text("SELECT 1 FROM stocktakes WHERE site_id IS NOT NULL LIMIT 1")).first():
        raise RuntimeError("Stocktakes of a single site exist, so this cannot be downgraded")
    op.drop_column("stocktake_resolutions", "before_recount")
    op.drop_column("stocktake_resolutions", "stock_records")
    op.drop_index("ix_stocktakes_org_site", table_name="stocktakes")
    op.drop_constraint("fk_stocktakes_org_site", "stocktakes", type_="foreignkey")
    op.drop_column("stocktakes", "site_id")
