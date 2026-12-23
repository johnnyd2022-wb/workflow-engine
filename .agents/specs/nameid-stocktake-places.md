---
slug: nameid-stocktake-places
status: approved-unattended
source: .agents/reports/audit/name-as-id-2026-12.md (F5); wb NAMEID-STOCKTAKE-PLACES
assumptions:
  - The identity is a column on the place, `stock_locations.system_kind`, not an org setting holding
    the place's id. A column can carry a database guarantee (one per org and kind, never inside the
    licensed area); a settings JSON key can't, and would dangle if the row went.
  - Unique per (org, kind), as the brief asks. With several sites switched on, a write-off across the
    licensed-area boundary already needs a recorded dispatch and receipt (`move_lot`), so one system
    place per org doesn't narrow anything today.
  - Renaming a system place is allowed and harmless: it is found by kind. There is no rename, delete or
    deactivate route for stock locations today, so nothing new to enforce there; the database refuses a
    system place inside the licensed area (`ck_stock_locations_system_kind`) and stock transfers'
    foreign keys refuse deleting one that holds history.
  - A new system place never takes a name another place of the org has: "Unaccounted loss", then
    "Unaccounted loss (stocktake)", then numbered. The name is only a label.
  - "Returned" stock comes from a lot joined to the counted lot by recorded moves (`StockTransfer`,
    either direction, transitively). Merging the returned quantity into the counted lot is still
    `move_lot`'s decision (unchanged); after a lot is renamed it arrives as its own lot at the counted
    place.
---

# NAMEID-STOCKTAKE-PLACES: stocktake system places and returned stock by identity

## Problem

`stocktake._system_place` found the "Removed without a sale record" / "Unaccounted loss" places by
`StockLocation.name`, so a person's own place called that, possibly inside the licensed area, received
written-off stock: the move was then internal, not a dutiable removal, and dropped off the excise return
and the LAL reconciliation. Renaming the system place made a second one. "Returned" stock was taken from
any lot with the same `name` + `supplier_batch_number`, linked or not. The Customs Stock page hid places
and resolution places by matching those two names, hiding a person's same-named place too.

## Change

- `StockLocation.system_kind` (`stocktake_removed` | `stocktake_loss`), partial unique index
  `uq_stock_locations_site_system_kind` (one per site since `stocktake_site_places_001`), check `ck_stock_locations_system_kind`.
- `_system_place(session, org_id, site_id, kind, label)` finds by kind at the site; creates outside the licensed area with a
  free name; a concurrent create is caught on the unique index and re-read.
- `_linked_lots` walks `stock_transfers` from the counted lot; "returned" picks, at the named place, the
  first linked lot holding enough.
- APIs carry `system_place` (stock position places, stocktake resolutions, stock locations) and the
  pages filter on it, never on a name. `place_labels` (in `stock_locations.py`) tells colliding names
  apart for display (site name, then "(stocktake)" for a system place, then a number; never an id); the
  stocktake page, stock position and the stock-locations list use it, and the stocktake page groups
  lines by place id.
- Migrations: `nameid_stocktake_places_001` (schema), `nameid_stocktake_places_002` (backfill, recorded,
  reversible). See `.agents/reports/nameid-stocktake-places/migrations.md`.

## Acceptance criteria

1. A person's place named like a system place, inside the licensed area, never receives write-offs; the
   write-offs are dutiable removals on the excise draft and "removed" in the reconciliation.
   `tests/test_stocktake.py::test_a_persons_place_with_the_system_name_never_receives_write_offs`
2. Renaming the system place keeps it; no second place is made.
   `test_renaming_the_system_place_keeps_it`
3. Returned stock finds its lot by the recorded move after a rename.
   `test_returned_stock_finds_its_lot_by_the_recorded_move_after_a_rename`
4. Returned stock never comes from an unlinked lot with the same name and batch.
   `test_returned_stock_never_comes_from_an_unlinked_lot_with_the_same_name_and_batch`
5. Colliding place names are told apart in pickers, without ids.
   `test_place_labels_tell_colliding_names_apart_without_ids` (and AC1's picker assertions)
6. Backfill marks only unambiguous places; up/down/up.
   `tests/test_nameid_stocktake_places_migration.py`

## Residual

- With several sites and the NZ Alcohol register, `licensed_place` asks the register; a person could
  register the system place as a licensed named area. Not reachable by name any more, but the register
  doesn't refuse it. Out of scope.
