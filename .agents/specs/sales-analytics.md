---
slug: sales-analytics
status: approved-unattended
source: .agents/reports/design-review/2026-11-17-mcp-costing-planning-analytics.md (A3, X1, A1); wb DR-P5A3
code: app/features/crm/services/sales_sources.py (RevenueTotal), app/features/crm/repositories/xero_invoice_repo.py,
  app/features/crm/services/{crm_service,home_sales,sales_overview,sales_trend}.py, app/features/crm/routes/api_routes.py
assumptions:
  - This spec describes the code on origin/main at e5f8cb82 (8 Dec 2026). It changes no behaviour.
    Where a figure doesn't follow the revenue rule, it is a "Known gap" with its wb id.
  - Revenue is ex GST in the base currency (X1, decided in !738). Converting foreign currency is
    not done: foreign documents are counted, never added.
  - The source of truth is the local copy of Xero (`xero_invoices`, `xero_invoice_line_items`,
    `xero_credit_notes`), synced from Xero. Nothing here calls Xero's API.
---

# Sales analytics: revenue figures and their rules

## Description

The Sales workspace and Home show revenue figures read from the local Xero copy. This spec states
the one revenue rule, which figures follow it, and the worked numbers that pin it. Figures that
don't follow it yet are listed as known gaps, so none of them is described as authoritative by
accident.

### The revenue rule (`sales_sources.RevenueTotal`)

For a set of documents in a period:

