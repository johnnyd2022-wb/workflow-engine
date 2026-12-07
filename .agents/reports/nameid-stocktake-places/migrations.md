# NAMEID-STOCKTAKE-PLACES: migration report

## `nameid_stocktake_places_001` (down_revision `nameid_starter_pack_fill_001`, re-chained after !802 and !806 merged): schema

- **Tables touched:** `stock_locations`: adds nullable `system_kind varchar(32)`, the partial unique
  index `uq_stock_locations_org_system_kind` on `(org_id, system_kind) WHERE system_kind IS NOT NULL`,
  and the check `ck_stock_locations_system_kind` (`system_kind` is NULL, or one of the two kinds and
  `inside_licensed_area = false`).
- **Destructive:** no. Nullable column, no default; no row is changed.
- **Reversible:** downgrade drops the index, the check and the column.

## `nameid_stocktake_places_002` (down_revision `nameid_stocktake_places_001`): backfill

- **Tables touched:** `stock_locations.system_kind` on matching rows only; creates
  `nameid_stocktake_places_backfill` (location_id PK → stock_locations ON DELETE CASCADE, system_kind).
- **Rule:** a place gets a kind only when its name is exactly the stocktake's name for that kind, it is
  outside the licensed area, a resolution of that kind's reason points at it and none of any other
  reason does, the org has no place of that kind yet, and it is the org's only such candidate.
  Anything else stays NULL; the next write-off creates a proper system place and no stock is moved.
- **Destructive:** no. Idempotent (only NULL rows considered, record insert ON CONFLICT DO NOTHING).
- **Reversible:** downgrade clears `system_kind` on exactly the recorded rows where it still holds the
  recorded kind (a place a later stocktake made keeps its kind), then drops the record table.

## Verification

- up / down -2 / up on the private DB `workflow-engine-test_nsp`
  (`PYTEST_XDIST_WORKER=nsp env -u ENVIRONMENT uv run --extra dev alembic …`): passed. Single head
  `nameid_stocktake_places_002`. The shared :8401 DB was never migrated.
- `tests/test_nameid_stocktake_places_migration.py` runs both revisions against real DDL in a throwaway
  schema: the stocktake's own places are marked; an inside place, a place a person also picked, two
  candidates in one org, an unused place and a place with the other kind's reason stay NULL; the index
  refuses a second place of a kind and the check refuses one inside the licensed area or an unknown
  kind; a second backfill run changes nothing; the backfill downgrade clears only its own rows; the
  schema downgrade drops the column and keeps every row; up again gives the same answer. Mutating the
  rule (allowing two candidates, dropping the outside-only or the other-reason check) turns it red.
