---
slug: production-planning
status: approved-unattended
source: .agents/reports/design-review/2026-11-17-mcp-costing-planning-analytics.md (P1–P5, X3); wb DR-P5A3
code: app/features/planning/ (forecast_service, engine, stock, batch_service, start_service, placement, routes)
assumptions:
  - This spec describes the code on origin/main at e5f8cb82 (8 Dec 2026). Where the code differs
    from the design review's intent, the difference is a "Known gap" with its wb id, not a
    silent fix. Amended by PLANNING-LOT-READINESS (lots count from their Ready Date: section 1,
    AC-P18 to AC-P21).
  - "Today" is the app server's `date.today()` (every planning route passes it in). Production runs
    in NZ time, so a planning day is an NZ calendar day. CI runs in UTC.
  - Quantities are Decimals in the workflow output's own unit. No unit is converted except a lot
    recorded in a convertible unit (stock.on_hand), and a lot that can't be converted is skipped
    with a reason.
---

# Production planning: stock cover, netting and the start check

## Description

The planner answers three questions for each product a business makes (a product here is a
**workflow output**, identified by `source_output_id`, never by its name):

1. **Stock cover.** How fast does it sell, when does it run out, and what should be made to keep
   a target number of weeks of cover? (`GET /api/core/planner/cover`, `forecast_service.cover`.)
2. **Netting.** When a demand is planned, how much of it do stock on hand and batches already
   planned cover, and how many physical batches make up the rest?
   (`POST /api/core/planner/demands/<id>/plan`, `batch_service.plan_demand`.)
3. **The start check.** Can this planned batch start now, and if not, why not?
   (`POST /api/core/planner/batches/<id>/start`; `start_service.evaluate_start`, `can_start_batch`,
   `start_batch`.)

Every number is computed on read from records. Nothing in this spec reserves stock or writes a
forecast, apart from the explicit **Plan it** action (`POST /api/core/planner/cover/plan`, AC-P11) and material commitments made by a
material check (`material_adapter`, out of scope here).

### 1. Stock on hand: which rule planning uses (X3)

The design review found four definitions of stock on hand (X3). Planning uses its own rule,
`stock.on_hand`, for stock cover, netting and promise dates, so they always agree with each
other. The rule is named `planning.usable` (`stock.AVAILABILITY_RULE`), and each planner response
that counts stock says so in `availability_rule` (`{id, description}`): the cover response, the
plan response and the promise. A lot counts when **all** of these hold:

| Rule | Code |
| --- | --- |
| Same organisation | `InventoryItem.org_id == org_id` |
| Identified as this output | `InventoryItem.source_output_id == output_id` or, only in its absence, a reviewed planning link to that output |
| Quantity above zero | `quantity > 0` |
| At the planning site | NULL site counts as the default site's; another site's lot doesn't count |
| Same owner | producer stock for producer demand; a contract customer's stock only for that customer's demand |
| Not under an open quality hold | `lot_holds` |
| Not flagged on hold, quarantined or in transit | `extra_data.on_hold / quarantined / in_transit`; a non-dict `extra_data`, or one carrying `contract_customer_id`, also excludes the lot |
| Not expired | `expiry_date` is NULL or on/after today |
| Less pending inputs | what an unfinished execution step has already recorded taking from the lot is subtracted |

