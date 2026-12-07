# Audit: names used as identifiers, and UUIDs shown to people (AUDIT-NAME-AS-ID)

2026-12-02, `audit-name-as-id`, against `origin/main` at `0c39dec0`. The founder asked for it in the
review of MR !790 (2026-12-01):

> names / strings or anything like that [must not] be used as an identifier, we must use UIDs of some
> kind and never leak UIDs through to the frontend … if we have conflicting workflow names, or
> conflicting output names, maybe we show workflow name - output name or something on the UI.

The rule, as it now stands in `.agents/conventions.md` §7a:

1. A name, label, user-typed SKU or other display string is never an **identifier**: not for joins,
   lookups, matching, dedupe, resolution or cache keys. Use UUIDs and foreign keys.
2. A UUID is never in **text a person reads**: HTML text, `title`/`aria-*`/`alt`/`placeholder`, PDFs,
   CSV and other exports, email bodies. APIs, URLs and `data-*` attributes may carry ids.
3. When labels collide, **disambiguate the display** ("Workflow – Output"). Never silently pick one.

## How the sweep was done

- `app/` and `scripts/` (where they write app data) were searched for SQLAlchemy filters on name-like
  columns (`name`, `title`, `label`, `sku`, `inventory_name`, `product_name`, `biz_e_product_name`,
  `display_name`), `filter_by(name=…)`, `func.lower(Model.name) == …`, `.in_()` on names, dicts and
  groupings keyed on names, `biz_e_product_name` uses, and client code that resolves by `.name ===`.
  Every hit was read in context. The two semgrep rules this audit ships
  (`.semgrep/advisory/ids-not-names.yml`) reproduce the SQL and dict half mechanically.
- The second pass looked for UUIDs in Jinja text nodes, JS that writes text (`textContent`,
  `createTextNode`, `title`), the PDF builders (NP3 register, licensing pack) and the CSV exports.
- Files changed by the open MRs **!790** (compliant product images, the excise adapter, `go_live.py`,
  `compliant/routes/api_routes.py`, `nz_alcohol/excise.py`, `np3_evidence_pdf.py`) and **!794** (Xero
  sync: `crm_service.py`, `xero_sync_service.py`, the oauth and crm routes, the worker) were audited but
  **not edited**. Their findings are below and in the wb tasks.

Severity: **S1** touches stock, money, compliance or another tenant and can be wrong today with
ordinary data (two products sharing a name, or a rename). **S2** the same areas, but needs an unusual
collision or only mis-labels. **S3** cosmetic or internal. **OK** is an intentional use, with the
reason.

## Part 1: names used as identifiers

