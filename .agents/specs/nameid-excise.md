---
slug: nameid-excise
status: approved-unattended
source: .agents/reports/audit/name-as-id-2026-12.md (F2); wb NAMEID-EXCISE
assumptions:
  - The product identity is the workflow output id (`steps.outputs[].id`), as NAMEID-FIFO set up:
    `InventoryItem.source_output_id`, `ProductMapping.biz_e_source_output_id`, `SaleLine.source_output_id`.
  - The profile's key is the column !790 already added, `compliance_alcohol_product_profiles.output_id`.
    No second column: !790's `process_id` stays the photo link and is set from the output's workflow.
  - `inventory_name` stays, as a display label. Its unique constraint stays too (labels never read
    alike); when a new profile's output name is taken, its label gets the workflow ("Workflow – Gin").
    Dropping that constraint would be a non-additive change for no gain.
  - Profiles describe finished products: the outputs a person can pick are workflow final outputs.
  - The POST `/api/compliant/alcohol-products` API has no page that calls it (compliant.js is loaded by
    no template), so its body changes to require `output_id` with no name fallback.
---

# NAMEID-EXCISE: Customs product profiles keyed by workflow output, never by product name

## Problem

`AlcoholProductProfile` (ABV fallback, pack size, tariff item) was unique on `(org_id, inventory_name)`
and found by the lot's or sale's **name** in the excise return, the sales excise estimate, the LAL
reconciliation, costing's litres split and overheads, tastings, and the CCA movement policy. Two
products with one name shared one profile, so one of them was entered at the wrong ABV / pack size /
tariff. Renaming a product "unprofiled" it: its stock dropped out of the return and the litres split.

## The key

A profile describes one workflow output: `output_id`, unique per org (partial unique index
`uq_compliance_alcohol_product_org_output`). `app/features/compliant/product_profiles.py` is the one
lookup: `profiles_by_output`, `profile_for_output`, and `ProductProfiles` (lookups + display labels for
one request). A lot's profile is `profiles[lot.source_output_id]`; a sale's is
`profiles[sale_line.source_output_id]`; a CCA movement's is its source snapshot's `source_output_id`.

**Library stock** (a run's part-filled remainder, `library_output_id(output)`) is the same liquid as
its bottles, so it shares their profile: the index maps each profile's `library_output_id(output_id)`
to it too. Its litres come from mL, so the pack size never applies to it.

A profile with no `output_id` matches no stock. It is listed in Customs settings with `needs_output`
and a "Workflow – Output" picker, and counts as an incomplete product on the Customs overview.

## Behaviour

1. **Excise return** (`excise.compute_lines`, `measure_many`): profile by the lot's output id. One
   line per profile (key `(tariff, label, profile id)`), so two same-named products are two lines.
   The line's `product` is the output's label ("Workflow – Gin" where names collide). Stock with no
   profile is listed under problems ("Not set up as an excise product") as before; a problem carries
   `profile_id` / `output_id` for the Settings link (never shown).
2. **Sales excise** (`sales_excise`): profile and unit by `SaleLine.source_output_id`; rows grouped
   per profile and ABV.
3. **LAL reconciliation** (`ComplianceService.customs_reconciliation`): each movement's profile by its
   lot's output id; unprofiled names are display labels.
4. **Costing**: the litres split and overheads' finished litres read the profile by the lot's output id.
5. **Tastings**: the pack size of a tasted lot is its output's profile's.
6. **CCA movements** (`stock_movements`, `movement_excise`): the classification is the source lot's
   output's profile; the removal basis checks the profile is that output's (or its library stock's).
7. **Opening stock** (go-live, NAMEID-FIFO): opening lots carry the picked output id, so they are
   excised by that output's profile with no extra code.
8. **Customs settings** (`GET/PUT /api/compliant/nz-alcohol/excise/products`): one row per final
   output, labelled; then each profile that describes no final output (unlinked ones with the free
   outputs to pick from). PUT finds the profile by `profile_id` or creates it for `output_id` (or a
   single-output workflow's `process_id`); `name` is never used to find or create one. A linked
   profile can't be re-pointed at another output (400); an output that already has a profile can't
   take a second (400 / 409 on a race).

## Legacy data (migration `nameid_excise_001`)

Fills `output_id` on a profile that has none only where exactly one output matches: a profile with a
`process_id` takes that workflow's final output of its name, or the workflow's only final output; an
unlinked one takes the one output of its org with its name (final step output or finished stock's,
trimmed, case-insensitive). Ambiguous, unknown, already-taken or doubly-claimed outputs stay NULL.
Two profiles already sharing an output are both cleared. Every change is recorded in
`nameid_excise_backfill`; the downgrade restores exactly those rows and drops the index and table.

## Acceptance criteria → tests (`tests/test_nameid_excise.py` unless named)

| AC | Test |
|---|---|
| Same-named outputs, different ABV: each one's removals use its own profile in the excise return | `test_excise_return_uses_each_outputs_own_profile_when_names_collide` |
| … and in the sales excise estimate | `test_sales_excise_uses_each_mappings_own_profile_when_names_collide` |
| … and in the LAL reconciliation | `test_lal_reconciliation_uses_each_lots_own_profile` |
| Renaming the product or output keeps its profile; its stock stays in the return | `test_renaming_the_output_and_its_lots_keeps_the_profile_and_the_return` |
| An unlinked profile matches no same-named stock and is flagged for a pick | `test_an_unlinked_profile_is_never_matched_by_name_and_asks_for_a_pick` |
| Backfill links only unambiguous profiles; reversible | `test_backfill_links_only_unambiguous_profiles_and_reverses_exactly` |
| Costing's litres split uses the right profile | `test_litres_split_reads_each_lots_own_profile` |
| Tastings use the id path | `tests/test_tastings.py::test_a_tasting_reads_the_pack_size_of_its_lots_own_output` |
| Go-live opening stock is excised by its picked output's profile | `test_opening_stock_is_excised_by_its_picked_outputs_profile` |
| CCA movement policy classifies by the lot's output | `tests/test_stock_movement_policy.py::test_product_matching_is_by_the_lots_output_never_its_name`, `tests/test_cca_movement_excise.py::test_foreign_and_uncovered_source_or_wrong_product_are_blocked` |
| Migration up/down/up | run on a private DB (`.agents/reports/nameid-excise/migrations.md`) |
| Library stock shares its bottles' profile | `test_library_stock_shares_its_bottles_profile` |
| Settings API: rows by output, labels without ids, linked profile can't be re-pointed | `test_settings_rows_are_outputs_labelled_without_ids`, `test_settings_refuses_a_second_profile_or_a_re_point` |
| Tenant isolation | `test_another_orgs_profile_for_the_same_output_id_is_never_used` |

## Out of scope

- `stock_measures.product_key` and CCA transfer goods group by name for display only (no profile).
- `costing.margins` looks lots up by product name for its averages (its own audit item).