| Field | Rule |
| --- | --- |
| `total` | Σ ex-GST revenue of **authorised and paid** sales invoices (`invoice_type = ACCREC`) **less** ex-GST of authorised and paid credit notes (Xero `ACCRECCREDIT`; supplier credits, `ACCPAYCREDIT`, are synced into costing's purchase documents, never into `xero_credit_notes`), base currency only. Every line counts, including freight and other charges, so this is the invoice's revenue, not the product revenue that margins report |
| ex GST of a document | Xero's `sub_total`. Without it, `total − total_tax`. Without either, it is unknown (`document_revenue`) |
| `currency` | The base currency: `costing_settings.base_currency`, upper-cased, default `NZD` |
| `not_converted` | Count of documents (invoices **and** credit notes) in another currency. They are not added to or taken off `total` |
| `ex_gst_unknown` | Count of base-currency documents whose ex-GST amount can't be told. Not added, never guessed from the GST-inclusive total |
| `invoiced_inc_gst` | Σ Xero `total` of the same invoices less credit-note totals, **every currency, unconverted**. Kept under this name only so the old figure stays visible. It is not revenue |
| `invoice_count` | Count of invoices (any currency). Credit notes don't count |
| Statuses | `AUTHORISED` and `PAID` only. `DRAFT`, `SUBMITTED`, `VOIDED` and `DELETED` invoices and credit notes add nothing to any field |
| Amounts | Decimal, serialised as 2-dp strings, rounded half-up |

**Date basis.** A document belongs to the day and month of its Xero document `date` (the invoice
or credit-note date). It is not the due date, payment date or sync date. A credit note comes off
the month of **its own** date, not the month of the invoice it credits. Document dates are calendar
dates and are never shifted through a timezone. Periods are half-open `[start, end)`. An API that
takes an inclusive `end_date` adds one day.

**Worked example.** October 2026, base currency NZD:

| Document | sub_total | tax | total | Effect |
| --- | --- | --- | --- | --- |
| INV-1 AUTHORISED, NZD, tax-inclusive lines | 100 | 15 | 115 | +100 revenue, +115 inc GST |
| INV-2 PAID, NZD | 50 | 7.50 | 57.50 | +50, +57.50 |
| INV-3 DRAFT / SUBMITTED / VOIDED / DELETED | 9000 | 0 | 9000 | nothing |
| INV-4 AUTHORISED, USD | 500 | 0 | 500 | `not_converted` +1, +500 inc GST |
| CN-1 PAID, NZD | 20 | 3 | 23 | −20, −23 |
| CN-2 AUTHORISED, AUD | 50 | 7.50 | 57.50 | `not_converted` +1, −57.50 inc GST |
| INV-5 AUTHORISED, NZD, no sub_total, no tax | – | – | 230 | `ex_gst_unknown` +1, +230 inc GST |

October: `total` **130.00** (100 + 50 − 20), `invoice_count` 4 (INV-1, INV-2, INV-4, INV-5),
`not_converted` 2, `ex_gst_unknown` 1, `invoiced_inc_gst` **822.00**
(115 + 57.50 + 500 + 230 − 23 − 57.50). The tests pin each row on its own (AC table).

**Timezone and month edges.** An invoice dated 31 Oct is October revenue and one dated 1 Nov is
November revenue, whether the server runs in UTC or NZ time. What can differ is **today**, and so
which month is "this month". Each figure takes today from the server's `date.today()`. Production
runs in NZ time, so today is the NZ date there. A UTC host is still on the previous day until
12:00 or 13:00 NZ (Known gap G3).

### Figures that follow the rule

| Figure | Where | Shape |
| --- | --- | --- |
| Monthly sales | `GET /api/crm/analytics/monthly-sales?months=N` → `CRMService.monthly_sales` → `sales_trend` (be-cache) → `monthly_sales_totals` | Newest month first, the N most recent months **that have documents** (N clamped 1–24, default 12). Each row is the rule's fields + `month` (`YYYY-MM`) + `period_complete` (month < today's month) |
| Daily sales | `XeroInvoiceRepository.daily_sales_totals_for_period` (Home's month-to-date chart) | Days with documents in `[start, end)`, oldest first, each the rule's fields + `day` |
| Home totals | `GET /api/core/dashboard/summary` → `get_dashboard_overview` → `home_sales_figures` (be-cache) → `home_revenue` | The response's `sales` block carries `current_month_revenue` (this calendar month's `total`, a float) and `revenue_vs_last_month_pct` = round((current − previous) ÷ previous × 100, 1), null when last month's `total` is 0 or absent. Last month's figure is used only for that percentage and isn't returned. Daily sales for the 1st of the month through today feed `insight_series.revenue_goal_mtd`, a **cumulative** series of whole dollars: each day's `total` goes through Python `round()` (half to even) before it is added up, so it isn't a 2-dp revenue figure |
| Sales overview | `GET /api/crm/overview` → `sales_overview_analytics` (be-cache) | `current_month_revenue` and `revenue_vs_last_month_pct` as Home, plus `monthly_trend`: the six most recent months with documents from `monthly_sales_totals`, oldest first. Its `top_customers`, `top_products` and `product_sales_summary` don't follow the rule (G1, G2) |
| A customer's months | `GET /api/crm/customers/<id>/analytics` → `monthly_sales_totals_for_contact` | The rule applied to that customer's invoices, oldest month first, optional inclusive `start_date`/`end_date`. **Credit notes are not taken off**: a credit note isn't linked to a customer by id here. `total_revenue` = Σ of the monthly `total`s (float) |
| Period total | `sales_totals_for_period` (costing bridge and margins comparison) | The rule over `[start, end)`, `total` as a Decimal |

### Contact analytics (`GET /api/crm/analytics/customer-contact`)

Not revenue, but a date figure with the same status rule. A customer's last contact is the later
of their latest sale and their latest task:

- **Sale:** an `ACCREC` invoice, `AUTHORISED` or `PAID`, dated today or earlier, by invoice date.
- **Task:** a non-cancelled, visible task. It counts on the day it was completed, or the day it was
  raised while still open, if that day is today or earlier.
- `days_since_contact` = today − that date. The summary buckets customers as recent (≤ 30 days),
  cooling (31–90 days), stale (> 90 days) and never. Rows run never-contacted first, then the
  longest silence first, then by name. Only active customers (`is_customer`, not archived) of the
  caller's org are listed.

