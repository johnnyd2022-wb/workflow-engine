# SPEC: sales_without_xero
status: approved. Founder decisions of 2026-12-16 and 2026-12-22 (below) settle roles, routing, credit notes and F1-F3, F10. Before go-live an accountant checks a sample tax invoice (F1)
name: Sales without Xero (native Biz-E invoices, invoice items, print; never pushed to Xero)
slug: sales_without_xero
blueprint: app/features/crm/ (extends the existing Sales blueprint; no new blueprint)
url_prefix: /crm, /api/crm (existing)

wb: SALES-NX-SPEC (this spec). Build tasks: SALES-NX-INVOICES, SALES-NX-INVOICE-UI, SALES-NX-PRINT,
SALES-NX-CREDITS, SALES-NX-ROUTING, SALES-NX-E2E (SALES-NX-XERO-PUSH dropped, decision 1). Founder ask 2026-12-16.

## Founder decisions (Johnny, 2026-12-16): these override everything below

Source: `wb doc SALES-NX-SPEC decisions`. The sections below are updated to match; where an older
line still disagrees, this list wins.

1. **No Xero push.** Biz-E invoices live only in Biz-E and are never sent to Xero. Reports aggregate
   Biz-E and Xero invoices. Every invoice (and credit note) row carries `source` = `'xero'` or
   `'bize'`; existing rows backfill to `'xero'`. The Xero sync only ever inserts, updates, deletes or
   re-matches `source='xero'` rows: never a Biz-E invoice, including `mark_missing_as_deleted` and the
   sync's own `reconcile_org`. Pinned by tests over full, incremental and webhook-triggered syncs and
   the missing-invoice cleanup that go red if the filter is removed. Xero sync is otherwise unchanged.
   F4, F6, F9 are moot; SALES-NX-XERO-PUSH is dropped. (F5, where an org issues its invoices, is not
   a push question: decision 9 answers it.)
2. **Invoice document**, close to a Xero invoice: the issuing business's logo at the top; its name and
   address top right; the customer's billing details top left. Lines: description, quantity, unit
   price, line amount. Each line has GST (adds 15%) or no GST. Subtotal, GST, Total (GST incl). Match
   the fields of a real Xero invoice from the Whistlebird org in the local test data (SALES-NX-PRINT).
3. **Editing**: an invoice can be edited until it is marked paid (not void-and-reissue; F8 answered).
   Edits to an approved invoice re-run stock matching.
4. **Paid** is marked by hand in the UI (no bank feeds; Biz-E is not accounting software), with a
   confirmation. After that the invoice is read-only. No partial payments.
5. **Invoice items** (Sales settings page): item code, description, unit price, GST yes/no, optional
   link to a Biz-E product (for stock and reports). New invoices pick lines from these items;
   free-text lines are allowed. (Own task; the invoice line keeps room for an optional item link.)
6. **New invoice**: a searchable customer picker over existing Biz-E customers, plus an inline
   "create new customer" (SALES-NX-INVOICE-UI).
7. **Approving** an invoice needs a NEW permission, `sales.invoice.approve`: Admin and Sales
   (2026-12-22), and custom roles that hold `sales.record` (migration). Not Staff, Production,
   Compliance or Auditor. Editing or voiding an approved invoice needs it too. (F7 answered.)
8. Accepted 2026-12-22: numbering `BZ-0001`, gapless, assigned at approve (F2); non-GST orgs
   supported (F3); GST rounded per line (F10).
9. **Where new invoices are issued** (F5 answered): an org with Xero connected has a setting in Sales
   settings, "Issue invoices in: Xero | Biz-E | ask each time" (`sales.manage`). Connecting Xero asks
   whether to make it the default (2026-12-22). Default Xero when connected (today's
   Xero-draft flow), Biz-E when not connected. Set to Biz-E, "New invoice" creates Biz-E invoices
   (items, print, numbering) even with Xero connected, and the Xero sync keeps importing Xero invoices
   alongside, never touching Biz-E ones. Switching only affects new invoices. See "Invoice routing".

## Details the founder accepted (Johnny, 2026-12-22)

Source: `wb doc SALES-NX-SPEC decisions-2026-12-22`.

**Who can approve** (!845, decision 7). `sales.invoice.approve` covers approving an invoice (it takes a
number and its stock) and, in !852, approving a credit note. Grants:

| Role | Approve? | How |
|---|---|---|
| Admin, Sales | yes | built-in role permissions |
| Existing custom role holding `sales.record`, not Auditor-based | yes | data migration `sales_nx_invoices_002` |
| Staff (member), Production, Compliance, Auditor | no | - |
| Custom role given `sales.record` later | no | an admin ticks it by hand |

After approval, editing the invoice (which can re-match stock) and voiding it also need
`sales.invoice.approve`; so does voiding an approved credit note. Marking paid needs only `sales.record`.

**Credit notes** (!852). Each is pinned by a test there.

- **C1 Money cap** (was G7): credit against one invoice can't exceed its GST-inclusive total less the
  credit notes already approved against it (400, saying how much is left). Drafts don't count until
  approved; approving checks again under the invoice row lock.
