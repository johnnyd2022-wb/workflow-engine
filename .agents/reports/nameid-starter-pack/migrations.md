# NAMEID-STARTER-PACK migrations

## nameid_starter_pack_fill_001 (revises nameid_return_contact_fill_001)

- **Tables touched:** `processes.settings` (JSONB keys `starter_pack_id`, `starter_pack_final_output_id`
  added to matched rows only); new record table `nameid_starter_pack_backfill`.
- **Destructive:** no. Data-only backfill; no column, constraint or row is removed.
- **Matching (no guessing):** a workflow is marked only if its name is exactly the pack's name, its
  description ends with the sentence only the pack writes ("Created from the <type> starter pack."),
  it is the only such workflow for that pack in its org, and nothing in the org is already marked
  as that pack's. The final output id is recorded only when the last step is still the pack's last
  step by name with exactly one output carrying an id.
- **Reversible:** the downgrade strips the two keys from the rows listed in the record table, only
  where they still hold what the backfill wrote, then drops the record table.
- **Up/down/up:** 2026-12-07 on private DB `workflow-engine-test_nsp1207`: up, down, up, down, up all
  clean; `alembic heads` = `nameid_starter_pack_fill_001` (single head).
- **Backfill verification:** `tests/test_nameid_starter_pack.py::test_migration_marks_only_unambiguous_pack_workflows_and_reverses`
  covers the sole match, twin workflows (neither marked), an own workflow with the pack's name but
  not its description (not marked), a changed last step (pack id only), an org whose pack workflow
  is already marked (the unmarked namesake left alone), re-run idempotence and a downgrade that
  keeps a value written after the backfill.
