---
slug: nameid-fifo
status: approved-unattended
source: .agents/reports/audit/name-as-id-2026-12.md (F1, F1a, F1b, F1c); wb NAMEID-FIFO
assumptions:
  - The product identity is the workflow output id (`steps.outputs[].id`), already carried by
    `InventoryItem.source_output_id` and `ProductMapping.biz_e_source_output_id`. No new key.
  - A lot with no output id (old opening stock, stock not made by a batch here) is never drawn
    by a sale. The migration gives it one where exactly one output of its org has its name.
  - Existing sale matches are history. A match already made on a lot with no output id stands;
    one on another product's lot (a non-null, different output) is re-matched.
  - `POST /api/core/inventory/consume-fifo` has no client outside tests (docs mention a one-off
    live call during the Whistlebird import), so its body changes from `name` to
    `source_output_id` with no backwards-compatible name handling.
  - The free-text `product_name` return path (API only, no UI sends it) no longer infers the unit
    from a same-named lot: the caller says the unit.
---

# NAMEID-FIFO: sales draw finished stock by identity, never by product name

## Problem

`InventoryRepository.consume_final_product_fifo` found finished lots by `InventoryItem.name`.
The Xero sale sync, the consume-fifo API, manual batch matching, the review queue's stock count,
returns, tastings and the forecast all keyed a product on its name. Two workflows that make a
"Gin 700ml" shared one FIFO queue, so a sale drained the other product's oldest batch: wrong batch
on a recall, wrong COGS, wrong excise. A rename left name-only mappings matching nothing.

## The key

A finished product is a **workflow output**, `steps.outputs[].id`:

- a batch stamps it on the lots it makes (`InventoryItem.source_output_id`,
  `execution_routes` via `costing.flows.resolve_output_id`);
- a Xero product mapping names it (`ProductMapping.biz_e_source_output_id`, picked in
  Configuration from `CRMService.list_final_products`);
- site transfers, splits and relabels copy it (`inventory_repo`, `site_transfers.service`).

Everything that sells, assigns, returns or forecasts now keys on that id. Names are display text.
When two products share a name, the label says which is which: "Workflow – Output"
(`app/features/crm/services/product_identity.py`). No id is ever shown.

## Behaviour

1. **FIFO** `consume_final_product_fifo(org_id, source_output_id, quantity, ..., label=None)`
   filters on `source_output_id` only. A non-UUID (a name) is refused.
2. **Xero sync** (`SalesTraceabilityService._reconcile_invoice`): a line whose mapping has no
   output takes nothing and counts as `needs_product`. A mapped line drains its output's lots.
3. **Review queue** (`/api/crm/matching`): stock is counted per output; a `needs_product` row
   carries a message and the mapping id; every row carries `product_label` and
   `source_output_id`; the response lists `products` (id + label) for the picker.
4. **Batch matching page**: a `needs_product` line offers "Choose the product…" (labels only) and
   saves the output id on the mapping (`PUT /api/crm/product-mappings/<id>`, sales.manage).
   The batch picker asks `/api/crm/matching/candidates?source_output_id=<id>`.
5. **Manual assign**: a picked lot must have the mapping's output id, checked before stock moves.
6. **Returns**: the credited sale line is found by mapping id or by its lot's output id (never by
   name); the unit, when no sale line exists, is read from the output's own stock; a return booked
   into a lot of its own keeps the output id, so it can be sold again and is found by a recall.
7. **Tastings**: an invoice line links to bottles only when the mapping's output is the bottles'.
8. **Forecast**: a sale counts for its own mapping's output (`SaleLine.source_output_id`).
9. **Provenance check**: a lot may carry an output id without a batch step only if the output is
   the org's own (declared by one of its steps or already on its stock). Needed by returns and
   (after !790) opening stock.

## Legacy data (migration `nameid_fifo_backfill_001`)

Fills `product_mappings.biz_e_source_output_id` and final-product
`inventory_items.source_output_id` only where **exactly one** output of the same org has that
name (a final step's output, or one finished stock already carries; trimmed, case-insensitive).
Ambiguous or unknown rows stay NULL: their sales wait in Batch matching as `needs_product`.
Library stock is skipped (it has no output on purpose). Every filled row is recorded in
`nameid_fifo_backfill`; the downgrade restores NULL on exactly those rows and drops the table.

## Opening stock (after !790 merges)

`POST /api/core/opening-stock` (`app/core/backend/go_live.py`, owned by !790 until it merges)
creates finished lots by name. The opening row will pick a "Workflow – Output" and store its id,
so new opening stock can be sold. Ambiguous rows go to review. Added to this MR once !790 lands.

## Acceptance criteria → tests (`tests/test_nameid_fifo.py`)

| AC | Test |
|---|---|
| A sale of A never touches B's same-named lots, and vice versa | `test_fifo_takes_only_the_named_products_lots_never_a_same_named_other[a/b]` |
| A lot with no output is never drawn by name | `test_fifo_never_takes_a_lot_with_no_output_even_when_the_name_matches`, `test_fifo_refuses_a_name_where_the_output_id_goes` |
| Renaming does not change which lots drain | `test_renaming_the_product_and_its_lots_does_not_change_which_lots_drain` |
| Xero sync end to end (mocked Xero) | `test_xero_sync_end_to_end_each_sale_takes_its_own_products_stock` |
| Ambiguous legacy mapping lands in review, then is fixed by id | `test_a_mapping_with_no_output_lands_in_review_and_takes_nothing` |
| Review labels collide-safe, no UUIDs | `test_review_rows_label_colliding_products_and_show_no_ids`, `test_labels_disambiguate_colliding_names_and_never_show_ids` |
| Review stock counts only the mapped product | `test_review_stock_counts_only_the_mapped_products_lots` |
| Candidates / manual assign by identity | `test_candidates_are_the_mapped_products_batches_by_output_id`, `test_manual_assign_refuses_the_same_named_other_products_batch`, `test_lines_to_assign_carry_the_output_id_the_picker_asks_with` |
| consume-fifo API takes an id | `test_consume_fifo_api_takes_an_output_id_not_a_name` |
| Tenant isolation | `test_another_orgs_output_id_drains_nothing_and_cannot_be_stamped_on_stock` |
| Returns restore to the right lots | `test_a_return_finds_the_sale_line_by_product_identity_not_name`, `test_a_return_into_a_new_lot_keeps_the_products_identity_and_sells_again`, `test_a_credited_product_with_no_sale_line_reads_its_unit_by_identity` |
| Tastings and forecast | `test_a_tasting_line_links_only_to_bottles_of_the_same_product`, `test_a_forecast_counts_each_sale_for_its_own_mappings_output` |
| Backfill only unambiguous rows, reversible | `test_backfill_fills_only_unambiguous_rows_and_reverses_exactly` |

## Out of scope

- `CRMService` mapping import dedupe on `(biz_e_product_name, pattern)` (audit F10) and the
  table's unique constraint: `crm_service.py` is in open MR !794.
- Excise by name (wb NAMEID-EXCISE, waits for !790).
