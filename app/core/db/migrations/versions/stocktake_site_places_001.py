"""One stocktake write-off place of each kind per site, not per organisation (S2S-SITES-WRITEOFF).

Written-off stock keeps its site, so each site needs its own place to hold it. Places with no site
(an organisation that never switched on multiple sites) still count as one: NULLS NOT DISTINCT.

Downgrade refuses, rather than moving anything, while an organisation has a kind at two sites.

Revision ID: stocktake_site_places_001
Revises: portal_approval_subject_001
"""

from alembic import op
from sqlalchemy import text

revision = "stocktake_site_places_001"
down_revision = "portal_approval_subject_001"
branch_labels = None
depends_on = None

OLD, NEW = "uq_stock_locations_org_system_kind", "uq_stock_locations_site_system_kind"


def upgrade():
    op.create_index(
        NEW,
        "stock_locations",
        ["org_id", "site_id", "system_kind"],
        unique=True,
        postgresql_where=text("system_kind IS NOT NULL"),
        postgresql_nulls_not_distinct=True,
    )
    op.drop_index(OLD, table_name="stock_locations")


def downgrade():
    shared = (
        op.get_bind()
        .execute(
            text(
                "SELECT org_id FROM stock_locations WHERE system_kind IS NOT NULL "
                "GROUP BY org_id, system_kind HAVING count(*) > 1 LIMIT 1"
            )
        )
        .first()
    )
    if shared is not None:
        raise RuntimeError(
            f"Organisation {shared.org_id} has stocktake write-off places at more than one site; "
            "their stock history must be kept, so this cannot be downgraded"
        )
    op.create_index(
        OLD,
        "stock_locations",
        ["org_id", "system_kind"],
        unique=True,
        postgresql_where=text("system_kind IS NOT NULL"),
    )
    op.drop_index(NEW, table_name="stock_locations")
