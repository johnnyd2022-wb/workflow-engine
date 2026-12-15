# SPEC: sales_without_xero
status: approved-unattended (founder review required on the F-questions below before SALES-NX-INVOICES merges)
name: Sales without Xero (native Biz-E invoices, print, optional Xero push)
slug: sales_without_xero
blueprint: app/features/crm/ (extends the existing Sales blueprint; no new blueprint)
url_prefix: /crm, /api/crm (existing)

wb: SALES-NX-SPEC (this spec). Build tasks: SALES-NX-INVOICES, SALES-NX-INVOICE-UI, SALES-NX-PRINT,
SALES-NX-CREDITS, SALES-NX-XERO-PUSH, SALES-NX-E2E. Founder ask 2026-12-16.

## Sizing verdict (read this first)

We are close on the **read** side and missing the **write** side.

- Every Sales read works today with `crm_enabled` on and no Xero tenant. A probe against a private
  test DB (org with no `xero_tenants` row, one customer added in Biz-E) got 200 with empty data from
  every Sales GET API it called (overview, customers, invoices, returns, tasks, analytics, matching,
  mappings, config: 21 endpoints), and every `/crm*` page rendered. The only non-200s were a missing
  date parameter, a wrong path in the probe, and the excise module gate. Customers with `source='bize'` already exist
  (CRM-DIRECT-IMPORT, !664). Tasks, notes, matching config, product mappings and stand-alone returns
  have no Xero dependency.
- Overview, rankings, analytics, recall, excise, CCA transfers, tastings, returns, home figures and
  FIFO reconcile all read `xero_invoices` / `xero_invoice_line_items` / `crm_sales_fifo_allocations`
  directly, joined on the string `xero_invoice_id`. If native invoices are **rows in those same
  tables** (a `source` column, as contacts already have), every one of those readers sees them with
  no change. That is the main reason for the data-model choice below, and why the build is small.
