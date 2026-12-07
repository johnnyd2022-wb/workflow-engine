"""NAMEID-STARTER-PACK backfill: workflows a starter pack made before it recorded itself.

Revision ID: nameid_starter_pack_fill_001
Revises: nameid_return_contact_fill_001
Create Date: 2026-12-07

Since NAMEID-STARTER-PACK a starter pack finds its workflow by ``processes.settings->>'starter_pack_id'``
and its final product by ``settings->>'starter_pack_final_output_id'``, never by name. Workflows a pack
created earlier carry neither, so applying that pack again would make a second one.

A workflow is marked only when it is unambiguous that the pack made it. All of:

1. its name is exactly the pack's name **and** its description ends with the sentence only the pack
   writes, ``Created from the <product type> starter pack.`` (both unchanged since packs shipped);
2. it is the only such workflow for that pack in its org, and nothing in the org is marked as
   that pack's already.

Its final output id is recorded only when its last step (by position) is still the pack's last
step by name with exactly one output carrying an id; otherwise just the pack id is recorded and a
re-apply adds the product type but requires ABV on nothing it would have to guess.

Data only: no schema changes to ``processes``. Idempotent. Reversible exactly: every workflow it
marks is listed in ``nameid_starter_pack_backfill``; the downgrade removes the two keys from those
workflows where they still hold what it wrote, then drops the record table.
"""

import sqlalchemy as sa
from alembic import op

revision = "nameid_starter_pack_fill_001"
down_revision = "nameid_return_contact_fill_001"
branch_labels = None
depends_on = None

RECORD = "nameid_starter_pack_backfill"

# Frozen copy of the catalogue at this revision (pack id, product type, name, last step's name):
# a migration must not change meaning when the catalogue does.
PACKS = (
    ("spirits", "spirits", "Spirit: receive to bottle", "Bottle"),
    ("beer", "beer", "Beer: brew to package", "Package"),
    ("wine", "wine", "Wine: intake to bottle", "Bottle"),
    ("cider", "cider", "Cider: fruit to package", "Package"),
    ("mead", "mead", "Mead: honey to bottle", "Bottle"),
    ("rtd", "rtd", "RTD: spirit to can", "Carbonate and fill"),
)


def _packs_values() -> tuple[str, dict]:
    rows, params = [], {}
    for index, (pack_id, product_type, name, last_step) in enumerate(PACKS):
        rows.append(f"(:id{index}, :type{index}, :name{index}, :last{index})")
        params.update(
            {f"id{index}": pack_id, f"type{index}": product_type, f"name{index}": name, f"last{index}": last_step}
        )
    return ", ".join(rows), params


def upgrade():
    op.create_table(
        RECORD,
        sa.Column("process_id", sa.dialects.postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("starter_pack_id", sa.String(40), nullable=False),
        sa.Column("final_output_id", sa.String(64), nullable=True),
    )
    values, params = _packs_values()
    op.execute(
        sa.text(
            f"""
            WITH packs(pack_id, product_type, name, last_step) AS (VALUES {values}),
            candidates AS (
                SELECT p.id, p.org_id, packs.pack_id, packs.last_step
                  FROM processes AS p
                  JOIN packs ON p.name = packs.name
                 WHERE NOT (coalesce(p.settings, '{{}}'::jsonb) ? 'starter_pack_id')
                   AND right(coalesce(p.description, ''), length('Created from the ' || packs.product_type
                       || ' starter pack.')) = 'Created from the ' || packs.product_type || ' starter pack.'
            ),
            sole AS (
                SELECT c.*
                  FROM candidates AS c
                 WHERE (SELECT count(*) FROM candidates AS o
                         WHERE o.org_id = c.org_id AND o.pack_id = c.pack_id) = 1
                   AND NOT EXISTS (
                       SELECT 1 FROM processes AS m
                        WHERE m.org_id = c.org_id AND m.settings->>'starter_pack_id' = c.pack_id)
            ),
            last_steps AS (
                SELECT DISTINCT ON (s.process_id) s.process_id, s.name, s.outputs
                  FROM steps AS s
                  JOIN sole ON sole.id = s.process_id AND s.org_id = sole.org_id
                 ORDER BY s.process_id, s.position DESC, s.step_number DESC
            )
            INSERT INTO {RECORD} (process_id, starter_pack_id, final_output_id)
            SELECT sole.id, sole.pack_id,
                   CASE WHEN ls.name = sole.last_step
                         AND jsonb_typeof(ls.outputs) = 'array'
                         AND jsonb_array_length(ls.outputs) = 1
                         AND coalesce(ls.outputs->0->>'id', '') <> ''
                        THEN ls.outputs->0->>'id' END
              FROM sole
              LEFT JOIN last_steps AS ls ON ls.process_id = sole.id
            """
        ).bindparams(**params)
    )
    op.execute(
        sa.text(
            f"""
            UPDATE processes AS p
               SET settings = coalesce(p.settings, '{{}}'::jsonb)
                   || jsonb_build_object('starter_pack_id', rec.starter_pack_id)
                   || CASE WHEN rec.final_output_id IS NULL THEN '{{}}'::jsonb
                           ELSE jsonb_build_object('starter_pack_final_output_id', rec.final_output_id) END
              FROM {RECORD} AS rec
             WHERE p.id = rec.process_id
            """
        )
    )


def downgrade():
    op.execute(
        sa.text(
            f"""
            UPDATE processes AS p
               SET settings = p.settings - 'starter_pack_id' - 'starter_pack_final_output_id'
              FROM {RECORD} AS rec
             WHERE p.id = rec.process_id
               AND p.settings->>'starter_pack_id' = rec.starter_pack_id
               AND (p.settings->>'starter_pack_final_output_id') IS NOT DISTINCT FROM rec.final_output_id
            """
        )
    )
    op.drop_table(RECORD)