- **C2 Unit cap**: a product can't be credited for more units than the invoice sold of it, counting
  earlier approved credits (400). A credited product must be on the invoice. Lines with no product (a
  price adjustment) are limited by C1 only.
- **C3 Credited-invoice freeze** (narrows decision 3): while an approved credit note stands, the
  invoice's lines, customer and invoice date can't change, and the invoice can't be voided (409, "Void
  the credit note first"). Reference and due date still edit; sending the same lines back is allowed.
- **C4 Paid invoices** can be credited. The credit is a refund made outside Biz-E: `amount_due` stays 0.
  Credit notes against a paid invoice can't be voided (409), as that would reopen a settled invoice.
  Marking a credited invoice paid records `amount_paid` = total less approved credits.
- **C5 A fully credited invoice stays AUTHORISED** with `amount_due` 0 (Xero would show it as PAID).
  Nothing changes its status by itself; mark-paid still works.
- **C6 Numbering**: credit notes have their own gapless sequence, `CN-0001`, assigned at approve and
  separate from invoice numbers. Prefix and next number are editable only until the first credit note
  is approved.

- **C7 GST** (SALES-NX-CREDIT-GST, awaiting Johnny's approval on its MR): a credit note follows the GST
  registration its invoice was issued under, not the settings as they are now. Deregistering later still
  gives back the GST that was charged; registering later adds none to a credit of an invoice that had none.

**Invoice routing** (!848): details of decision 9.

- **R1** An org with no Xero connection may choose Biz-E in advance, so connecting Xero later doesn't
  move its invoicing. Choosing Xero without a live connection is refused (409 `xero_not_connected`).
- **R2** A chosen Xero is kept through a deliberate disconnect: the org issues in Biz-E while
  disconnected, and in Xero again once reconnected.
- **R3** Expired credentials or a Xero outage never move invoices to Biz-E; the create fails (401
  `reconnect_required`, or 502). Only a deliberate disconnect changes the destination.
- **R5** "Ask each time": each create must say `destination`; one that doesn't is refused (400
  `invoice_destination_required`), never guessed. Without a connection there is nothing to ask: Biz-E.
- **R6** Connecting Xero prompts once per Xero organisation, for people with `sales.manage`, unless Xero
  is already the choice. Any saved choice answers it. Until then the default (Xero) or an earlier Biz-E
  choice applies.
- **R4** While invoices go to Xero, a customer that exists only in Biz-E can't be invoiced (409
  `customer_link_required`). There is no per-invoice override; the choice is org-wide.

**Product mappings when Xero is added** (SALES-NX-MAPPING, `mapping_rules.py`):

- **M1** Invoice items and their products stay as they are. A Xero code equal to an item's code is
  suggested under Sales settings with the item's product and pack size. It applies only once accepted.
- **M2** Two rules matching one Xero line for the same product and pack size agree (the older is used).
  Rules for different products or pack sizes clash: the line waits and batch matching names them.
  Saving a rule that would clash exactly with an active one is refused (409 `mapping_conflict`).
- **M3** Adding, replacing or turning off a rule leaves a past sale as sold: its batches, and the pack
  size it was sold at. Editing a rule's pack size, or replacing it with one at another size, only
  changes sales not matched yet and lines whose quantity changes in Xero. Pointing a rule at another product still re-matches its Xero sales.