| # | file:line | Matched by name | Real key (exists / should exist) | If names collide or are renamed | Sev | Disposition |
|---|---|---|---|---|---|---|
| F1 | `app/core/db/repositories/inventory_repo.py:456` `consume_final_product_fifo` | Finished lots: `InventoryItem.name == name`. `source_output_id` narrows **only when the mapping has one**. Callers: Xero sale sync (`sales_traceability_service.py:140`, passes `match.biz_e_product_name`), `POST /api/core/inventory/consume-fifo` (`inventory_routes.py:1206`, body carries a name) | `InventoryItem.source_output_id` (exists) via `ProductMapping.biz_e_source_output_id` (exists, nullable) | Two workflows whose final output is "Gin 700ml" (a second recipe, a seasonal) share one FIFO queue: a sale drains the other product's oldest batch, so the recall trace names the wrong batch, COGS is the other product's, and excise follows. A rename leaves every name-only mapping draining nothing ("Insufficient stock") | **S1** | wb **NAMEID-FIFO** (19) |
| F1a | `app/features/crm/services/sales_traceability_service.py:306` `lot_candidates`; `:292` manual assign; `:419`/`:429` review-queue stock | Lots offered to the owner by `InventoryItem.name == product_name`; a picked lot is checked with `item.name != match.biz_e_product_name`; the queue's stock count groups by name. `/api/crm/matching/candidates?product=<name>` | as F1 | The owner is offered (and may pick) the other product's lots; the "short of stock" count mixes both products | **S1** | in NAMEID-FIFO |
| F1b | `app/features/crm/services/sales_returns.py:309`, `:116` | Return's unit read from the newest lot `name == product_name`; the sale line being returned found by `product_mapping_id == mapping.id` **or** `product_name == mapping.biz_e_product_name` | `product_mapping_id`, `source_output_id` | A return books in the other product's unit or against its sale line | **S1** | in NAMEID-FIFO |
| F1c | `app/features/planning/forecast_service.py:96`; `app/features/tastings/services/tasting_service.py:736`, `:831` | Sales history per output and tasting pours matched via `biz_e_product_name` | `biz_e_source_output_id` | Forecast demand and tasting deductions credit the wrong product | S2 | in NAMEID-FIFO |
| F2 | `app/features/compliant/models/alcohol_product_profile.py:15` (unique `org_id, inventory_name`), read by name in `modules/nz_alcohol/excise.py:625`, `:864` (!790), `sales_excise.py:85`, `:91`, `movement_excise.py:141`, `stock_movements.py:173`, `compliant/service.py:562`, `costing/engine.py:205`, `tastings/services/tasting_service.py:329`, `compliant/routes/api_routes.py:1052`, `:1088` (!790), `core/backend/go_live.py:201` (!790) | Customs/excise product (ABV, pack volume, tariff item) found by the stock's or output's **name** (case-folded). One excise row per name. !790 adds `process_id` for photos only | Should exist: `AlcoholProductProfile.source_output_id` (the workflow output id), name kept for display | Two products with one name share one ABV and tariff, so the excise return and the LAL reconciliation are wrong for one of them. Renaming a product silently "unprofiles" it: its stock drops out of the return and the costing litres split | **S1** | wb **NAMEID-EXCISE** (19), after !790 |
| F3 | `app/features/costing/margins.py:84`-`158` `_lots_by_name`; `crm/services/crm_service.py:923`, `:1102` (!794) | Average unit cost per product = lots grouped by normalised name ("Library stock" folded in); sales per product by `biz_e_product_name.casefold()` | `source_output_id` | Same-named outputs blend costs, both show one wrong margin; a rename splits the history | **S1** (money) | wb **NAMEID-MARGINS** (18): fixed, margins and sales totals per output id; `tests/test_nameid_margins.py` |
| F4 | `app/features/crm/services/sales_returns.py:172` `_contact_for` | Customer for a return: by invoice first, else `XeroContact.name == credit_note.contact`, `order_by(id).limit(1)` | Xero's `Contact.ContactID` on the credit note (should be stored; `XeroCreditNote` keeps only the name) → `XeroContact.xero_contact_id` | Two contacts with one name: the return lands on whichever has the lower UUID, **silently** (breaks rule 3) | **S1** | **Fixed** by wb NAMEID-RETURN-CONTACT: `XeroCreditNote.xero_contact_id`; unresolved waits for a pick |
| F5 | `app/features/inventory/stocktake.py:318` `_system_place`; `:376` siblings | System "removed"/"loss" places found-or-created by `StockLocation.name == label`; "returned" stock merged into the lot with the same `name` + `supplier_batch_number` | A `system_kind` on the location (or a setting holding its id); the sibling via its `StockTransfer` link | A person's own place with that name (maybe inside the licensed area) receives written-off stock, changing whether it is a dutiable removal; renaming the system place creates a second one | S2 | wb **NAMEID-STOCKTAKE-PLACES** (17) |
| F6 | `app/features/process_templates/services/process_templates_service.py:238` | Whether the starter pack's workflow already exists: `Process.name == pack.name`; then `apply_product_preset(..., [pack.final_output])` configures compliance by output name | `Process.settings["starter_pack_id"]`; preset on the created output's id | A business's own "Gin" workflow is taken for the pack's and gets its compliance preset; re-applying after a rename duplicates | S2 | **Fixed** by wb NAMEID-STARTER-PACK: `Process.settings.starter_pack_id` + `starter_pack_final_output_id`; ABV preset is an output-id rule (`match_type: output`); a namesake workflow gets a distinct name; unambiguous legacy workflows backfilled |
| F7 | `app/features/execution/step_outputs.py:63`-`83` | Library-stock remainder per output: `by_name.setdefault(output["name"])` | output id | A step with two same-named outputs uses the first one's remainder for both | S3 | wb **NAMEID-STEP-OUTPUTS** (15) |
| F8 | `app/features/crm/repositories/product_mapping_repo.py:54` `list_for_product` | Mappings by `biz_e_product_name` | — | Dead code: no caller | — | **Fixed here**: removed |
| F9 | `scripts/whistlebird_migration.py:637`, `:2215`, `:1457`, `:1462` | Org and workflows by name | `--org-id`; a migration tag in `Process.settings` | `one_or_none()` raises on a duplicate, so it refuses rather than mis-picks; a renamed org/workflow makes a re-run create a second one | S3 | wb **NAMEID-SCRIPTS-ORG-BY-NAME** (14) |
| F10 | `app/features/crm/services/crm_service.py:1314`, `:1320` (!794) | Mapping import dedupe on `(biz_e_product_name, pattern)` | follows NAMEID-FIFO | Mirrors the table's unique constraint; becomes `(source_output_id, pattern)` with F1 | S3 | in NAMEID-FIFO |

