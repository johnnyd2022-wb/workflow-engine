# NAMEID-FIFO: migration report

## `nameid_fifo_backfill_001` (down_revision `cache_generations_003`)

- **Tables touched:** creates `nameid_fifo_backfill` (org_id FK → organisations ON DELETE CASCADE,
  table_name, row_id, output_id; PK `(table_name, row_id)`). Fills NULL
  `product_mappings.biz_e_source_output_id` and NULL final-product `inventory_items.source_output_id`.
- **Destructive:** no. No column, table or constraint is dropped. The fill writes only into columns that
  are NULL, and only where **exactly one** workflow output of the same org has that name (a final
  step's output, or one that finished stock already carries; name trimmed, case-insensitive).
  Ambiguous or unknown rows stay NULL and their sales wait in Batch matching as `needs_product`.
  A library-stock lot made by a batch gets the library identity derived from its batch lot's
  output (`app/core/domain/library_stock.py`, the namespace copied into the migration); one with
  no batch stays NULL. Order: finished lots, library lots, then mappings.
- **Reversible:** each filled row is recorded in `nameid_fifo_backfill`. `downgrade()` sets NULL back
  only on the rows it recorded, and only where the value is still the one it wrote. A row a person has
  since re-mapped keeps that person's value. It then drops the side table.
- **up/down/up:** passed on the private DB `workflow-engine-test_nameidfifo`
  (`PYTEST_XDIST_WORKER=nameidfifo … alembic upgrade head / downgrade -1 / upgrade head`, re-run on the merge_img_xero_heads_001 chain).
  The shared :8401 DB was never migrated.
- **Backfill verification:** `tests/test_nameid_fifo.py::test_backfill_fills_only_unambiguous_rows_and_reverses_exactly`
  runs the migration's SQL in an isolated schema. A unique name is filled, a name made by two
  workflows stays NULL, library stock without a batch stays NULL, a batch's library stock and a
  mapping to it take the derived identity, and the downgrade restores exactly the filled rows.
- **Heads:** main currently has two heads (!790's `alcohol_product_workflow_001`, !794's
  `xero_sync_requests_001`); the coordinator's !798 adds `merge_img_xero_heads_001`. This revision
  is chained onto it (`down_revision = "merge_img_xero_heads_001"`): one head.