- **M4** A mapping on a Biz-E invoice or invoice item can be turned off, not deleted.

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
- What is genuinely missing: (1) creating/approving/voiding/marking paid an invoice without Xero
  (today `POST /api/crm/customers/<id>/invoices` returns **400 "Customer is missing Xero contact
  id"** for a Biz-E customer, `crm_service.py:470`, and only ever creates a Xero draft);
  (2) a Biz-E invoice document (PDF/print is proxied from Xero, `crm_service.py:563`); (3) org
  invoice identity (no GST number, address, logo or bank details anywhere in the schema);
  (4) Xero-only copy and a dead sync line on several pages; (5) keeping the Xero sync off Biz-E
  rows when an org has both (decision 1); (6) a money credit note without Xero (the *stock* side of returns
  already works without one).

Estimate: one backend MR (M), one routing MR (S, decision 9), one UI MR (S–M), one print MR (S–M), invoice items (S), credits (S–M). No push (decision 1).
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

An org that does not use Xero can run Sales fully in Biz-E: add customers, create, approve, edit,
void and mark paid its own invoices, print them as a Biz-E-branded document, and have every Sales
report (overview, rankings, analytics, excise, FIFO/batch matching, recall, margins, returns,
forecast, home figures) count them exactly as they count Xero invoices. All data stays in Biz-E.
Biz-E invoices are never sent to Xero (decision 1). An org that also has Xero chooses where its new
invoices are issued (decision 9) and sees both kinds in its reports; the Xero sync never touches a
Biz-E invoice.

## Users & permissions
- `sales.view`: see invoices, print/download. `sales.record`: create and edit draft invoices,
  mark paid, and draft, edit and delete draft credit notes.
  `sales.invoice.approve` (new, decision 7): approve a draft invoice, which numbers it and takes its
  stock (GL-S01), or a draft credit note; edit an approved invoice until paid, and void one or an
  approved credit note. `sales.manage`: invoice settings (identity, numbering,
  branding), invoice items, and where new invoices are issued (decision 9).
- `sales.invoice.approve` grants: see "Details the founder accepted".
- tenant_scoped: yes. Every new row carries `org_id` (TenantScoped); every lookup filters by
  `g.org_id`; another org's invoice id returns 404 (logged as `access_denied`).

## Data model

**Recommendation: generalise `xero_invoices` / `xero_invoice_line_items` with a `source` column,
exactly as `xero_contacts` did** (rejected: a new `sales_invoices` table, because ~12 readers and
5 foreign tables join on `xero_invoices.xero_invoice_id`, and each would need a union or a second
code path, the bug surface this feature should avoid). Table names stay (a rename is out of scope).

- `xero_invoices`
  - add `source varchar(10) NOT NULL DEFAULT 'xero'` (`'xero' | 'bize'`); existing rows backfill to
    `'xero'` by the server default.
  - `xero_invoice_id` stays NOT NULL and remains **the internal sale key**. A Biz-E invoice gets
    `'bize:' || id` at creation and it **never changes**, including after edits. All allocations,
    returns, CCA departures, tastings links and sourcemap links key on it.
  - `xero_tenant_id` becomes nullable; CHECK `ck_xero_invoices_tenant_unless_bize`:
    `source = 'bize' OR xero_tenant_id IS NOT NULL`. CHECK `source IN ('xero','bize')`.
  - No push columns (decision 1).
  - add `authorised_at timestamptz NULL`, `authorised_by uuid NULL FK users SET NULL` (approval),
    `voided_at timestamptz NULL`, `paid_marked_at timestamptz NULL`, `paid_marked_by uuid NULL FK
    users SET NULL` (decision 4).
  - Partial unique index `(org_id, invoice_number) WHERE source = 'bize' AND invoice_number IS NOT NULL`.
- `xero_invoice_line_items`
  - add `product_mapping_id uuid NULL` with composite FK `(org_id, product_mapping_id)` →
    `product_mappings(org_id, id)`, ON DELETE NO ACTION (checked at statement end; uses
    `uq_product_mappings_org_id`; a line can never point at another tenant's mapping). A mapping on a
    line still can't be deleted (the API answers 409 "turn it off instead"), and deleting a whole org
    cascades to both tables without tripping over the order, which RESTRICT would.
  - Biz-E lines set `xero_line_item_id = 'bize:' || id` so FIFO line keys are stable under reorder
    and edits (an edited line keeps its id).
  - Room for an optional `invoice_item_id` (decision 5), added with the invoice-items task.
- `sales_invoice_settings` (new, one row per org, unique `org_id`): `legal_name`, `trading_name`,
  `gst_registered bool`, `gst_number`, `address text`, `email`, `phone`, `payment_instructions text`,
  `footer_note text`, `number_prefix varchar(10) default 'BZ-'`, `next_number int default 1`,
  `default_due_days int null`, `logo bytea null`, `logo_mime varchar(20) null`, timestamps.
  (`product_images` already stores image bytes in Postgres the same way.)
- `sales_invoice_routing` (new, SALES-NX-ROUTING; one row per org, unique `org_id`):
  `issue_invoices_in` (`'xero' | 'bize'`, NULL = the default), `updated_by`, timestamps. Its own table,
  so making a choice doesn't make the invoice identity look set up. The migration writes no rows;
  its downgrade refuses while any org has made a choice.
- `xero_credit_notes` / `xero_credit_note_lines` (SALES-NX-CREDITS only): same pattern: `source`,
  nullable `xero_tenant_id` with CHECK, `'bize:' || id` key, `contact_id`, `invoice_id` (the credited
  invoice); lines gain `product_mapping_id`. `sales_invoice_settings` gains `credit_note_prefix` (`CN-`)
  and `next_credit_note_number`. No push.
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
revenue only, like an unmapped Xero line, but are **never matched by their text**: a Biz-E line
(its key starts `bize:`, or a report row's `source` is `bize`) with no `product_mapping_id` is
unmapped in stock matching, manual assignment and every report, whatever its description says. Never show UUIDs; labels that collide are disambiguated.

### Invoice routing (decision 9; SALES-NX-ROUTING, as built in !848)
| Org's choice | Xero connected | New invoice goes to |
|---|---|---|
| none (default) | yes | Xero draft (today's flow, unchanged) |
| none (default) | no | Biz-E |
| Xero | yes | Xero draft |
| Xero | no (disconnected) | Biz-E; the choice is kept (R2) |
| Biz-E | yes or no | Biz-E |
| Ask each time | yes | the one the create names; refused if it names none (R5) |
| Ask each time | no | Biz-E; the choice is kept |

- "Connected" is a live `xero_tenants.is_connected`. Expired credentials still count as connected (R3).
- **A switch changes no existing invoice.** Biz-E drafts stay editable and approvable in Biz-E, Xero
  drafts stay in Xero, and Xero invoices keep importing alongside Biz-E ones.
- `GET /api/crm/invoice-destination[?customer_id=]` (`sales.view`) returns the destination
  (`issue_invoices_in`), the stored `preference`, `default`, `reason`, `xero_connected`, `choices`,
  `can_change`, `connect_prompt` (R6), `xero_reconnect_required` and `open_bize_drafts`; with `customer_id`, also whether that
  customer must be linked to a Xero contact first.
- `PUT /api/crm/invoice-destination` (`sales.manage`) takes `{"issue_invoices_in": "xero" | "bize" |
  "ask" | null}` (null = the default) and records `crm_invoice_destination.changed`.
- **Create** takes an optional `destination`, the one the page showed. If it has changed since, the
  create is refused (409 `invoice_destination_changed`) and nothing is written.
- **`Idempotency-Key` is required on create**, whichever destination applies: without it, 400
  `idempotency_key_required` before any routing or write. Send one key per invoice and reuse it on every
  retry. Reason: a keyless retry after a lost Xero reply, sent after a switch to Biz-E, made a second
  invoice. This is a breaking change for external API clients.
- A replay returns the first answer even after a switch. If a Xero create's outcome is unknown (5xx,
  timeout, lost reply), its key stays bound to Xero: the retry goes to Xero with the same Xero
  idempotency key, never to Biz-E. If Xero has been disconnected since, it is 409 `xero_outcome_unknown`.

### Lifecycle (`source='bize'`, `invoice_type='ACCREC'`)
- **DRAFT**: editable (contact, dates, reference, lines). No number, no stock, not in any report
  (reports already count only `AUTHORISED|PAID`).
- **Approve** (DRAFT -> stored status AUTHORISED; `sales.invoice.approve`): in one transaction: lock
  the settings row (`SELECT ... FOR UPDATE`), assign `prefix + zero-padded next_number`, increment;
  compute totals; set `authorised_at/by`; call `SalesTraceabilityService._reconcile_invoice(org_id,
  invoice)` (the same FIFO/manual/hybrid, go-live, presold and tasting logic Xero lines get); commit.
  Insufficient stock does not block approving: the line lands in the matching queue as a Xero line does.
- **Edit after approve** (decision 3): allowed until paid, same fields as a draft. Lines are sent with
  their `id` to keep them; a line whose product or quantity changed, or that was removed, gives its
  stock back and is matched again; a price-only change leaves its match alone. Totals and
  `amount_due` are recomputed. The number never changes.
- **Concurrency** (spec-critic G1): approve, edit-after-approve and void of a Biz-E invoice run under
  the per-org advisory lock the xero_sync runner holds, taken as a transaction lock, plus `SELECT ...
  FOR UPDATE` on the invoice row. If a sync holds it for more than 5 s the request returns 409 "A sync
  is running, try again in a moment".
- A user's "re-run matching" (`/api/crm/matching/run`) includes Biz-E rows (G8) and takes the same
  lock. The Xero sync's own reconcile does not (decision 1).
- Manual batch assignment (`/api/crm/matching/assign`) takes the same lock and only matches an
  active sale (AUTHORISED or PAID): never a draft (whose delete would leave the stock taken) or a
  void (cross-review !845).
- **Customer returns** (cross-review !845): a return recorded against a sale line already put its
  units back. So void refuses (409) an invoice with any return recorded against its lines, and an
  edit refuses (409) to change the product or quantity of, or remove, a line with a return, or to
  change the date of an invoice with one. Other lines still edit and re-match.
- **Credited invoices**: an approved credit note also limits edit and void (C3) and changes what
  mark-paid records (C4). Accepted 2026-12-22.
- **R4a** Linking (`app/features/crm/services/customer_identity.py`). Someone confirms that a synced Xero
  contact is a Biz-E customer; nothing is joined automatically, and a name alone is only a "possible" match.
  The Biz-E customer keeps its id, and everything naming the synced copy moves to it (`REFERENCES` lists the
  columns; a test fails when a new foreign key to `xero_contacts` is missing). Xero's details win, but a blank
  in Xero never erases a Biz-E detail. One contact per Xero organisation per customer; a contact in an earlier
  Xero organisation stays recorded in `crm_customer_links`. Linking needs `sales.record`, undoing
  `sales.manage`. Both take the org's Xero sync lock, so they never run beside a sync (409 `sync_running`).
  An edit to a linked customer that isn't sent to Xero is kept: the pull skips the details named in
  `xero_contacts.xero_kept_fields` until they are sent. A contact billed for a Biz-E plan takes its billing
  with it (`app/features/billing/contacts.py`); two billed contacts are never joined (409 `billing_conflict`).
- **R4b** The same sale in Xero and Biz-E counts once (`app/features/crm/services/sale_overlaps.py`). The Biz-E
  invoice counts; the Xero one is kept and *held* (`xero_invoices.overlap`): out of revenue, balances and stock.
  - Suspected when Xero names the Biz-E invoice number and the customer or total matches (or, within 3 days, the quantities match and the totals are
    at most 5 cents apart), or when customer, total and currency match within 3 days and
    the date or the quantities match too, or with the same reference within 31 days. A name or an amount alone never is.
  - A suspected sale is held until someone with `sales.invoice.approve` says one sale or two. Pages with a sales total
    show the count and amount held, with a link to `/crm/same-sales`. Decisions survive syncs and can be undone.
  - "One sale" holds for the totals it was said of. If either total changes, the pair goes back to being decided, and
    the Biz-E invoice alone counts meanwhile. If the Xero invoice is voided, the pair closes, so a re-issued one is matched.
  - "Two sales" makes their credits two as well, even if someone had said the credits were one.
  - A Xero sale with a customer return, or sold at an outing, is suspected but not held, because its stock can't go
    back whole. The notice says it may be counted twice.
  - Every query that adds up sales must filter on `overlap IS NULL`.
- **Retries**: the key is required on create (see "Invoice routing"). An `Idempotency-Key` replays only for the same route target (invoice or customer id)
  and body; the same key sent for another invoice is 409, never the first invoice's answer.
- **Sizes**: a line over 10^12 (with GST) or an invoice over 10^13 is a 400 naming the line or the
  total, before anything is written (money columns are `Numeric(18,4)`).
- **Settings gate** (G2): approve returns 409 "Set up invoice details first" until
  `sales_invoice_settings` exists with `legal_name` and an explicit `gst_registered`, and
  `gst_number` when registered. Drafts don't need it.
- **Due date** (G6): default from the customer's `payment_terms`, else `default_due_days`, else
  empty; required before approve.
- **Mark paid** (decision 4): AUTHORISED -> PAID, with `"confirm": true` in the request (the UI asks
  first). Sets `amount_paid = total` (less approved credits, C4), `amount_due = 0`, `fully_paid_on_date`, `paid_marked_at/by`.
  A paid invoice is read-only: no edit, void, delete, or second mark-paid (409).
- **Void** (AUTHORISED, unpaid -> VOIDED): reconcile reverses its allocations. A paid invoice can't be
  voided; issue a credit note.
- **Delete**: drafts only (no number was used).
- Idempotency: create/edit/approve/void/mark-paid go through `idempotent_write` (`ApiIdempotencyKey`).
- Every transition emits an `EntityEvent` (`crm_invoice.created|updated|approved|voided|marked_paid|deleted`).
- **R7** Connecting (`app/features/crm/services/xero_switch.py`). The same Xero organisation again just carries
  on, after a disconnect or an expiry. A different one, when an earlier one left records, waits for a review;
  `XeroOAuthService.store_tokens` refuses it otherwise. The earlier organisation's records stay as they are and
  still count, are never linked to the new one's, and are never looked up in it. The new one's sales count from
  a date (`xero_tenants.counts_from`), by default the day after the earlier one's last sale. Sales and credit
  notes dated before it are held (`overlap = 'earlier'`), and the pages with a total say so. Purchases for
  costing start from the same date. Going back to an organisation keeps the date it had, or none. A first
  connection never has a date, so every sale counts, as before. An outage isn't a disconnection (R3).
- **R8** After connecting (`app/features/crm/services/xero_setup.py`, page `/crm/xero/setup`). A new Xero
  organisation opens the setup page: how the import is going, which customers may be in both, how many sales are
  held, which sales match no product, and where new invoices go. Every step is read from the records it is about,
  so the page can be left and somebody else can carry on. Finishing needs the import to have worked once and the
  destination to have been answered; nothing else. What is left stays held, so it can't count twice, and stays
  under Sales. `xero_tenants.setup_finished_at` says it is done, per Xero organisation: reconnecting a finished
  one goes straight back to Sales, moving to another opens setup again, and connections from before this count as
  finished. Until then Sales and Integrations link back to it.

### Routes (all under the `crm` blueprint, `idempotent_write` on every POST/PATCH)
| Route | Permission |
|---|---|
| `POST /api/crm/customers/<contact_id>/invoices` (Biz-E or Xero draft, by the org's setting: see "Invoice routing"; `Idempotency-Key` required) | sales.record |
| `GET /api/crm/invoice-destination` | sales.view |
| `PUT /api/crm/invoice-destination` | sales.manage |
| `PATCH /api/crm/invoices/<id>` (draft or approved; paid/void 409) | sales.record |
| `DELETE /api/crm/invoices/<id>` (draft only) | sales.record |
| `POST /api/crm/invoices/<id>/approve` | sales.invoice.approve |
| `POST /api/crm/invoices/<id>/void`, `/mark-paid` | sales.record |
| `GET /api/crm/invoices/<id>` (existing serialiser + `source`, lifecycle fields) | sales.view |
| `GET /crm/invoices/<id>/print`, `GET /api/crm/invoices/<id>/pdf` | sales.view |
| `GET/PUT /api/crm/invoice-settings`, `PUT/DELETE /api/crm/invoice-settings/logo` | view / sales.manage |
| invoice items CRUD (decision 5) | view / sales.manage |
| `GET /api/crm/invoices/<id>/credit-notes`, `GET /api/crm/credit-notes/<id>` | sales.view |
| `POST /api/crm/invoices/<id>/credit-notes` (draft) | sales.record |
| `PATCH` / `DELETE /api/crm/credit-notes/<id>` (draft only) | sales.record |
| `POST /api/crm/credit-notes/<id>/approve` | sales.invoice.approve |
| `POST /api/crm/credit-notes/<id>/void` | sales.record |

Every route is added to the `access_policy.py` route table explicitly (not left to `crm.*`).

### Money and GST
- Amounts are entered and stored **GST exclusive** (`line_amount` and `sub_total` ex GST,
  `tax_amount` per line, `total_tax`); `total` is **GST inclusive** (`sub_total + total_tax`), as
  Xero's is. `sales_sources._tax_inclusive` then reads them as exclusive,
  so `_ex_gst`, `document_revenue`, margins and rankings work unchanged.
- Each line has GST or not (decision 2): `gst: true` stores `tax_type GST15` (15%), `false` stores
  `NONE`. GST rounded per line to the cent, half-up, `total_tax = sum of line tax` (F10). An org with
  `gst_registered = false` gets no GST on any line (F3).
- Currency: the org base currency only (`sales_sources.base_currency`); multi-currency is out of scope.

### Sales sources
`XeroSalesSource` filters `source = 'xero'`; add `BizeSalesSource` (`name='bize'`, label "Biz-E")
for `source = 'bize'`, sharing the line-building code. `connected()` for Biz-E = the org has any
authorised Biz-E invoice. (Without the split, Biz-E invoices would appear under the label "Xero" on
the excise page.)

### Xero sync guards (decision 1; land in SALES-NX-INVOICES)
- `XeroInvoiceRepository.upsert_invoice` finds only `source='xero'` rows, so a sync never reads or
  overwrites a Biz-E invoice.
- `XeroInvoiceRepository.mark_missing_as_deleted` adds `source = 'xero'`.
- The sync's `reconcile_org` runs with `source='xero'` (its due-review auto-confirm too), so a sync
  never moves stock for a Biz-E invoice.
- The webhook only queues a sync; the worker runs the same guarded paths.
- Same guards for credit notes when SALES-NX-CREDITS lands.

### Print and PDF (SALES-NX-PRINT)
- `GET /crm/invoices/<id>/print`: print-friendly HTML (browser print, A4). `GET
  /api/crm/invoices/<id>/pdf`: for `source='bize'` render locally with reportlab (already a
  dependency, used by `compliant/licensing_pack_pdf.py`); for `source='xero'` keep proxying Xero.
  Drafts print with a "DRAFT" mark and no number.
- Layout (decision 2), close to a Xero invoice: logo at the top; the business's name and address top
  right; the customer's billing details top left; lines with description, quantity, unit price, line
  amount; Subtotal, GST, Total (GST incl). Match the field set of a real Xero invoice from the
  Whistlebird org in the local test data (`whistlebird_test`). Also: GST number and document title
  (F1), number, date, due date, reference, payment instructions, footer.
- `view-url` for a Biz-E invoice returns the print URL.

### Xero push: dropped (decision 1)
Biz-E invoices are never sent to Xero. SALES-NX-XERO-PUSH is dropped; F4, F6 and F9 are moot. The
routing setting (decision 9) only picks where a **new** invoice is made; it never copies one across.

### Credit notes (SALES-NX-CREDITS)
Biz-E credit note against an authorised/paid Biz-E invoice: lines (product + qty, or amount-only
for a price adjustment), GST as for invoices, number from its own sequence (C6). Lifecycle: DRAFT
(editable, deletable) -> approve (`sales.invoice.approve`) -> AUTHORISED -> void (`sales.record`).
Approving moves no stock. It reduces revenue through the existing `RevenueTotal` / `LineRevenue` credit path and
lists each product line in `credit_note_returns.pending` so the user records the physical return
(stock back, damaged hold, destroyed) through the existing `sales_returns` path. It reduces
`amount_due` on the unpaid invoice it credits. A credit note with a return recorded against it can't be
voided (409). Limits, the freeze on a credited invoice, and paid and fully credited invoices: C1-C5.

## Acceptance criteria
- AC1: With `crm_enabled` on and no `xero_tenants` row, a user creates a draft
  invoice for a `source='bize'` customer (201), edits it, and approves it; the invoice gets
  number `<prefix><n>`, status AUTHORISED, and `xero_invoice_id = 'bize:<id>'`. No Xero API client is
  built at any point (the test fake records zero calls).
- AC2: Approving a Biz-E invoice with a line for a product mapped to a workflow output consumes
  stock from the oldest batch through `consume_final_product_fifo` and writes
  `crm_sales_fifo_allocations` rows keyed on `('bize:<id>', 'bize:<line id>')`; a second approve
  request with the same idempotency key consumes nothing more.
- AC3: After AC2, `/api/crm/overview`, `/api/crm/analytics/rankings`,
  `/api/crm/analytics/monthly-sales`, `sales_sources.sale_lines()` (excise, margins, forecast) and
  the recall lookup for that batch each include the invoice, with revenue equal to its ex-GST
  sub-total; a DRAFT or VOIDED Biz-E invoice is in none of them.
- AC4: Voiding an unpaid approved Biz-E invoice reverses its allocations and returns the stock to
  the same batches; voiding a paid one returns 409.
- AC5: Mark paid without `confirm: true` is 400; with it, status PAID, `amount_due` 0,
  `fully_paid_on_date` set; afterwards edit, void, delete and a second mark-paid are 409 and no stock
  moves (decision 4).
- AC5a: Editing an approved invoice (decision 3): a price-only change keeps its allocations; more
  quantity on a line gives its stock back and takes the new amount oldest-first under the same line
  key; removing a line returns its stock.
- AC6: Two concurrent approvals in one org never get the same number; Biz-E numbers are unique per
  org (DB constraint), and a number is never reused after a void.
- AC7: GST: a line of qty 3 × 10.00 with GST stores `line_amount 30.00`, `tax_amount 4.50`; invoice
  `sub_total 30.00`, `total_tax 4.50`, `total 34.50`; a line with `gst: false` adds no GST; an org
  with `gst_registered=false` produces `total_tax 0`.
- AC8: `GET /api/crm/invoices/<id>/pdf` for a Biz-E invoice returns a PDF generated in Biz-E,
  containing the org name, GST number, invoice number, customer, every line and the totals; for a
  Xero invoice it still proxies Xero. `/crm/invoices/<id>/print` renders the same content as HTML.
- AC9: Tenant isolation: a user of org B gets 404 for org A's Biz-E invoice on view, edit, approve,
  void, mark paid, print and pdf, and cannot put org A's product mapping on an org B line (404/400, FK).
- AC10: Permissions: a `sales.view`-only user can view/print but gets 403 on create, edit, approve,
  void, mark paid; Staff and a `sales.record`-only role can edit a draft and mark paid but get 403 on
  approve, void, and editing an approved invoice; Admin and Sales can do all of them; invoice settings need `sales.manage`.
- AC11: For an org with no Xero tenant, the customer page shows no Xero sync line, "New invoice"
  creates a Biz-E invoice, and none of the audit's Xero-only strings render on
  `/crm`, `/crm/customers/<id>`, `/crm/analytics`, `/crm/excise`; with a tenant, they still do.
- AC11a: Pages decide Xero copy server-side from a `xero_connected` template variable (G5), so
  `GET /crm/customers/<id>` HTML for a no-Xero org does not contain `_xero_sync.html`'s
  `data-xero-sync` element or the strings "synced from Xero" / "Sync Xero" / "Connect Xero and sync".
- AC15: Logo upload accepts PNG/JPEG ≤ 512 KB whose bytes sniff as that type; a renamed SVG/HTML file,
  a file over the limit, or a non-`sales.manage` user is refused (400/413/403) and nothing is stored.
- AC16: Approve returns 409 while invoice settings are incomplete (G2) and 409 while another
  transaction holds the org's sync lock beyond the wait (G1); in both cases no number is consumed
  and no stock moves.
- AC12: Sync guards (decision 1): with a Biz-E invoice approved, a full sync, an incremental sync and
  a webhook-triggered worker sync leave it, its lines, its allocations and its stock unchanged, add no
  row, and the missing-invoice cleanup never marks it DELETED; each test goes red when its
  `source='xero'` filter is removed.
- AC13: A Biz-E credit note against a Biz-E invoice reduces period revenue by its ex-GST amount and
  its product lines appear in pending returns; recording the return puts stock back through the
  existing returns path.
- AC13a (C1-C5): a credit over the money left or the units sold is 400, also
  when two drafts each fit and the second is approved; with an approved credit, changing the invoice's
  lines, customer or date, or voiding it, is 409 while reference and due date still edit; a paid
  invoice can be credited with `amount_due` staying 0, and that credit can't be voided; a fully
  credited invoice stays AUTHORISED with `amount_due` 0. A `sales.record`-only role gets 403 on
  approving a credit note.
- AC14: Migration: upgrade on a DB with existing Xero invoices leaves every row `source='xero'` with
  unchanged keys; downgrade refuses while any Biz-E invoice exists.
- AC17: Routing (decision 9): with Xero connected and no choice made, create makes a Xero draft; after a
  `sales.manage` user sets "Biz-E", the next create makes a Biz-E draft with zero Xero calls, existing
  invoices are unchanged, and a sync still imports Xero invoices and leaves the Biz-E one alone. With
  no connection the default is Biz-E. A user without `sales.manage` gets 403 on the PUT.
- AC18: Create without an `Idempotency-Key` is 400 `idempotency_key_required` for either destination,
  and writes nothing. Create with a `destination` that has changed is 409 `invoice_destination_changed`
  and writes nothing. A keyed retry after a switch returns the first answer, with no second invoice.

- AC18a: Ask each time (R5): a create without `destination` is 400 and writes nothing; with `xero` or
  `bize` it goes there. Connecting Xero sets `connect_prompt` until a choice is saved; signing in to the
  same Xero organisation again doesn't set it, a different one does (R6).
- AC19: **Connect Xero later** (`wb doc SALES-NX-SPEC transition`). Sell 3 of 25 to Corner Store for $34.50
  in Biz-E, connect Xero, and import the same sale under a new Xero ID.
  - Before anyone links them, the overlap is staged: totals and stock count the sale once ($34.50, 22 units).
  - After a confirmed link: one customer history, one $34.50 sale, 22 units, both source documents
    traceable, and the next invoice for the original customer works.
  - A different sale with the same name and amount still counts. Equal names or amounts alone never merge.
  - The result is the same through incremental, full, webhook, retry and reconnect syncs, run twice.
  - Nothing links across organisations or across Xero organisations.

## External surfaces
- None to Xero: a Biz-E invoice or credit note is never sent to Xero (decision 1), so this adds no
  Xero API call. The existing Xero sync (read-only toward Biz-E rows) is unchanged.
- File upload: org logo (PNG/JPEG only, ≤ 512 KB, content-sniffed, served with
  `Content-Type` from the stored mime and `X-Content-Type-Options: nosniff`).
- PDF generation from user-entered text (escape everything passed to reportlab `Paragraph`).
- No new webhooks, no email sending (emailing an invoice is out of scope).

## Out of scope
- Emailing invoices, online payment links, card/bank-feed payment matching, reminders/statements.
- Multi-currency Biz-E invoices; quotes, sales orders, recurring invoices.
- Sending Biz-E invoices to Xero in any form (decision 1); partial payments (decision 4).
- Renaming the `xero_*` tables; MYOB/Hnry sources; `sales.revenue` permission split.
- The GL-UX-SALES redesign (the UI MR is clean and simple, not final).

## Founder questions
Answered 2026-12-16 (see Founder decisions): F4, F6, F9 moot (no push); F5 (per-org "Issue invoices
in" setting, decision 9); F7 (new `sales.invoice.approve` permission); F8 (edit until paid). Accepted
2026-12-22 as assumed:
- F1 NZ tax invoice content. My understanding (verify with IRD/accountant, not legal advice): since
  1 April 2023 a GST-registered supplier must give "taxable supply information"; > $1,000 also needs
  the buyer's name and an identifier, quantity, and the GST amount. ASSUMPTION: always print the
  > $1,000 set, title "Tax invoice" for GST-registered orgs, "Invoice" otherwise.
- F2 Numbering. ASSUMPTION: per-org prefix `BZ-` (editable by `sales.manage` only while no Biz-E
  invoice is approved), 4-digit zero pad, assigned at approve, gapless, voids keep their number;
  credit notes `CN-`, their own sequence (C6). A new org may set its starting number.
- F3 Non-GST-registered orgs supported (no GST lines, "Invoice"). ASSUMPTION: yes.
- F10 GST rounded per line (ASSUMPTION, matches Xero).

## Build tasks (refined on wb)
1. SALES-NX-INVOICES (backend, M): migration (+ migration-safety), `source` model changes, numbering,
   lifecycle API (approve, edit-until-paid, mark paid, void), `sales.invoice.approve`,
   `_find_mapping` direct-mapping change, `BizeSalesSource`, sync guards, events, idempotency.
   AC1–AC7, AC5a, AC9, AC10, AC12, AC14, AC16. Depends: this spec.
2. SALES-NX-INVOICE-UI (UI, S–M; absorbs SALES-NX-PAGES): native invoice form/list/actions,
   customer picker with inline "new customer" (decision 6), line picker from invoice items, mark-paid
   confirmation, the "Issue invoices in" setting in Sales settings, the question on each invoice (R5) and
   the prompt on connecting Xero (R6), all audit copy fixes and
   the conditional sync line. The form sends `destination` and one `Idempotency-Key` per opened form.
   AC11, AC11a. Depends: INVOICES, ROUTING.
3. Invoice items (S): Sales settings page and API for items (code, description, unit price, GST
   yes/no, optional Biz-E product), line link `invoice_item_id` (decision 5). Depends: INVOICES.
4. SALES-NX-PRINT (S–M): `sales_invoice_settings` logo upload, print view, local PDF, layout per
   decision 2. AC8, AC15. Depends: INVOICES.
5. SALES-NX-CREDITS (S–M): AC13, AC13a. Depends: INVOICES.
6. SALES-NX-ROUTING (backend, S; decision 9, !848): `sales_invoice_routing`, the invoice-destination
   routes, routing and the required key on create. AC17, AC18, AC18a. Depends: INVOICES.
7. SALES-NX-IDENTITY: link a Biz-E customer to its Xero contact after confirmation. AC19 (one customer,
   next invoice works). Depends: INVOICES, ROUTING.
8. SALES-NX-OVERLAP: stage suspected duplicate sales before they reach totals or stock, then link or
   keep apart. The readers that "see Biz-E invoices with no change" must leave out a staged document, so
   that assumption does not hold for imported overlaps. AC19. Depends: IDENTITY.
9. SALES-NX-E2E: Playwright journey over AC1–AC5, AC8, AC11, AC17, AC18a, AC19. Depends: INVOICE-UI,
   PRINT, ROUTING, OVERLAP.
(SALES-NX-XERO-PUSH: dropped, decision 1.)