## Users & permissions

- Every route here is a GET and needs `sales.view` (`crm.*` read rule in `access_policy`; Home's
  sales block is skipped without it). The CRM feature must be enabled for the org.
- **tenant_scoped: yes.** Every query filters `org_id` explicitly: `xero_invoices`,
  `xero_invoice_line_items`, `xero_credit_notes`, `xero_contacts`, `crm_tasks`,
  `costing_settings`. be-cache keys are per org and checked against `sales.view` before a read.

## Acceptance criteria → tests

`rev` = `tests/test_sales_revenue_ex_gst.py`, `sac` = `tests/test_sales_analytics_contract.py`
(added with this spec), `crm` = `tests/test_crm.py::TestCRMAnalyticsAPI`,
`cn` = `tests/test_xero_credit_notes.py`.

| AC | Criterion | Test |
| --- | --- | --- |
| AC-S1 | Revenue is ex GST: a tax-inclusive invoice of 115 with 15 tax is 100; `invoiced_inc_gst` keeps 115; amounts are 2-dp strings rounded half-up | `rev::test_x1_a_tax_inclusive_invoice_of_115_with_15_tax_is_100_of_revenue`, `sac::test_ac_s1_amounts_are_two_decimal_strings_rounded_half_up` |
| AC-S2 | Without a sub-total, revenue is total − tax; with neither it is counted in `ex_gst_unknown`, never guessed | `sac::test_ac_s2_revenue_that_cant_be_told_ex_gst_is_counted_not_guessed` |
| AC-S3 | A foreign-currency invoice or credit note is counted in `not_converted` and never added or subtracted | `rev::test_x1_a_usd_invoice_is_not_added_to_the_base_currency_total`, `sac::test_ac_s3_a_foreign_currency_credit_note_is_counted_not_subtracted` |
| AC-S4 | The costing base currency decides what is foreign (default NZD) | `sac::test_ac_s4_the_costing_base_currency_decides_what_is_foreign` |
| AC-S5 | Only authorised and paid documents count; draft, submitted, voided and deleted invoices and credit notes, and supplier bills, add nothing | `sac::test_ac_s5_only_authorised_and_paid_invoices_and_credit_notes_count`, `crm::test_monthly_sales_totals_receivables_per_month_newest_first`, `cn::test_overview_period_and_monthly_revenue_subtract_authorised_partial_and_full_credits` |
| AC-S6 | Credit notes come off ex GST in their own month and don't add to `invoice_count` | `rev::test_x1_a_credit_note_comes_off_ex_gst`, `cn::test_overview_period_and_monthly_revenue_subtract_authorised_partial_and_full_credits` |
| AC-S7 | Months and days follow the document date in any process timezone; Home's month-to-date on the 1st is that day only | `sac::test_ac_s7_months_and_days_follow_the_document_date_in_any_process_timezone` |
| AC-S8 | Daily, period and customer-month totals use the same rule as monthly | `rev::test_x1_daily_and_customer_totals_use_the_same_ex_gst_rule`, `cn::test_overview_period_and_monthly_revenue_subtract_authorised_partial_and_full_credits` |
| AC-S9 | A customer's months are invoices only (credit notes not taken off) | `sac::test_ac_s9_a_customers_months_do_not_take_credit_notes_off`, `crm::test_customer_analytics_report_monthly_totals_and_top_products`, `crm::test_customer_analytics_end_date_is_inclusive` |
| AC-S10 | Monthly sales is newest first, months clamped 1–24 (default 12), with `period_complete` | `crm::test_monthly_sales_totals_receivables_per_month_newest_first`, `crm::test_monthly_sales_clamps_the_months_window`, `crm::test_monthly_sales_distinguishes_open_and_ended_calendar_months`, `crm::test_monthly_sales_empty` |
| AC-S11 | Home's this month, last month, receivables and daily month-to-date are live, tenant-isolated and exclude draft, voided, supplier and next-month documents | `tests/test_home_sales_projection.py::test_home_sales_totals_and_tasks_are_live_isolated_and_constant_query_count` |
| AC-S11b | `revenue_vs_last_month_pct` = round((this month − last month) ÷ last month × 100, 1): 120 against 100 is 20.0 (Sales overview; Home uses the same formula in `get_dashboard_overview`) | `tests/test_be_cache_security.py::test_sales_overview_is_identical_cached_and_uncached_and_tracks_each_new_table` |
| AC-S12 | Contact analytics: latest sale or task, recent/cooling/stale/never buckets and order; drafts, bills, future sales and cancelled tasks aren't contact | `crm::test_customer_contact_takes_the_latest_sale_or_task`, `crm::test_customer_list_and_detail_carry_the_contact_date` |
| AC-S13 | No figure reads another org's documents or customers | `crm::test_monthly_sales_totals_receivables_per_month_newest_first` (other org's invoice), `crm::test_customer_contact_excludes_other_orgs`, `crm::test_customer_analytics_never_expose_another_orgs_customer`, `tests/test_home_sales_projection.py` |