### Intentional uses (OK)

| file:line | What | Why it is OK |
|---|---|---|
| `inventory/suppliers.py:138`, `:176`; `sites/service.py:155`; `hub/services/groups.py:103`; `crm/services/contact_service.py:354`; `core/db/repositories/organisation_repo.py:40` (sign-up and staff org creation) | Refuse a duplicate display name | A uniqueness check on a label is what makes rule 3 possible; nothing is resolved by it. Suppressed with a reason |
| `sites/service.py:287` `site_named` (inventory CSV import) | A site a person typed in an import file | Person's own text; `uq_sites_org_name` (unique `lower(name)`) makes it unambiguous. Suppressed |
| `core/db/repositories/inventory_repo.py:685`, `:735` (`move_lot`) | Same lot at the destination | Name is one of 15 equal lot-identity columns and a recorded `StockTransfer` must link the rows; `:735` only refuses a move. Suppressed |
| `crm/services/xero_sync_service.py:347` (!794) | Link a Biz-E contact to a hand-made Xero contact by name | Xero enforces unique contact names; only an exact, single, still-unlinked match links, else a new contact. Not suppressed (file is !794's); fine as it stands |
| `crm/services/sales_traceability_service.py:700` `_find_mapping` | Xero line description vs the owner's mapping patterns | External text the owner configured; ambiguous matches return none |
| `costing/bridge.py:107` | Xero P&L row → account by name when the row has no account id | Id first; name only when exactly one account has it |
| `costing/readiness.py:113` | Latest batch per product | Output id first; name only for legacy lots without one |
| `admin_site/operations.py:132`, `tastings/routes/tasting_routes.py:140`-`163`, `traceability_routes.py:463`, `:513`, `compliant/service.py:504`-`536`, `hub/services/offers.py:182`, `xero_contact_repo.py:90`, `cca_transfers.py:509`, `inventory_repo.py:928` (reconciliation "matching untracked", the person confirms) | `ilike` over a person's search text | Search, not identity |
| `costing/overheads.py:151`, `execution/record_step.py:157`, `inventory/suppliers.py:129` | `order_by(func.lower(name))` | Display sort |
| `data_export/service.py:283`, migrations' `dialect.name` | Table / dialect `.name` | Not a label |
| `demo_data/services/resetdb.py:285`; `scripts/ui_shots.py` | Demo and screenshot seeding | Fixture data in a seeded org |
| `inventory/frontend/js/inventory-stock-summary.js` | Groups lots by name for the stock summary | Display grouping |
| `process-modal-input-restore.js:20`, `create-process-modal.js:239`, `sourcemap.js:559`, `:1111` | Client re-selects an inventory item / historical output by name | Pre-fills a form the person then confirms, or labels a timeline card; worth moving to ids when those files are next touched, not a correctness bug today |

## Part 2: UUIDs in text a person reads

| # | file:line | What showed | Fix | Disposition |
|---|---|---|---|---|
| U1 | `app/features/site_transfers/frontend/templates/site_transfers/docket.html:4`, `:6` | The printed transfer docket showed the transfer's UUID, a "Source stock ID" UUID, and for a lot with no supplier batch it printed the **batch's (execution's) UUID as the batch**, else the lot's UUID | Rows removed (consignment reference, product, barcode and dates identify it); batch falls back to the lot's batch number, then its display label, then "—" | **Fixed here**; `tests/test_site_transfers.py::test_docket_names_the_stock_without_showing_ids` fails on the old template |
| U2 | `app/features/compliant/routes/api_routes.py:208`-`226` (!790) | NP3 evidence CSV has a "Production record IDs" column of raw UUIDs (`source_refs`) | Write each ref's label (batch code, file name, movement) | wb **NAMEID-NP3-CSV-IDS** (16), after !790 |
| U3 | `app/admin_site/templates/admin/organisation.html:26`, `person.html:33` | Staff console prints org and person ids | Staff-only, and support needs it for `--org-id` CLI commands | Founder decision: wb **NAMEID-ADMIN-IDS** (14) |
| U4 | `app/features/operational_cases/frontend/static/detail.js:95`, `:271`; `queue.js:95` | Case owner falls back to `owner_id` when the owner has no name or email | "Unknown owner" | **Fixed here**; the blocking semgrep rule `ui-text-falls-back-to-id` fired on all three before |
| U5 | `app/core/frontend/js/map-to-execution-reconciliation.js:226` | Workflow option falls back to the process id | "Untitled workflow" | **Fixed here**; same rule |
| — | NP3 register PDF (`np3_evidence_pdf.py`) | Checked with ids in every field the audit carries (record, user, file, source refs): none reach the text | — | Guarded by `tests/test_no_uuid_in_rendered_text.py::test_np3_register_pdf_shows_no_ids` |
| — | The 55 registered pages an admin of a Compliant org can open | No UUID in text or read-out attributes (`meta`, `data-*` and script config carry ids, which is allowed) | — | Guarded by `test_no_registered_page_shows_a_uuid` |
| OK | `inventory-view.js:795` `finding.reason \|\| finding.check_id`; `audit_pack.html` `control_id` | Slugs such as `untracked_items`, not UUIDs | — | Excluded from the rule by name |
| OK | `flows2-inventory.js:286`, `execution-inventory-picker-view.js:307` | Operator id fallback | Already filtered through `uuidLike` → "Unknown operator" | — |

## Guards shipped

- **`.semgrep/rules/ids-not-names.yml`** — `ui-text-falls-back-to-id` (JavaScript, **ERROR, blocking**):
  text, `title` or a read-out attribute built from `x || obj.id` / `obj.<thing>_id`. Zero findings on
  `app/` after U4/U5. `check_id` and `control_id` (slugs) are excluded.
- **`.semgrep/advisory/ids-not-names.yml`** (Python, **INFO, advisory**), run by the non-blocking
  `semgrep_perf_advisory` job (it scans the whole directory):
  - `name-as-identifier-filter`: `.filter(Model.<name-like> == …)`, `== Model.<name-like>`, `.in_()`,
    `func.lower(Model.<name-like>) == …`, `.where(...)`, `filter_by(name=…)` and friends.
  - `name-keyed-lookup-dict`: dict comprehensions keyed on `x.name`/`x.name.casefold()`/`x["name"]`,
    `d[x.name].append(...)`, `d.setdefault(x.name, ...)`.
  - 32 hits on `app/` at `0c39dec0`; 9 legitimate ones now carry `# nosemgrep: … -- <reason>` and
    one dead method was removed, leaving **22 open**, all inside the wb tasks above. They stay
    advisory until those land; promote them into `.semgrep/rules/` when the advisory job is clean.
- All three rules have fixtures under `.semgrep/fixtures/<rule-id>/` and are in
  `scripts/rule_candidates.py`'s `TESTED_RULE_FILES`, so `semgrep_learned_rules` proves them.
- **`tests/test_no_uuid_in_rendered_text.py`** (about 3 s): renders every registered page without a
  path parameter as a signed-in admin and fails on a UUID in text or `title`/`aria-label`/`alt`/
  `placeholder`; builds the NP3 register PDF from id-bearing input and fails on a UUID in its text.
  Mutation-checked: a `{{ g.current_org_id }}` added to the page shell and `source_refs` added to the
  PDF's evidence line each turn it red. The helper is `tests/uuid_text.py`, reusable by any test.

## Not covered

- Client-rendered text beyond the `name || id` fallback shape (for example an id interpolated into a
  template literal) is not scanned; the e2e page audit (`tests/e2e/page_load_audit.py`) is opt-in and
  could take the same `visible_uuids` check later.
- The licensing pack PDF and the stock-value, stocktake and wine-trace CSVs were read, not tested: none
  write an id column today.
- Email bodies: `app/` has no email sender today (no SMTP or mail-API call), so there is nothing to
  scan. The first one should reuse `tests/uuid_text.py`.