**Ready Date.** Each counted lot is supply from its **Ready Date**, usable through its expiry
date. The Ready Date comes from the one readiness rule the execution consumption guard, the
output ready-date check and the inventory list already use
(`output_ready_date_check.resolve_lot_ready_instant`; the output's rule is found by its id, !807):

| Lot | Counts from |
| --- | --- |
| A Ready Date recorded at execution (`extra_data.ready_date_actual`) | that date |
| Its output has a fixed wait (`ready_date.mode = fixed_duration`) | the producing step's actual `completed_at` + the wait |
| Its output has no ready-date rule | today |
| The rule's date can't be worked out yet (set at execution with none recorded, e.g. a lot made before the rule was added; or the producing step hasn't completed) | **today**, as the consumption guard lets it be used now and the inventory list shows it as usable; the row's `unknowns` says "<n> <unit> of <lot> have no Ready Date recorded, so they count as ready now" (review of !824: leaving it out showed healthy stock as a stock-out) |

A ready instant becomes a planning day as the server's local calendar day of that instant, the
same clock as "today"; a lot ready at any time that day counts from that day, as a batch does. A
ready date in the past is today. A lot that expires before its Ready Date isn't counted. Before
its Ready Date a lot is **resting**: it isn't stock today, and it arrives in the run-out walk, in
netting and in a promise on its ready date, the way a planned batch does.

Costing's stock value, `stocktake.stock_position` and the inventory list use other rules.
Unifying them is X3, not this spec.

**Worked example (AC-P8):** 30 bottles made as the output, plus a same-named "Gin" lot of 500 with
no output id, an expired lot of 400 and a lot of 300 flagged on hold. Stock on hand is **30**.
In Planner → Keep in stock, a producer can review finished lots at the chosen site and link one
to a published workflow output with compatible units. Linking the 500 bottles raises on-hand
stock to **530**. Removing the link returns it to **30**. The producer chooses each lot and
output explicitly. A recorded inventory output always takes precedence. Existing links remain
removable after depletion or subsequent classification. Neither condition allows a new link. Links apply only to
planning and leave lineage, FIFO and costing unchanged. The normal availability filters apply.
GET `/api/core/planner/lot-links` needs `production.view`. POST to that path plus the lot ID
needs `production.record`, audits the old and new link, and rejects a stale selection with 409.

**Worked example (AC-P18):** Gin is bottled with a three-week wait and sells 10 a week. 20
bottles were bottled 30 days ago (ready since day −9) and 100 were bottled today (ready on day
21). `on_hand` 20, `resting` 100, `available` 120. The 20 last 14 days, so it runs out on
**day 14**, before the 100 are ready: they can't cover demand due sooner. Counting the 100 as
stock today said day 84. Had the 100 been bottled 7 days ago (ready day 14), they arrive as the
20 run out and it runs out on **day 84**.

### 2. The stock-cover row: every number, with its formula

Inputs per product: the sales lines from every connected sales source
(`sales_sources.sale_lines`). A line counts for an output only through its product mapping's
`biz_e_source_output_id`. Lines whose mapping names no output are listed once under
`unmapped_products` (by product name, for display only).

| Field | Formula |
| --- | --- |
| `window_weeks` | `N`, the sales window: query `weeks`, default 12, 4–52 inclusive, otherwise 400 |
| `rate_weeks` | `N`, unless the output's first sale falls inside the window: then `min(N, max(2, ceil(days since first sale / 7)))` |
| `rate_note` | Says when `rate_weeks < N` ("First sold 3 weeks ago, so the rate is over those 3 weeks, not 12"), or when the 2-week minimum applies |
| base rate | units sold in `[today − N weeks, today)` ÷ `rate_weeks` |
| `seasonality_factor` | Only when **this output's** first sale is at least 364 days ago: `ahead ÷ before`, clamped to 0.25–4. `ahead` = units in last year's next N weeks `[today−364d, today−364d+N wk)` ÷ N. `before` = units in last year's trailing weeks `[today−364d−B wk, today−364d)` ÷ B, where B = N, or the whole weeks between the first sale and `today−364d` when it first sold inside them. No factor when B < 2 or `before` is 0 |
| `seasonality` | The note: with a factor, "Last year the next N weeks sold P% of the B weeks before them" (P = clamped factor × 100); otherwise the reason there is none |
| `weekly_rate` | base rate × factor (or the base rate when there is no factor), shown to 2 dp, trailing zeros dropped |
| `on_hand` | Σ stock on hand (section 1) whose Ready Date is today or earlier |
| `resting` | Σ stock on hand (section 1) whose Ready Date is after today |
| `resting_note` | "<resting> <unit> resting until <first ready day>" ("… or later" when the lots are ready on different days), when `resting` > 0; also appended to `sentence` |
| `planned` | Σ quantity of live, **unblocked** batches of this output at this site, for the producer: status `planned`, or `started` with the execution still pending/in progress, whose demand is still open (a started batch for a sales demand counts even once its sales are filled). A batch whose use-by date is before its ready date isn't counted. Unlike a lot, a batch with no site counts only when no site is chosen: at the default site, only batches stored with that site's id count (`stock.planned_output`) |
| `blocked` | Σ quantity of live batches with status `blocked`, by the same rules |
| `blocked_note` | "<blocked> <unit> in blocked batches aren't counted until they can start", when `blocked` > 0 |
| `ordered` | Σ open **manual, sales and input** demand for this output and unit, at **every** site: a demand carries no site, so a multi-site business sees each site's cover reduced by all its orders and waiting sales. Forecast demand is the plan itself, and contract demand is met from the customer's own stock, so neither is counted |
| `available` | `on_hand + resting + planned − ordered` (a total with no timing: the run-out date handles timing) |
| `runs_out_on` | See below |
| `target_weeks` | The stock target's weeks of cover at this site (0 < w ≤ 104, 2 dp), or null |
| `batch_quantity`, `elapsed_days` | From the output's planning setting: batch size, and `ceil(elapsed_seconds / 86400)` of the workflow's critical path |
| `suggestion` | See below |
| `unknowns` | Each missing input as a sentence: no sales source, no mapping sells this output, no batch size set, a lot in a unit that can't be converted, a lot with no Ready Date yet |

**Run-out date.** Rate 0: `today` if `available ≤ 0`, otherwise none. Rate > 0:
`engine.days_until_out(stock + planned batches, weekly_rate, withdrawals = each open manual
order as (due_date, quantity))`. Each supply is drawn only from its ready date (lot: its Ready
Date, section 1; batch: `theoretical_ready_date`, else proposed start + `elapsed_days`) and only through its
expiry date, first-expiring first. Each order is taken whole on its due date (today if overdue).
The answer is the first day nothing is left, even if a later batch would restock it, rounded
down to whole days. Over 5 years there is no date, and the summary says "Lasts more than 5
years".

**Suggestion** (only with a target, a rate and a batch size):
`horizon = target_weeks × 7 + elapsed_days` days;
`ready = Σ lots (on hand and resting), planned **and blocked** batches whose ready date is within the horizon`;
`need = weekly_rate × horizon ÷ 7 − ready + ordered`. If `need > 0`:
`batches = ceil(need ÷ batch_quantity)`, `quantity = batches × batch_quantity`,
`due_date = max(today, runs_out_on or today)`, `plan_by = max(today, due_date − elapsed_days)`.
A blocked batch counts here, though not in `available`: it is already planned and needs
unblocking, not repeating.

Display only, not part of the contract (no AC pins it): rows are sorted by run-out date (none
last), then name, and a product appears when it sold in the last year, has a target, or an active
mapping sells it.

### 3. Worked examples (design review P1–P3, fixed in !742)

**P1. The seasonal factor compares like with like.** The year averages 100 a week. It sold 150 a
week from October to December and 80 a week from January to March. On 31 December, with a
12-week window, the trailing rate is 150. Last year the next 12 weeks sold 80 a week against 150
a week in the 12 weeks before them, so the factor is 80 ÷ 150 = **0.53** and the forecast is
**80 a week**. The old rule divided by the annual average and forecast 150 × 80 ÷ 100 = 120, which
counted the season twice. The factor is clamped: last year's next weeks at 10 a week against 100
before them is ×0.1, held at **×0.25** (AC-P3).

**P2. Run-out walks supply by its ready date; blocked batches are not stock.** 30 on hand, selling
10 a week, with a 100-bottle batch ready in 8 weeks: it runs out on **day 21**. Adding the batch to
today's stock said week 13. A second example has 100 on hand, 100 ready on day 20, an order for
100 due on day 30, and sales of 10 a week. It runs out on **day 70**: (200 − 100) units hold
70 days of sales at 10 a week, and the order doesn't take today's stock early. A blocked batch of
500 ready in a week leaves `planned` 0, `blocked` 500, `available` 30 and a run-out on **day 21**.
With an 8-week target it suggests nothing: 8 weeks plus 2 days at 10 a week is 83, which is less
than 30 + 500.

**P3. A new product is rated over the weeks it has been selling.** First sold 15 days ago at 30 a
week, 90 in all, on a 12-week window: `rate_weeks` 3, rate **30 a week**, not 90 ÷ 12 = 7.5. First
sold 3 days ago with 30 units: the 2-week minimum gives **15 a week**, and the note names the
minimum.

**Suggestion.** 10 a week, 50 on hand, batch size 250, elapsed 2 days and an 8-week target. It
runs out on day 35 (50 ÷ 10 × 7). The horizon is 58 days and need = 10 × 58 ÷ 7 − 50 = 32.9, so
the suggestion is **1 batch of 250**, due day 35 and planned by day 33. The sentence reads
"Gin runs out <day 35> at 10 bottles a week; plan 1 batch by <day 33>."

### 4. Netting a demand (`plan_demand`)

The demand competes with every other open, non-forecast demand for the same output, unit and
owner, earliest due first (then priority, then id), for stock on hand plus batches already
planned for **other** manual, contract and sales demand (section 4b). A lot is supply only from its Ready Date
(section 1): a resting lot can't meet demand due before it is ready, and can meet demand due on
or after it. The response carries `availability_rule`. Only the chosen demand's shortfall is rounded up
to whole batches of the setting's size, dated backwards from its due date (never before today)
along the workflow's critical path. When stock covers it, nothing is planned. A forecast demand
(from Plan it) is already net, so it is planned on its own, against no stock. At most 500
physical batches per request. Each batch stores `covered_quantity` and `shortfall_quantity` in its
snapshot.

### 4b. Sales waiting for stock (`sales_sync`)

An approved or paid sale invoice line, dated on or after the go-live date and within 180 days, that
sells a product linked to a workflow output and has no sale lines yet (batch matching took no stock) is
waiting. Each output gets one demand, `source='sale'`, `source_ref='sale:<output id>'`: quantity = the
units waiting, due = the earliest invoice date, reference = how many invoices (never whose). With no
go-live date there is none. `POST /api/core/planner/replan`, which the board and Planner call as they
load, refreshes it before re-planning. Nothing waiting: fulfilled, and its unstarted batches are
cancelled with a "What the planner changed" entry; more sold: reopened. Cancelling dismisses the sales it
counted for good (`sale_lines`): only later ones reopen it, for themselves alone. Credit notes come off
(`_less_credited`): a line's credited units, less any that physically came back, on the invoices the
credit is applied to, for the same output. A credit applied to no invoice, or with no product, changes
nothing. A sale to a contract customer (by the Sales contact linked to them) of an output on one of
their confirmed or completed orders is left out: the order is the demand, and its goods leave by
dispatch. Its finished batches stop counting
towards it (`current_batches`), since their output has already come off what is waiting. Batches are
planned only when a person asks. Tests: `tests/features/planning/test_sales_demand.py`.

### 4c. What planned batches need (`input_sync`)

An input of a planned batch that names another workflow's output becomes demand for that output:
`source='input'`, `source_ref='input:<output id>'`, one per output. Quantity = the recipe quantity of every
batch that hasn't taken it (unstarted, or started with that step unfinished and nothing recorded), in the
output's unit; due = the earliest start; priority = the highest. `sale_lines` holds the batch ids it counts
and the ones a person dismissed by cancelling it. Outputs in a circle of workflows are left out. It is
refreshed after every replan (`replan_with_inputs`, which repeats the two until neither changes) and after
batches are planned or a demand is cancelled.

An open manual demand for the same output is the same need (`batch_service.same_need`): neither competes with
the other for stock, and each counts the other's batches whenever they are ready, so the larger of the two is
made; `ordered` in stock cover counts the larger too. When re-sizing, only the input demand gives way. Like a sales demand, finished batches stop counting
towards it. Tests: `tests/features/planning/test_input_demand.py`.

### 4a. Promise dates for a new order (`promise.promise`)

`GET /api/core/planner/promise` answers "when could a new order for n be ready?" from the same
stock (section 1). `in_stock` is what is ready today and `resting` what is waiting for its Ready
Date; both and `availability_rule` are in every answer. When `in_stock` covers n, the answer is
today, from stock. Otherwise the answer is the earlier of: the first day lots already made
cover n, counting each from its Ready Date (`from: "stock"`, "Ready <day> from stock: …"), and
the day batches for n − `in_stock` would be ready (`from: "plan"`). A lot out of date by a day
isn't counted on that day (`::test_ac_p21_a_promise_does_not_count_a_lot_that_is_out_of_date_by_the_day_it_answers`). When no batch date can be
given (unknown timings, too many batches, no capacity), a stock answer is given if there is one.

### 5. The start check (B4)

A batch can start only when **all** of these hold. Each is recalculated from records at the
moment of asking: no stored flag or request field grants clearance.

| Check | Blocker text (examples) | Code |
| --- | --- | --- |
| Not cancelled or started; proposed start is today or earlier | "Move the proposed start to today before starting early" | `start_batch` |
| Revision matches and demand is open | "This batch changed; reload before starting" / "This demand is no longer open" | `start_batch` |
| Workflow unchanged since planning, current version pinned, native quantity equals the batch | "Workflow changed; review and replan this batch" | `start_batch`, `_validate_recipe` |
| Ready-date rules readable | "Output ready-date settings need review" | `snapshot.start_reasons` |
| **Materials**: the latest material check exists and wasn't short; each committed lot still exists, isn't on quality hold, isn't expired, and has enough left after pending inputs and other batches' claims. A recipe with no bought-in inputs needs no commitment | "Materials have not been checked", "Not enough materials to start", "Only 2 kg of Juniper is left on hand; this batch holds 5 kg" | `_material_blockers` |
| **Capacity**: no assigned resource group goes over its day capacity from today on, counting every other live batch at the site. A site with no capacity setting is not constrained | "Still is full on 9 Dec (900 of 480 minutes)" | `_capacity_blockers`, `placement` |
| **Compliance**: the org's enabled industry module says the site may produce on the start day. NZ alcohol: a food registration covering manufacturing at the site on that day | "No food registration covers manufacturing at Main on 9 Dec; record it under Compliance, Food registrations" | `_compliance_blockers` |

`start_batch` also requires an `Idempotency-Key` (8–110 characters). A retry with the same key
returns the same execution, and the key can't be reused for another batch.

## Users & permissions

- Reading the cover, board and start state: `production.view`. Saving targets, planning,
  Plan it, starting and replanning: `production.record` (`access_policy`). CSRF on every POST.
- **tenant_scoped: yes.** Every query filters `org_id` explicitly: `inventory_items`,
  `planning_demands`, `planning_batches`, `planning_stock_targets`,
  `planning_workflow_settings`, `planning_material_*`, `planning_capacity_settings`,
  `product_mappings`, `xero_*` (through `sales_sources`), `executions`, `lot_holds`. Another
  org's sales, stock, targets or batches never count, even when they name this org's output id.

## Acceptance criteria → tests

Tests are in `tests/features/planning/` unless stated. `ds` = `test_demand_sources.py`,
`sc` = `test_stock_cover_contract.py` (added with this spec), `csr` = `test_capacity_start_replan.py`.

| AC | Criterion | Test |
| --- | --- | --- |
| AC-P1 | The rate is units sold in the window ÷ window weeks; a sale outside the window doesn't count | `ds::test_rate_runs_out_and_a_target_suggests_whole_batches_with_a_plan_by_date` |
| AC-P2 | P3: an output first sold inside the window is rated over whole weeks since its first sale (min 2), with `rate_weeks` and `rate_note` | `ds::test_a_new_product_is_rated_over_the_weeks_since_its_first_sale`, `ds::test_another_orgs_sales_targets_and_stock_never_count` |
| AC-P3 | P1: with a year of **its own** sales, the factor is last year's next N weeks ÷ last year's same trailing N weeks (or the weeks it sold in, min 2), clamped 0.25–4; otherwise none, with the reason | `ds::test_the_season_compares_last_years_next_weeks_with_last_years_same_trailing_weeks`, `ds::test_with_a_years_sales_the_coming_weeks_are_scaled_by_last_years_season`, `ds::test_a_season_compares_with_as_much_of_last_years_trailing_weeks_as_it_sold_in`, `ds::test_seasonality_needs_a_year_of_that_products_own_sales`, `sc::test_ac_p3_the_seasonal_factor_is_clamped_to_a_quarter` |
| AC-P4 | P2: run-out draws each supply from its ready date until its expiry, takes orders on their due dates, and stops at the first day nothing is left | `ds::test_days_until_out_draws_each_supply_from_its_ready_date_until_it_expires`, `ds::test_days_until_out_takes_each_order_on_its_due_date`, `ds::test_a_batch_ready_later_does_not_hide_a_stock_out_before_it_arrives`, `ds::test_an_order_due_after_a_batch_arrives_does_not_take_todays_stock` |
| AC-P5 | Rate 0 gives no run-out date with stock and today without; past 5 years there is no date | `sc::test_ac_p5_no_sales_in_the_window_is_a_zero_rate_with_no_run_out_date`, `ds::test_stock_that_lasts_beyond_the_horizon_has_no_runs_out_date` |
| AC-P6 | P2: blocked batches are reported in `blocked` + `blocked_note`, are not in `planned`/`available`/run-out, and do count against the suggestion | `ds::test_a_blocked_batch_is_reported_but_not_counted_as_stock` |
| AC-P7 | `available = on_hand + planned − ordered`; `ordered` is open manual, sales and input demand only (not forecast, not contract), at every site | `ds::test_available_counts_planned_batches_and_takes_off_open_orders`, `sc::test_ac_p7_a_contract_order_is_not_in_the_producers_ordered`, `sc::test_ac_p7_a_manual_order_comes_off_every_sites_cover`, `ds::test_an_order_due_after_a_batch_arrives_does_not_take_todays_stock` (its forecast demand isn't in `ordered`) |
| AC-P8 | Stock on hand follows section 1's rule: same recorded or explicitly linked output id, site, owner; not expired, quality-held or flagged (on hold, quarantined, in transit, non-dict JSON, contract marker); less inputs recorded on unfinished steps | `sc::test_ac_p8_on_hand_counts_only_usable_lots_made_as_that_output`, `test_lot_links.py::test_review_and_revoke_via_api`, `sc::test_ac_p8_hold_flags_in_a_lots_json_keep_it_out_of_stock`, `sc::test_ac_p8_an_input_recorded_on_an_unfinished_step_comes_off_on_hand`, `ds::test_held_expired_and_other_org_stock_is_never_counted`, `ds::test_a_lot_under_a_quality_hold_is_not_stock_until_released`, `ds::test_contract_demand_is_not_met_from_the_producers_own_stock`, `ds::test_stock_cover_targets_and_plan_it_follow_the_chosen_site` |
| AC-P9 | The suggestion is whole batches covering target weeks + elapsed days, planned by run-out − elapsed days; nothing when covered | `ds::test_rate_runs_out_and_a_target_suggests_whole_batches_with_a_plan_by_date`, `ds::test_a_target_already_covered_suggests_nothing` |
| AC-P10 | Unknown inputs stay unknown with a reason; unmapped products are listed | `ds::test_unknowns_stay_unknown_with_a_reason` |
| AC-P11 | Targets: 0 < w ≤ 104, 2 dp, set/changed/cleared per site; Plan it turns the suggestion into one forecast demand, idempotent on its key, refused without a target or a shortfall | `ds::test_invalid_targets_are_refused`, `ds::test_a_target_is_set_changed_and_cleared_and_foreign_outputs_are_refused`, `ds::test_plan_it_creates_a_forecast_demand_planned_in_one_go_and_a_retry_repeats_it`, `ds::test_plan_it_without_a_target_or_a_shortfall_is_refused` |
| AC-P12 | Netting: a demand plans only its shortfall; earlier-due demand takes stock first; other demand's batches are supply; more than 500 batches in one request is refused | `ds::test_a_demand_covered_by_stock_on_hand_plans_no_batches`, `ds::test_a_demand_only_plans_its_shortfall`, `ds::test_earlier_due_demand_takes_the_stock_first`, `ds::test_batches_already_planned_for_another_demand_count_as_supply`, `test_batches.py::test_plan_limit_and_tenant_scope_injection_are_rejected`, `test_engine.py` (all) |
| AC-P13 | Start check, materials: unchecked, short, quality-held, used-up or over-claimed lots block; enough held stock clears | `csr::test_a_batch_whose_materials_were_never_checked_cannot_start`, `csr::test_a_short_batch_cannot_start`, `csr::test_held_and_on_hand_materials_clear_the_start_and_start_consumes_them`, `csr::test_a_lot_put_on_quality_hold_after_the_check_blocks_the_start`, `csr::test_stock_used_since_the_check_blocks_the_start`, `csr::test_two_starts_can_never_take_more_than_the_lot_has`, `csr::test_nonfinite_recorded_input_blocks_start_without_crashing` |
| AC-P14 | Start check, capacity: a full resource group blocks; no capacity setting means no constraint | `csr::test_a_full_still_blocks_the_start`, `csr::test_a_site_without_capacity_settings_is_not_constrained` |
| AC-P15 | Start check, compliance: the site's module can block | `csr::test_the_sites_compliance_module_can_block_the_start` |
| AC-P16 | No stored flag or payload clears a start; start is idempotent, version-pinned and never scales the recipe | `test_batches.py::test_unchecked_start_cannot_be_unlocked_by_database_flags_or_payload`, `::test_can_start_requires_fresh_trusted_checks_and_available_site`, `::test_start_requires_valid_retry_key`, `::test_concurrent_start_retries_create_one_execution`, `::test_start_pins_exact_version_even_when_recipe_definition_is_identical`, `::test_start_never_scales_native_recipe_to_a_planner_quantity`, `::test_start_cannot_ignore_pin_date_stale_revision_or_cancelled_demand` |
| AC-P18 | Section 1: a lot counts from its Ready Date (fixed wait from actual completion, or a recorded date); one that expires before it is ready never counts. Resting stock is in `resting`, not `on_hand`; it arrives in the run-out walk on its ready date and counts toward the suggestion only when ready within the horizon | `test_lot_readiness.py::test_ac_p18_a_lot_resting_three_weeks_is_not_stock_today`, `::test_ac_p18_a_resting_lot_restocks_the_run_out_walk_on_its_ready_date`, `::test_ac_p18_a_resting_lot_counts_toward_the_suggestion_only_when_ready_within_the_cover`, `::test_ac_p18_a_lot_that_expires_before_its_ready_date_never_counts` |
| AC-P19 | A lot whose output has a ready-date rule but no date recorded counts as on hand today, and `unknowns` says so | `test_lot_readiness.py::test_ac_p19_a_lot_with_no_ready_date_recorded_counts_now_and_says_why`, `::test_ac_p19_a_lot_whose_producing_step_has_not_completed_counts_now`; the guard and the planner share the rule: `::test_ac_p18_the_consumption_guard_reads_the_same_ready_date_as_the_planner` |
| AC-P20 | Netting takes a resting lot only for demand due on or after its Ready Date | `test_lot_readiness.py::test_ac_p20_netting_takes_a_resting_lot_only_from_its_ready_date` (due sooner / due later) |
| AC-P21 | A promise counts only ready stock as in stock now; resting stock answers when it is ready sooner than new batches; responses name the availability rule | `test_lot_readiness.py::test_ac_p21_a_promise_does_not_count_resting_stock_as_in_stock_now`, `::test_ac_p21_a_promise_waits_for_resting_stock_when_it_is_ready_sooner_than_a_batch`, `::test_ac_p18_a_lot_resting_three_weeks_is_not_stock_today` (cover's `availability_rule`) |
| AC-P17 | Tenant isolation and permissions on every planning route | `ds::test_another_orgs_sales_targets_and_stock_never_count`, `ds::test_new_routes_need_the_planner_permissions`, `test_batches.py::test_other_org_cannot_read_mutate_or_start_plan_and_db_rejects_foreign_demand`, `::test_all_new_mutation_routes_enforce_real_csrf` |

Run: `env -u ENVIRONMENT TZ=UTC uv run pytest tests/features/planning -q` (date-sensitive: also run
with NZ time).

## Known gaps

| Gap | What the code does | wb |
| --- | --- | --- |
| **Raw material readiness** | The material check (`material_adapter.resolve_availability`) still counts a raw lot as available today; only finished stock (section 1) waits for its Ready Date | none: out of scope here (materials are their own spec) |
| **Out-of-stock weeks** | A week with no sales because there was no stock counts as zero demand (P3 ASSUMPTION in !742), so the rate after a stock-out is understated | none: a decision for the founder |
| **One stock rule per operation** | Costing, stocktake and the inventory list each count stock differently (X3) | X3 in the design review |
| **Orders have no site** | `ordered` and the run-out's order withdrawals take every open manual order off each site's cover, because `planning_demands` has no site column | none: found in the !814 review, needs a decision before multi-site planning. Pinned by `sc::test_ac_p7_a_manual_order_comes_off_every_sites_cover` |
| **NZ time only** | "Today" is the server's local date; a non-NZ business would see day edges in NZ time | design review "Gaps" |

## Data model

Adds `planning_lot_links` with one tenant-scoped link per reviewed lot. Reads `planning_*`, `inventory_items`, `lot_holds`, `executions`, `execution_steps`,
`product_mappings`, `xero_invoices`, `xero_invoice_line_items`. **destructive: no.**

## External surfaces

None new. The sales rate reads the local Xero copy through `sales_sources`, never Xero's API.

## Out of scope

- Changing any behaviour beyond lot Ready Dates (PLANNING-LOT-READINESS) and reviewed links (DR-P4-LEGACY-LOTS), including the known
  gaps above.
- Order promise dates (`promise.py`), the board's day/week views, replan triggers, material
  check internals (`material_adapter`, `materials.py`) beyond the blockers they produce.
  `docs/planner-material-observations.md` and `docs/planner-capacity-observations.md` describe them.
- Sales revenue figures: `.agents/specs/sales-analytics.md`.