Run: `env -u ENVIRONMENT TZ=UTC uv run pytest tests/test_sales_analytics_contract.py tests/test_sales_revenue_ex_gst.py tests/test_xero_credit_notes.py tests/test_home_sales_projection.py "tests/test_crm.py::TestCRMAnalyticsAPI" -q`

## Known gaps (behaviour unchanged here)

None of these may be called authoritative until fixed.

| Gap | What the code does | wb |
| --- | --- | --- |
| **G1 Customer breakdown and customer rankings** | `GET /api/crm/analytics/customer-breakdown`, `GET /api/crm/analytics/rankings?entity=customers` and the Sales overview's `top_customers` use `customer_sales_breakdown`, which sums Xero `total` as a float: **GST-inclusive, every currency unconverted, credit notes not taken off**. A customer with one 115 NZD invoice (100 ex GST) shows 115. This is the pre-X1 figure, and X1's "customer" fix covered only `monthly_sales_totals_for_contact` | DR-A3-CUSTOMER-REVENUE |
| **G2 Product revenue in rankings** | `customer_product_breakdown`, `top_products` and `product_sales_summary` (product rankings, customers-by-product, product sales by store, a customer's top products, and the Sales overview's `top_products` and `product_sales_summary.total_revenue`) sum `line_amount` as entered: GST-inclusive when the invoice's lines were tax-inclusive, every currency, as floats | DR-A3-CUSTOMER-REVENUE |
| **G3 "Today" on a non-NZ host** | Home works out its own day in NZ time (`_APP_TZ`), but `get_dashboard_overview`, monthly `period_complete` and contact `days_since_contact` use the process's `date.today()`. On a UTC host before 12:00/13:00 NZ on the 1st, Home's month revenue is last month's while its daily chart is this month's. Production runs in NZ time, so production is unaffected | DR-A3-TODAY-TZ |
| **G4 Task day in the database timezone** | A task's contact day is `date(completed_at or created_at)` in the database session's timezone (UTC), so a task done at 08:00 NZ counts as the previous day | DR-A3-TODAY-TZ |
| **G5 Monthly sales skips empty months** | A month with no documents has no row, so `months=12` can reach back more than 12 calendar months | none: display choice, recorded here |
| **Foreign currency** | Never converted: a business that invoices abroad sees that revenue only as a count | L2 in the design review (deferred) |

## Data model

No change. **destructive: no.**

## External surfaces

None. Xero is read only through the local copy that the existing sync writes.

## Out of scope

- Fixing the known gaps above.
- Margins and cost of sales: `.agents/specs/live-cogs.md` (8.1f-2). Margins use the same ex-GST,
  base-currency line rule and return `unmapped` (A1, !738), but count only lines mapped to a product.
- Excise (`sales_excise`), churn risk, receivables ageing and the Xero sync itself.
