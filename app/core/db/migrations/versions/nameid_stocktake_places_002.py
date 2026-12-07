"""NAMEID-STOCKTAKE-PLACES backfill: mark the stocktake's own legacy places with their kind.

Revision ID: nameid_stocktake_places_002
Revises: nameid_stocktake_places_001
Create Date: 2026-12-07

Data only (the schema is ``nameid_stocktake_places_001``). A legacy place gets its
``system_kind`` **only where it is unambiguously the one the stocktake made**: its name is exactly
the stocktake's name for that kind, it is outside the licensed area, at least one stocktake
resolution of that kind's reason points at it and no resolution of any other reason does, it has
neither a manual-creation audit event nor Customs coverage, and it is the only place in its
organisation meeting all of that. Anything else stays NULL; existing stock is never moved.
Older records rely on the audit log having recorded manual creation.

Idempotent (only rows still NULL are considered) and reversible: every row it marks is recorded in
``nameid_stocktake_places_backfill``; the downgrade clears ``system_kind`` on exactly those rows
(where it still holds the kind written here) and drops the record table.
"""

import sqlalchemy as sa
from alembic import op

revision = "nameid_stocktake_places_002"
down_revision = "nameid_stocktake_places_001"
branch_labels = None
depends_on = None

RECORD = "nameid_stocktake_places_backfill"
# kind -> (the name stocktake.py created it with, the resolution reason that writes into it)
KINDS = {
    "stocktake_removed": ("Removed without a sale record", "removed_unrecorded"),
    "stocktake_loss": ("Unaccounted loss", "unexplained_loss"),
}


def upgrade() -> None:
    connection = op.get_bind()
    connection.execute(
        sa.text(f"""
            CREATE TABLE IF NOT EXISTS {RECORD} (
                location_id uuid PRIMARY KEY REFERENCES stock_locations(id) ON DELETE CASCADE,
                system_kind varchar(32) NOT NULL
            )
        """)
    )
    # One statement over both kinds: (kind, name, reason) rows from KINDS.
    kinds = sa.text(
        " UNION ALL ".join(
            f"SELECT CAST(:kind{i} AS varchar) AS kind, CAST(:name{i} AS text) AS name, CAST(:reason{i} AS text) AS reason"
            for i in range(len(KINDS))
        )
    )
    params = {}
    for i, (kind, (name, reason)) in enumerate(KINDS.items()):
        params.update({f"kind{i}": kind, f"name{i}": name, f"reason{i}": reason})
    connection.execute(
        sa.text(f"""
            WITH k AS ({kinds.text}),
            candidates AS (
                SELECT loc.id, loc.org_id, k.kind
                FROM stock_locations loc
                JOIN k ON loc.name = k.name
                WHERE loc.inside_licensed_area = false
                  AND loc.system_kind IS NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM audit_logs a
                      WHERE a.org_id = loc.org_id AND a.entity_id = loc.id
                        AND a.entity = 'stock_location' AND a.action = 'create'
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM customs_coverage cov
                      WHERE cov.org_id = loc.org_id AND cov.location_id = loc.id
                  )
                  AND EXISTS (
                      SELECT 1 FROM stocktake_resolutions r
                      WHERE r.org_id = loc.org_id AND r.location_id = loc.id AND r.reason = k.reason
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM stocktake_resolutions r
                      WHERE r.org_id = loc.org_id AND r.location_id = loc.id AND r.reason <> k.reason
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM stock_locations other
                      WHERE other.org_id = loc.org_id AND other.system_kind = k.kind
                  )
            ),
            single AS (
                SELECT org_id, kind FROM candidates GROUP BY org_id, kind HAVING COUNT(*) = 1
            ),
            marked AS (
                UPDATE stock_locations loc
                SET system_kind = c.kind
                FROM candidates c
                JOIN single s ON s.org_id = c.org_id AND s.kind = c.kind
                WHERE loc.id = c.id
                RETURNING loc.id, loc.system_kind
            )
            INSERT INTO {RECORD} (location_id, system_kind)
            SELECT id, system_kind FROM marked
            ON CONFLICT (location_id) DO NOTHING
        """),
        params,
    )


def downgrade() -> None:
    connection = op.get_bind()
    connection.execute(
        sa.text(f"""
            UPDATE stock_locations loc
            SET system_kind = NULL
            FROM {RECORD} rec
            WHERE rec.location_id = loc.id AND loc.system_kind = rec.system_kind
        """)
    )
    connection.execute(sa.text(f"DROP TABLE {RECORD}"))
