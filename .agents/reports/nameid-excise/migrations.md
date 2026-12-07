# NAMEID-EXCISE: migration report

## `nameid_excise_001` (down_revision `passkeys_001`, re-chained after !800 merged)

- **Tables touched:** creates `nameid_excise_backfill` (profile_id PK, org_id FK → organisations ON
  DELETE CASCADE, old/new process_id, old/new output_id). Fills NULL
  `compliance_alcohol_product_profiles.output_id` (and `process_id` where it was NULL and one workflow
  declares the output). Adds the partial unique index `uq_compliance_alcohol_product_org_output` on
  `(org_id, output_id) WHERE output_id IS NOT NULL`.
- **Destructive:** no. No column, table or constraint is dropped; `uq_compliance_alcohol_product_org_name`
  stays (inventory_name is now a unique display label). The fill writes only where **exactly one**
  workflow output of the same org matches:
  - a profile already linked to a workflow by !790 (`process_id`) takes that workflow's final output of
    its name, or the workflow's only final output;
  - an unlinked one takes the one output of its org with its name (final step output, or one finished
    non-library stock carries; trimmed, case-insensitive).
  Two or more candidates, none, an output another profile already holds, or one two profiles both
  match: left NULL. Such a profile describes no stock and Customs settings asks for its
  "Workflow – Output". Nothing is guessed, and no name fallback remains in the code.
  Where two profiles of one org already shared an output id (none expected: !790 linked by unique
  name), both are cleared so the index can exist, and both are recorded.
- **Reversible:** every changed row is recorded with its old values. `downgrade()` drops the index, puts
  the old `process_id`/`output_id` back on exactly the recorded rows where the values are still the ones
  it wrote (a person's later pick is kept), then drops the record table.
- **up/down/up:** passed on the private DB `workflow-engine-test_nameidexcise`
  (`PYTEST_XDIST_WORKER=nameidexcise … alembic upgrade head / downgrade -1 / upgrade head`). The shared
  :8401 DB was never migrated.
- **Backfill verification:** `tests/test_nameid_excise.py::test_backfill_links_only_unambiguous_profiles_and_reverses_exactly`
  calls the migration's `backfill()`: a unique name is linked (and gets its workflow), a name two
  workflows make stays NULL, an unknown name stays NULL, a !790-linked profile whose workflow's only
  output was renamed takes that output, two profiles claiming one output both stay NULL, every change
  carries the old values the downgrade restores, and a re-run changes nothing. Mutating the "exactly
  one candidate" or the "one claimant" rule turns it red.
- **Heads:** `alembic heads` shows exactly one, `nameid_excise_001`.
