"""NAMEID-FIFO: say which workflow output each product mapping and finished lot is, where it's certain.

Revision ID: nameid_fifo_backfill_001
Revises: merge_img_xero_heads_001
Create Date: 2026-12-02

Sales now draw finished stock by the workflow output it was made from
(``inventory_items.source_output_id`` = ``product_mappings.biz_e_source_output_id``), never by
product name (wb NAMEID-FIFO, conventions §7a). Older rows carry only a name:

- a product mapping made before mappings named an output;
- a finished lot entered as opening stock, or otherwise not made by a batch.

This backfills the output id **only where exactly one workflow output of the same organisation
has that name**: a final step's output, or an output that finished stock already carries. Two or
more candidates, or none, and the row is left alone: a sale on such a mapping waits in Batch
matching ("needs_product") until the owner picks the product. Nothing is guessed.

Additive and reversible: every row it fills is recorded in ``nameid_fifo_backfill``, and the
downgrade puts NULL back on exactly those rows (where the value is still the one it wrote), then
drops the record table.

Library stock (a run's part-filled remainder, in mL) is its own product with its own identity,
derived from the output it is the remainder of (``app.core.domain.library_stock``). A library lot
made by a batch gets that identity where the batch's own lot of that output has an id. Order:
finished lots, then library lots (from their batch's lot), then mappings, so a mapping to a
library product resolves through its lots.
"""

from uuid import UUID, uuid5

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "nameid_fifo_backfill_001"
down_revision = "merge_img_xero_heads_001"
branch_labels = None
depends_on = None

# app.core.domain.library_stock.LIBRARY_STOCK_NAMESPACE, copied: a migration must not change
# when application code does.
_LIBRARY_STOCK_NAMESPACE = UUID("7913090d-7a97-4a61-8176-16841e12362f")

_LIBRARY_PARENTS = """
SELECT lib.id, lib.org_id, (array_agg(DISTINCT parent.source_output_id))[1] AS parent_output
FROM inventory_items lib
JOIN inventory_items parent
  ON parent.org_id = lib.org_id
 AND parent.source_execution_step_id = lib.source_execution_step_id
 AND parent.name = lib.extra_data ->> 'library_stock_of'
 AND parent.source_output_id IS NOT NULL
 AND coalesce(parent.extra_data ->> 'library_stock', 'false') <> 'true'
WHERE lib.source_output_id IS NULL
  AND lib.inventory_type = 'final_product'
  AND lib.source_execution_step_id IS NOT NULL
  AND lib.extra_data ->> 'library_stock' = 'true'
GROUP BY lib.id, lib.org_id
HAVING count(DISTINCT parent.source_output_id) = 1
"""

_CANDIDATES = """
WITH last_steps AS (
    SELECT DISTINCT ON (s.org_id, s.process_id) s.org_id, s.outputs
    FROM steps s
    ORDER BY s.org_id, s.process_id, COALESCE(s.position, 0) DESC, COALESCE(s.step_number, 0) DESC
),
outputs AS (
    SELECT ls.org_id, lower(btrim(o ->> 'name')) AS name_key, (o ->> 'id')::uuid AS output_id
    FROM last_steps ls
    CROSS JOIN LATERAL jsonb_array_elements(
        CASE WHEN jsonb_typeof(ls.outputs) = 'array' THEN ls.outputs ELSE '[]'::jsonb END
    ) o
    WHERE jsonb_typeof(o) = 'object'
      AND coalesce(o ->> 'id', '') ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
      AND btrim(coalesce(o ->> 'name', '')) <> ''
    UNION
    SELECT i.org_id, lower(btrim(i.name)), i.source_output_id
    FROM inventory_items i
    WHERE i.inventory_type = 'final_product' AND i.source_output_id IS NOT NULL
),
unique_outputs AS (
    SELECT org_id, name_key, (array_agg(output_id))[1] AS output_id
    FROM outputs
    GROUP BY org_id, name_key
    HAVING count(DISTINCT output_id) = 1
)
"""


def upgrade() -> None:
    op.create_table(
        "nameid_fifo_backfill",
        sa.Column(
            "org_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organisations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("table_name", sa.String(64), nullable=False),
        sa.Column("row_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("output_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.PrimaryKeyConstraint("table_name", "row_id", name="pk_nameid_fifo_backfill"),
    )
    op.execute(
        _CANDIDATES
        + """
, filled AS (
    UPDATE inventory_items i
    SET source_output_id = u.output_id
    FROM unique_outputs u
    WHERE i.source_output_id IS NULL
      AND i.inventory_type = 'final_product'
      AND coalesce(i.extra_data ->> 'library_stock', 'false') <> 'true'
      AND u.org_id = i.org_id
      AND u.name_key = lower(btrim(i.name))
    RETURNING i.org_id, i.id, i.source_output_id
)
INSERT INTO nameid_fifo_backfill (org_id, table_name, row_id, output_id)
SELECT org_id, 'inventory_items', id, source_output_id FROM filled
"""
    )
    _fill_library_stock()
    op.execute(
        _CANDIDATES
        + """
, filled AS (
    UPDATE product_mappings m
    SET biz_e_source_output_id = u.output_id
    FROM unique_outputs u
    WHERE m.biz_e_source_output_id IS NULL
      AND u.org_id = m.org_id
      AND u.name_key = lower(btrim(m.biz_e_product_name))
    RETURNING m.org_id, m.id, m.biz_e_source_output_id
)
INSERT INTO nameid_fifo_backfill (org_id, table_name, row_id, output_id)
SELECT org_id, 'product_mappings', id, biz_e_source_output_id FROM filled
"""
    )


def _fill_library_stock() -> None:
    """Library lots made by a batch: the identity derived from their batch lot's output."""
    bind = op.get_bind()
    record = sa.text(
        "INSERT INTO nameid_fifo_backfill (org_id, table_name, row_id, output_id) "
        "VALUES (:org_id, 'inventory_items', :row_id, :output_id)"
    )
    stamp = sa.text("UPDATE inventory_items SET source_output_id = :output_id WHERE id = :row_id")
    for row_id, org_id, parent_output in bind.execute(sa.text(_LIBRARY_PARENTS)).all():
        output_id = uuid5(_LIBRARY_STOCK_NAMESPACE, str(UUID(str(parent_output))))
        bind.execute(stamp, {"output_id": output_id, "row_id": row_id})
        bind.execute(record, {"org_id": org_id, "row_id": row_id, "output_id": output_id})


def downgrade() -> None:
    op.execute(
        """
UPDATE product_mappings m SET biz_e_source_output_id = NULL
FROM nameid_fifo_backfill b
WHERE b.table_name = 'product_mappings' AND b.row_id = m.id AND m.biz_e_source_output_id = b.output_id
"""
    )
    op.execute(
        """
UPDATE inventory_items i SET source_output_id = NULL
FROM nameid_fifo_backfill b
WHERE b.table_name = 'inventory_items' AND b.row_id = i.id AND i.source_output_id = b.output_id
"""
    )
    op.drop_table("nameid_fifo_backfill")