- What is genuinely missing: (1) creating/authorising/voiding/paying an invoice without Xero
  (today `POST /api/crm/customers/<id>/invoices` returns **400 "Customer is missing Xero contact
  id"** for a Biz-E customer, `crm_service.py:470`, and only ever creates a Xero draft);
  (2) a Biz-E invoice document (PDF/print is proxied from Xero, `crm_service.py:563`); (3) org
  invoice identity (no GST number, address, logo or bank details anywhere in the schema);
  (4) Xero-only copy and a dead sync line on several pages; (5) pushing to Xero later without a
  duplicate on the next pull; (6) a money credit note without Xero (the *stock* side of returns
  already works without one).

Estimate: one backend MR (M), one UI MR (S–M), one print MR (S–M), push (M), credits (S–M).
`SALES-NX-PAGES` is folded into `SALES-NX-INVOICE-UI` (it is copy-level, and one UI MR means one
founder approval round instead of two).

## Audit: Sales with crm_enabled and no Xero tenant

Probe: throwaway test (not committed) on `workflow-engine-test_salesnx`, org from
`tests/test_crm.py` fixtures, no Xero tenant, one customer added via `POST /api/crm/customers`
(201, `in_xero: false`). Pages: all `/crm*` pages 200. Excise, margins and recalls were 404 on the
fixture org because their module/costing gates were off (not a Xero dependency: they read through
`sales_sources.sale_lines()`).

### Breaks
| Where | What happens |
|---|---|
| `crm_service.py:470` `create_customer_invoice` | 400 "Customer is missing Xero contact id" for every Biz-E customer; with a Xero tenant it only creates a Xero DRAFT (`:488`, founder rule 2026-12-08). |
| `templates/crm/customer_detail.html:52` | "New invoice" button is shown for every customer and ends in the 400 above. |
| `crm_service.py:563` `get_invoice_pdf`, `:587` `get_invoice_view_url` | Xero-only; a non-Xero invoice has no document. `overview.html:574` "Download PDF" and `customer_detail.html:316` "Download" call it. |
| `models/xero_invoice.py` | `xero_invoice_id` and `xero_tenant_id` are NOT NULL; nothing else can be stored. |
| `models/xero_credit_note.py` | `xero_credit_note_id`, `xero_tenant_id` NOT NULL: no money credit without Xero. |

### Shows Xero-only copy, or a dead control
| Where | What |
|---|---|
| `customer_detail.html:251` | `_xero_sync.html` included unconditionally (not in `x-if` like `customers.html:21`, `configuration.html:45`): "Not synced from Xero yet" and a disabled "Sync now" for orgs with no Xero. |
| `customer_detail.html:260` | Empty state "This customer has no invoices synced from Xero." |
| `customer_detail.html:556, 566, 636` | Invoice form copy: "Saved to Xero as a draft…approve it in Xero", "From the customer's Xero payment terms", "Xero applies the account's default rate". |
| `overview.html:95` | "Sync Xero or add the customer under Customers". |
| `overview.html:187` | "Revenue appears here once invoices are authorised in Xero." |
| `overview.html:298`, `:333` | "Xero products needing a mapping", "Customers with authorised Xero orders". |
| `analytics.html:52, 69, 77` | "paid and authorised Xero invoices", "Xero item groups", "Xero item / Xero line quantity". |
| `analytics.html:175` | "No customers yet. Sync Xero to bring them in." |
| `analytics.html:214` | "Update contacts in Xero, then sync." |
| `excise.html:28` | "Connect Xero and sync your invoices…" |
| `access_policy.py:50-61` | `sales.record` / `sales.manage` descriptions say invoices are authorised in Xero. |

### Works, no change needed
Customers list/detail/add/edit/import (`source='bize'`), notes, tasks and lanes, contact
completeness, churn, traceability config, product mappings and final-products list, matching
queue, stand-alone returns (`POST /api/crm/returns` with no credit note), configuration page
(Xero is already shown as an optional connection there), integrations page.

### Permissions as built
`sales.view`, `sales.record`, `sales.manage` exist (`access_policy.py:44-61`, route table
`:452-469`). `sales.revenue` is in the roadmap (0.4a) but **not implemented**; money is under
`sales.view`. This spec uses the three that exist.

## Description

An org that does not use Xero can run Sales fully in Biz-E: add customers, create, authorise,
void and mark paid its own invoices, print them as a Biz-E-branded document, and have every Sales
report (overview, rankings, analytics, excise, FIFO/batch matching, recall, margins, returns,
forecast, home figures) count them exactly as they count Xero invoices. All data stays in Biz-E.
If the org later connects Xero, it may opt in to pushing authorised Biz-E invoices to Xero; the
pushed invoice is never pulled back as a second sale.

## Users & permissions
- roles: unchanged role sets. `sales.view`: see invoices, print/download. `sales.record`: create and
  edit drafts, authorise, void, record payment, issue credit notes (authorising takes stock, as an
  invoice authorised in Xero does today; GL-S01). `sales.manage`: invoice settings (identity,
  numbering, branding), Xero push opt-in, retry push.
- tenant_scoped: yes. Every new row carries `org_id` (TenantScoped); every lookup filters by
  `g.org_id`; another org's invoice id returns 404 (via `_log_access_denied`, as today).
- ASSUMPTION: authorise needs `sales.record` only, not `inventory.adjust` (rejected: also requiring
  `inventory.adjust`, because authorising in Xero has never needed it and the stock effect is the
  same FIFO path). Founder question F7.

## Data model

**Recommendation: generalise `xero_invoices` / `xero_invoice_line_items` with a `source` column,
exactly as `xero_contacts` did** (rejected: a new `sales_invoices` table, because ~12 readers and
5 foreign tables join on `xero_invoices.xero_invoice_id`, and each would need a union or a second
code path, the bug surface this feature should avoid). Table names stay (a rename is out of scope).

- `xero_invoices`
  - add `source varchar(10) NOT NULL DEFAULT 'xero'` (`'xero' | 'bize'`); existing rows backfill to
    `'xero'` by the server default.
  - `xero_invoice_id` stays NOT NULL and remains **the internal sale key**. A Biz-E invoice gets
    `'bize:' || id` at creation and it **never changes**, including after a push. All allocations,
    returns, CCA departures, tastings links and sourcemap links key on it.
  - `xero_tenant_id` becomes nullable; CHECK `ck_xero_invoices_tenant_unless_bize`:
    `source = 'bize' OR xero_tenant_id IS NOT NULL`. CHECK `source IN ('xero','bize')`.
  - add `pushed_xero_invoice_id varchar(100) NULL`, `xero_push_status varchar(20) NULL`
    (`synced | failed`), `xero_push_error text NULL`, `xero_pushed_at timestamptz NULL` (same
    names/semantics as contacts). Partial unique index on `(org_id, pushed_xero_invoice_id)`
    WHERE NOT NULL.
  - add `authorised_at timestamptz NULL`, `authorised_by uuid NULL FK users SET NULL`,
    `voided_at timestamptz NULL`.
  - Partial unique index `(org_id, invoice_number) WHERE source = 'bize' AND invoice_number IS NOT NULL`.
- `xero_invoice_line_items`
  - add `product_mapping_id uuid NULL` with composite FK `(org_id, product_mapping_id)` →
    `product_mappings(org_id, id)` ON DELETE RESTRICT (uses `uq_product_mappings_org_id`; a line
    can never point at another tenant's mapping).
  - Biz-E lines set `xero_line_item_id = 'bize:' || id` so FIFO line keys are stable under reorder.
- `sales_invoice_settings` (new, one row per org, unique `org_id`): `legal_name`, `trading_name`,
  `gst_registered bool`, `gst_number`, `address text`, `email`, `phone`, `payment_instructions text`,
  `footer_note text`, `number_prefix varchar(10) default 'BZ-'`, `next_number int default 1`,
  `default_due_days int null`, `logo bytea null`, `logo_mime varchar(20) null`, timestamps.
  (`product_images` already stores image bytes in Postgres the same way.)
- `xero_credit_notes` / `xero_credit_note_lines` (SALES-NX-CREDITS only): same pattern: `source`,
  nullable `xero_tenant_id` with CHECK, `'bize:' || id` key, pushed-id columns; lines gain
  `product_mapping_id`.
- `crm_sales_fifo_allocations`, `sales_returns`, `cca_departures`: **no change** (they key on the
  string sale key).
- destructive: no. All additive; a NOT NULL → NULL relax with a CHECK that existing rows satisfy.
  Downgrade: refuse (raise) if any `source='bize'` row exists, else drop the added columns/indexes
  and restore NOT NULL. Run via **migration-safety** on a private test DB
  (`PYTEST_XDIST_WORKER=…`); never on the shared one.

## Behaviour

### Product on a line
A Biz-E line picks a **sellable product**, which is a `ProductMapping` row (it already carries the
product name, its workflow output `biz_e_source_output_id`, and `units_per_line` for packs like
"Case of 6"). `SalesTraceabilityService._find_mapping` returns the line's `product_mapping_id`
mapping directly when set and active (one change; all 8 callers then agree). The picker lists the
org's active mappings, plus each final product (`/api/crm/final-products`) that has none yet;
choosing one of those creates an `exact` mapping with `xero_description_pattern` = the product name
and `units_per_line = 1`. Free-text lines (freight, samples fee) have no product and count in
revenue only, like an unmapped Xero line. Never show UUIDs; labels that collide are disambiguated.

### Lifecycle (`source='bize'`, `invoice_type='ACCREC'`)
- **DRAFT**: editable (contact, dates, reference, lines). No number, no stock, not in any report
  (reports already count only `AUTHORISED|PAID`).
- **Authorise** (DRAFT → AUTHORISED): in one transaction: lock the settings row (`SELECT … FOR
  UPDATE`), assign `prefix + zero-padded next_number`, increment; compute and freeze totals; set
  `authorised_at/by`; call `SalesTraceabilityService._reconcile_invoice(org_id, invoice)` (the same
  FIFO/manual/hybrid, go-live, presold and tasting logic Xero lines get); commit. Insufficient stock
  does not block authorising: the line lands in the matching queue exactly as a Xero line does.
- **Concurrency** (ASSUMPTION, spec-critic G1): authorise, void and reconcile of a Biz-E invoice run
  under the same per-org advisory lock the xero_sync runner holds (`xero_sync/services/runner.py`),
  taken as a transaction lock, plus `SELECT … FOR UPDATE` on the invoice row. If a sync holds it for
  more than 5 s the request returns 409 "A sync is running, try again in a moment" (rejected: no
  lock, because sync's `reconcile_org` and authorise could both see "no allocation" and consume twice).
- `reconcile_org` and `/api/crm/matching/run` include Biz-E rows on purpose (G8): a mapping edit or a
  stock correction re-runs matching for Biz-E lines exactly as for Xero lines.
- **Settings gate** (ASSUMPTION, G2): authorise returns 409 "Set up invoice details first" until
  `sales_invoice_settings` exists with `legal_name` and an explicit `gst_registered` (no default; the
  settings form makes the user choose), and `gst_number` when registered. Drafts don't need it.
- **Due date** (ASSUMPTION, G6): default from the customer's `payment_terms`, else
  `default_due_days`, else empty; required before authorise.
- **Authorised invoices are not editable.** Fix by void and re-issue (ASSUMPTION; F8).
- **Record payment**: amount + date; `amount_paid += amount`, `amount_due = total - amount_paid`;
  status PAID with `fully_paid_on_date` when `amount_due == 0`. Overpayment refused. Undo the last
  payment allowed while not pushed.
- **Void** (AUTHORISED with `amount_paid == 0` → VOIDED): reconcile then reverses its allocations
  (existing path, `sales_traceability_service.py:72`). A paid invoice can't be voided; issue a
  credit note.
- Idempotency: create/authorise/void/pay go through `idempotent_write` (`ApiIdempotencyKey`), so a
  double click never authorises twice or consumes stock twice.
- Every transition emits an `EntityEvent` (`crm_invoice.created|authorised|voided|payment_recorded`).

### Routes (all under the `crm` blueprint, `idempotent_write` on every POST)
| Route | Permission |
|---|---|
| `POST /api/crm/customers/<contact_id>/invoices` (Biz-E when the org issues in Biz-E, F5; Xero draft otherwise, unchanged) | sales.record |
| `PATCH /api/crm/invoices/<id>` (draft only, else 409) | sales.record |
| `DELETE /api/crm/invoices/<id>` (draft only; no number was used) | sales.record |
| `POST /api/crm/invoices/<id>/authorise`, `/void`, `/payments`, `DELETE /payments/last` | sales.record |
| `GET /api/crm/invoices/<id>` (existing serialiser + `source`, push fields) | sales.view |
| `GET /crm/invoices/<id>/print`, `GET /api/crm/invoices/<id>/pdf` | sales.view |
| `GET/PUT /api/crm/invoice-settings`, `PUT/DELETE /api/crm/invoice-settings/logo` | view / sales.manage |
| `POST /api/crm/invoices/<id>/xero-push/retry` | sales.manage |
| `POST /api/crm/invoices/<id>/credit-notes` (+ authorise/void as above) | sales.record |

Every route is added to the `access_policy.py` route table explicitly (not left to `crm.*`).

### Money and GST
- Amounts are entered and stored **GST exclusive** (`line_amount` ex GST, `tax_amount` per line,
  `sub_total`, `total_tax`, `total`). `sales_sources._tax_inclusive` then reads them as exclusive,
  so `_ex_gst`, `document_revenue`, margins and rankings work unchanged.
- Tax per line: `tax_type` one of `GST15` (15%), `ZERO` (zero-rated, e.g. export), `EXEMPT`/`NONE`;
  GST rounded per line to the cent, half-up, `total_tax = Σ line tax` (ASSUMPTION: matches Xero's
  default; F10). An org with `gst_registered = false` gets no GST lines at all.
- Currency: the org base currency only (`sales_sources.base_currency`); multi-currency is out of scope.

### Sales sources
`XeroSalesSource` filters `source = 'xero'`; add `BizeSalesSource` (`name='bize'`, label "Biz-E")
for `source = 'bize'`, sharing the line-building code. `connected()` for Biz-E = the org has any
authorised Biz-E invoice. (Without the split, Biz-E invoices would appear under the label "Xero" on
the excise page.)

### Xero sync guards (land in SALES-NX-INVOICES, before any push exists)
- `XeroInvoiceRepository.mark_missing_as_deleted` (`xero_invoice_repo.py:110`) adds
  `source = 'xero'`. Otherwise a full sync could mark a pushed Biz-E invoice DELETED and reconcile
  would put its stock back.
- `XeroSyncService._sync_invoices` (`xero_sync_service.py:454`): before `upsert_invoice`, look up
  `(org_id, pushed_xero_invoice_id = InvoiceID)`. When found, update **only** `status` (PAID/VOIDED),
  `amount_paid`, `amount_due`, `fully_paid_on_date`, `xero_updated_at`, and never the lines,
  contact, number or totals. Never insert a second row.
- Same two guards for credit notes when SALES-NX-CREDITS lands.

### Print and PDF (SALES-NX-PRINT)
- `GET /crm/invoices/<id>/print`: print-friendly HTML (browser print, A4). `GET
  /api/crm/invoices/<id>/pdf`: for `source='bize'` render locally with reportlab (already a
  dependency, used by `compliant/licensing_pack_pdf.py`); for `source='xero'` keep proxying Xero.
  Drafts print with a "DRAFT" mark and no number.
- Content: org logo, legal/trading name, address, GST number, document title (F1), number, date, due
  date, customer name and address (and the buyer identifier required by F1), reference, lines
  (description, qty, unit price ex GST, GST, amount), subtotal, GST, total, amount paid/due, payment
  instructions, footer.
- `view-url` for a Biz-E invoice returns the print URL.

### Xero push (SALES-NX-XERO-PUSH, opt-in, `sales.manage`)
- Org setting `push_invoices_to_xero` (default off). When on and Xero is connected with
  the invoice write scope today's draft-create flow already needs, each authorised Biz-E invoice is queued (the xero_sync
  worker, never a request handler) and sent with `create_invoices`:
  `Type=ACCREC`, `Status` per F4, `Contact` = the customer's Xero ContactID (push the Biz-E contact
  first through the existing contact push), `InvoiceNumber` = the Biz-E number, `Reference`,
  `Date`, `DueDate`, `LineAmountTypes=Exclusive`, `CurrencyCode`, lines: `Description`,
  `Quantity`, `UnitAmount`, `TaxType` (`GST15`→`OUTPUT2`, `ZERO`→`ZERORATEDOUTPUT`,
  `EXEMPT`/`NONE`→`NONE`; NZ codes confirmed against the tenant's tax rates at push time),
  `AccountCode` from a Sales setting (default revenue account), `ItemCode` only when the mapping
  pattern is a real Xero item code.
- Idempotency: Xero idempotency key = `bize-invoice-<invoice uuid>` (stable across retries and
  restarts, unlike today's per-call uuid4 in `xero_api_client.py:538`). Store
  `pushed_xero_invoice_id` from the response in the same transaction that marks `synced`. A
  failure sets `failed` + reason, shown on the invoice with "Try again".
- A push never touches stock (it was consumed at authorise). Pulled-back fields follow the sync
  guards above. Invoices authorised before the setting was switched on are not pushed unless the
  user picks "Send earlier invoices" (ASSUMPTION; F5).
- Xero rejecting a duplicate `InvoiceNumber` is shown as a push failure, never retried with a
  different number.

### Credit notes (SALES-NX-CREDITS)
Biz-E credit note against an authorised/paid Biz-E invoice: lines (product + qty, or amount-only
for a price adjustment), GST as for invoices, number from its own sequence (`CN-` prefix, F2).
Authorising it reduces revenue through the existing `RevenueTotal` / `LineRevenue` credit path and
lists each product line in `credit_note_returns.pending` so the user records the physical return
(stock back, damaged hold, destroyed) through the existing `sales_returns` path. It reduces
`amount_due` on the invoice it is allocated to. Credits against one invoice may not exceed its
total less earlier credits (400) (ASSUMPTION, G7).

## Acceptance criteria
- AC1: With `crm_enabled` on and no `xero_tenants` row, a `sales.record` user creates a draft
  invoice for a `source='bize'` customer (201), edits it, and authorises it; the invoice gets
  number `<prefix><n>`, status AUTHORISED, and `xero_invoice_id = 'bize:<id>'`. No Xero API client is
  built at any point (the test fake records zero calls).
- AC2: Authorising a Biz-E invoice with a line for a product mapped to a workflow output consumes
  stock from the oldest batch through `consume_final_product_fifo` and writes
  `crm_sales_fifo_allocations` rows keyed on `('bize:<id>', 'bize:<line id>')`; a second authorise
  request with the same idempotency key consumes nothing more.
- AC3: After AC2, `/api/crm/overview`, `/api/crm/analytics/rankings`,
  `/api/crm/analytics/monthly-sales`, `sales_sources.sale_lines()` (excise, margins, forecast) and
  the recall lookup for that batch each include the invoice, with revenue equal to its ex-GST
  sub-total; a DRAFT or VOIDED Biz-E invoice is in none of them.
- AC4: Voiding an unpaid authorised Biz-E invoice reverses its allocations and returns the stock to
  the same batches; voiding a paid one returns 409.
- AC5: Recording payments moves `amount_due` to 0 and status to PAID with `fully_paid_on_date`;
  overpayment returns 400.
- AC6: Two concurrent authorises in one org never get the same number; Biz-E numbers are unique per
  org (DB constraint), and a number is never reused after a void.
- AC7: GST: a line of qty 3 × 10.00 at GST15 stores `line_amount 30.00`, `tax_amount 4.50`; invoice
  `sub_total 30.00`, `total_tax 4.50`, `total 34.50`; an org with `gst_registered=false` produces
  `total_tax 0`.
- AC8: `GET /api/crm/invoices/<id>/pdf` for a Biz-E invoice returns a PDF generated in Biz-E,
  containing the org name, GST number, invoice number, customer, every line and the totals; for a
  Xero invoice it still proxies Xero. `/crm/invoices/<id>/print` renders the same content as HTML.
- AC9: Tenant isolation: a user of org B gets 404 for org A's Biz-E invoice on view, edit, authorise,
  void, pay, print and pdf, and cannot put org A's product mapping on an org B line (404/400, FK).
- AC10: Permissions: a `sales.view`-only user can view/print but gets 403 on create, authorise,
  void, pay; invoice settings and push opt-in need `sales.manage`.
- AC11: For an org with no Xero tenant, the customer page shows no Xero sync line, "New invoice"
  creates a Biz-E invoice, and none of the audit's Xero-only strings render on
  `/crm`, `/crm/customers/<id>`, `/crm/analytics`, `/crm/excise`; with a tenant, they still do.
- AC11a: Pages decide Xero copy server-side from a `xero_connected` template variable (G5), so
  `GET /crm/customers/<id>` HTML for a no-Xero org does not contain `_xero_sync.html`'s
  `data-xero-sync` element or the strings "synced from Xero" / "Sync Xero" / "Connect Xero and sync".
- AC15: Logo upload accepts PNG/JPEG ≤ 512 KB whose bytes sniff as that type; a renamed SVG/HTML file,
  a file over the limit, or a non-`sales.manage` user is refused (400/413/403) and nothing is stored.
- AC16: Authorise returns 409 while invoice settings are incomplete (G2) and 409 while another
  transaction holds the org's sync lock beyond the wait (G1); in both cases no number is consumed
  and no stock moves.
- AC12: Xero push: with push on, an authorised Biz-E invoice is sent once with `InvoiceNumber`,
  contact, lines, tax types and `LineAmountTypes=Exclusive` as mapped above; `pushed_xero_invoice_id`
  is stored; a retry after a timeout reuses the idempotency key; the following full and incremental
  sync update its paid status but create no second `xero_invoices` row, mark nothing DELETED, and
  leave its allocations unchanged.
- AC13: A Biz-E credit note against a Biz-E invoice reduces period revenue by its ex-GST amount and
  its product lines appear in pending returns; recording the return puts stock back through the
  existing returns path.
- AC14: Migration: upgrade on a DB with existing Xero invoices leaves every row `source='xero'` with
  unchanged keys; downgrade refuses while any Biz-E invoice exists.

## External surfaces
- Xero Accounting API `POST Invoices` (and later `CreditNotes`), only via the xero_sync worker,
  opt-in, existing OAuth tokens.
- File upload: org logo (PNG/JPEG only, ≤ 512 KB, content-sniffed, served with
  `Content-Type` from the stored mime and `X-Content-Type-Options: nosniff`).
- PDF generation from user-entered text (escape everything passed to reportlab `Paragraph`).
- No new webhooks, no email sending (emailing an invoice is out of scope).

## Out of scope
- Emailing invoices, online payment links, card/bank-feed payment matching, reminders/statements.
- Multi-currency Biz-E invoices; quotes, sales orders, recurring invoices.
- Pulling payments made in Xero into anything but the pushed invoice's status fields.
- Renaming the `xero_*` tables; MYOB/Hnry sources; `sales.revenue` permission split.
- The GL-UX-SALES redesign (the UI MR is clean and simple, not final).

## Founder questions (FOUNDER REVIEW REQUIRED; build uses the ASSUMPTION until answered)
- F1 NZ tax invoice content. My understanding (verify with IRD/accountant, not legal advice): since
  1 April 2023 a GST-registered supplier must give "taxable supply information" rather than a
  document titled "Tax invoice"; ≤ $200 incl GST needs none, $200–$1,000 needs supplier name and
  GST number, date, description, total incl GST (or GST stated); > $1,000 also needs the buyer's
  name and an identifier (address, phone, email, NZBN, etc.), quantity, and the GST amount.
  ASSUMPTION: always print everything in the > $1,000 set and title the document "Tax invoice"
  for GST-registered orgs, "Invoice" otherwise. Confirm wording and title.
- F2 Numbering. ASSUMPTION: per-org prefix `BZ-` (editable by `sales.manage`, only while no
  Biz-E invoice is authorised), 4-digit zero pad, assigned at authorise, gapless, voids keep their
  number; credit notes `CN-`. Is that what you want, and should a new org be able to start at a
  chosen number (to continue an old book)?
- F3 Non-GST-registered orgs: supported (no GST lines, "Invoice")? ASSUMPTION: yes.
- F4 Pushed invoice status in Xero. The 2026-12-08 rule is "Biz-E only creates Xero drafts". A
  Biz-E-authorised invoice has already taken stock and been numbered, so a Xero draft could be
  edited and drift. ASSUMPTION: push as AUTHORISED. Confirm, or push as DRAFT and accept drift.
- F5 Org with Xero connected: who issues invoices? ASSUMPTION: an org setting "Issue invoices in:
  Xero (default when connected) | Biz-E". With Xero, "New invoice" keeps today's Xero-draft flow;
  with Biz-E, invoices are native and optionally pushed. Earlier invoices are pushed only on request.
- F6 Payments after push. ASSUMPTION: once pushed, payments are recorded in Xero only (Biz-E's pay
  button is hidden; Xero's paid status comes back on sync). Partial payments are allowed in Biz-E.
- F7 Authorise permission: `sales.record` alone (ASSUMPTION) or also `inventory.adjust`?
- F8 Editing after authorise: void and re-issue only (ASSUMPTION), or allow edits that re-run
  matching?
- F9 Default revenue account code and tax-type mapping for the push (ASSUMPTION: a Sales setting,
  default `200` Sales, NZ `OUTPUT2`/`ZERORATEDOUTPUT`/`NONE`).
- F10 GST rounding per line (ASSUMPTION, matches Xero) vs on the invoice total.

## Build tasks (refined on wb)
1. SALES-NX-INVOICES (backend, M): migration (+ migration-safety), `source` model changes, numbering,
   lifecycle API, `_find_mapping` direct-mapping change, `BizeSalesSource`, sync guards, events,
   idempotency. AC1–AC7, AC9, AC10, AC14, AC16. Depends: this spec.
2. SALES-NX-INVOICE-UI (UI, S–M; absorbs SALES-NX-PAGES): native invoice form/list/actions, product
   picker, all audit copy fixes and the conditional sync line. AC11, AC11a. Depends: INVOICES.
3. SALES-NX-PRINT (S–M): `sales_invoice_settings` (+ logo upload), print view, local PDF. AC8, AC15.
   Depends: INVOICES.
4. SALES-NX-XERO-PUSH (M): AC12. Depends: INVOICES; F4–F6, F9 answered.
5. SALES-NX-CREDITS (S–M): AC13. Depends: INVOICES.
6. SALES-NX-E2E: Playwright journey over AC1–AC4, AC8, AC11, then AC12 with the Xero fake. Depends:
   INVOICE-UI, PRINT (push leg after XERO-PUSH).
