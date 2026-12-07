"""NAMEID-STOCKTAKE-PLACES: the stocktake's own places are found by kind, never by name.

Revision ID: nameid_stocktake_places_001
Revises: nameid_return_contact_fill_001
Create Date: 2026-12-07

A stocktake writes off stock it can't find into two places of its own, "Removed without a sale
record" and "Unaccounted loss", both outside the licensed area so the write-off is a dutiable
removal. Until now it found them by ``StockLocation.name``, so a person's own place of that name
(perhaps inside the licensed area) received the stock, and renaming the place made a second one
(wb NAMEID-STOCKTAKE-PLACES, audit F5).

This revision:

- adds ``stock_locations.system_kind`` (nullable): ``stocktake_removed`` or ``stocktake_loss``
  on the stocktake's places, NULL on every place a person makes;
- adds the partial unique index ``uq_stock_locations_org_system_kind`` on
  ``(org_id, system_kind) WHERE system_kind IS NOT NULL``: one place of each kind per organisation;
- adds ``ck_stock_locations_system_kind``: a system place is one of the two kinds and is never
  inside the licensed area;
- indexes both ends of stock transfers for following a lot's recorded moves.
Legacy places are marked by the separate backfill revision ``nameid_stocktake_places_002``.

Additive and reversible: the downgrade drops the constraint, the index and the column, which
holds nothing but what the backfill and later stocktakes wrote.
"""

import sqlalchemy as sa
from alembic import op

revision = "nameid_stocktake_places_001"
down_revision = "nameid_return_contact_fill_001"
branch_labels = None
depends_on = None

TABLE = "stock_locations"
INDEX = "uq_stock_locations_org_system_kind"
CHECK = "ck_stock_locations_system_kind"
TRANSFER_INDEXES = {"ix_stock_transfers_org_from_item": "from_item_id", "ix_stock_transfers_org_to_item": "to_item_id"}


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("system_kind", sa.String(length=32), nullable=True))
    op.create_check_constraint(
        CHECK,
        TABLE,
        "system_kind IS NULL OR (system_kind IN ('stocktake_removed', 'stocktake_loss') "
        "AND inside_licensed_area = false)",
    )
    op.create_index(
        INDEX,
        TABLE,
        ["org_id", "system_kind"],
        unique=True,
        postgresql_where=sa.text("system_kind IS NOT NULL"),
    )
    for index, column in TRANSFER_INDEXES.items():
        op.create_index(index, "stock_transfers", ["org_id", column])


def downgrade() -> None:
    for index in TRANSFER_INDEXES:
        op.drop_index(index, table_name="stock_transfers")
    op.drop_index(INDEX, table_name=TABLE)
    op.drop_constraint(CHECK, TABLE, type_="check")
    op.drop_column(TABLE, "system_kind")
