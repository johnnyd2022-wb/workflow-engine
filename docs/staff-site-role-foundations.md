# Staff site role foundations (7.1g, partial)

## Delivered boundary

Custom roles have `site_access_mode`: `all` or `selected`. Existing roles receive `all`
and no grants. Built-in roles keep all-site compatibility. `OrgRoleSite` stores selected
sites; composite organisation/role and organisation/site foreign keys prohibit tenant
mixing. No stock, execution, transfer or customer ownership files change in this slice.

Admins can prepare unassigned selected-site roles through the role editor and `/org/roles`.
Grants accept active same-org sites only. Existing archived grants survive unrelated edits,
so historical authorization is retained; archive status still prevents operational writes.
Empty selected grants mean no access. An all-site role cannot carry selected grants.
Role/grant/assignment changes serialize through an organisation `FOR NO KEY UPDATE` lock.

**Selected-role assignment is open on the test site only.** Its deploy scripts set `SELECTED_SITE_ROLES=on`
(`_switched_on` in `staff_site_roles.py`). Production ignores that setting, so opening it there is a reviewed code
change, and it is off everywhere else (`tests/test_staff_site_switch.py`). While it is off, creating or inviting a person with a selected
role, changing a person's role to selected, and changing an occupied role to selected all
fail on the server. There is no additional admin switch. Switching it on opens only the endpoints listed under "First step built"; every other registry entry remains blocked.

A privileged/raw selected assignment also fails closed in central middleware. Fresh scalar
SQL, in one statement, resolves the trusted user/org/custom role/grants and bypasses ORM
identity-map cache. Missing, foreign, mismatched or malformed roles and missing/empty selected
grants never fall back to built-in permissions/all sites. No organisation site/operations
flag appears in this authorization decision: opt-out cannot remove staff restrictions.

Authentication/session-exit and immutable public assets have exact endpoint/method
exemptions. Ordinary RBAC's `PUBLIC` contract is not reused: `/auth/me` returns private
information, and broad `serve_*` handlers can render private projections. Staff-site
middleware runs before RBAC redirects, and retains normal RBAC checks for all-site users.
The scope is immutable and request-local, and is explicitly cleared at teardown.

The static registry covers all live endpoint/method pairs on this base and the pending
whole-org CCA movement register. Unknown additions default to denial; the coverage test
requires an explicit audit entry. Being listed as blocked is not an operational guard.

## First step built: looking at the stock at their own sites

With the gate switched on, a selected-site role can see the stock at its sites, look after its own sign-in (next
section), and do what each later step below opened. Johnny decides when production gets it.

| Endpoint | What it answers |
| --- | --- |
| `core.inventory_view` | The Inventory page, without the links, filters and panels that would be refused. |
| `core.list_inventory` | `app/features/inventory/site_stock.py`: lots at granted sites only, with totals over those lots. Only facts about the lot itself: no workflow, inputs, planned batches, findings or history. A lot with no site is left out. |
| `sites.site_choices` | Granted sites only. |
| `auth.get_current_user` | The person's own account. |
| `serve_ui_shared` | The app's own scripts and styles, no organisation's data. |

`permissions_for` narrows such a person to `SELECTED_PERMISSIONS` (`inventory.view`, `inventory.adjust` from the third step, and `production.view` and `production.record` from the fifth), whatever else the role
grants, so every page hides what they can't use. Opening any other page goes to the Inventory page. A role that can't
see stock goes to Record a production step if it records production, else to the account page; every other request answers 403. `tests/test_staff_site_roles.py` names every open endpoint, so opening one more is a reviewed
change.

## Second step built: their own sign-in

`/core/settings` (`core.settings`) opens for them with their password, two-factor, passkeys and a sign-out button.
The profile, session length, appearance, Google link and every business section are left out of the page, and the
requests behind them stay blocked. Nothing opened takes a person or a site: each acts on the signed-in person, and
someone else's passkey id is a 404.

| Endpoint | What it does |
| --- | --- |
| `auth.change_password` | Their own password, with the current one. |
| `auth.enroll_2fa`, `auth.enable_2fa`, `auth.disable_2fa` | Their own authenticator app. |
| `passkeys.*` | Their own passkeys, and confirming it's them first. |
| `auth.get_csrf_token` | A fresh token for the open page. Changing the password starts a new session, so the page needs one. |

Signing out was already open. The two-factor gate (`two_factor_policy.py`) runs first and sends anyone who must set
up two-factor to this page, so the page has to open for them; until they finish, the gate refuses the rest. Today it
asks only administrators, who can't be limited to some sites. `tests/test_staff_site_account.py` turns it on for
everyone to prove the two work together. A role left with no sites is refused everything but signing out: a page says so and
offers it (`app/ui/templates/staff_no_sites.html`), and other requests answer 403.

## Third step built: recording stock

A role that grants `inventory.adjust` can add a delivery and correct a count, at its own sites
(`app/features/inventory/site_recording.py`). The person's sites are read again under the organisation's SHARE lock,
before the site and lot locks, so a role change and a write take turns (`tests/test_staff_site_recording.py`).

| Endpoint | What it does |
| --- | --- |
| `core.inventory_add_manual` | The form for one delivery, without the cost, paid-for and untracked-stock parts. |
| `core.create_inventory_item` | A new raw-material lot at one of their sites. A site left out means their only site, never the business's default. A barcode, a source batch, details, a cost or a purchase is refused: a barcode is one lot across the business, and the others reach past the person's sites. |
| `core.adjust_inventory_item_quantity` | The quantity of a lot whose stored site is theirs. Any other lot is the 404 an unknown one gets. |

Editing the rest of a lot, deleting, moving, holding, CSV and barcode scanning, disposals and FIFO consumption stay
blocked. Moves within one site are still to do.

## Fourth step built: moving stock between sites

They send only from their own sites, to any active site, and receive only at their own sites. The checks are in
`app/features/site_transfers/service.py` (`scope`), once before the module looks at the lot and again under the
organisation's lock (`tests/test_staff_site_transfers.py`).

| Endpoint | What it does |
| --- | --- |
| `site_transfers.page`, `site_transfers.list_transfers` | Deliveries that start or end at one of their sites. |
| `site_transfers.detail`, `site_transfers.docket` | One of those. Any other is the 404 an unknown id gets. |
| `site_transfers.options` | Their own lots and areas to send from, and the name of every active site to send to. |
| `site_transfers.dispatch` | A lot at their site. Any other lot is the 404 an unknown one gets. They can't choose an area inside a site that isn't theirs. |
| `site_transfers.receive` | A delivery to their site, with damage and loss. From the sending end it is refused. More than was sent comes off the sending site's books, so it needs both sites. |

From one end they see the other site's name, the lot, and the delivery's quantities, carrier, reference and date.
They don't see the other end's lot id, area, address, reason for a loss, or the licence and approval details.
With the NZ alcohol module on, sending needs `compliance.manage`, which only administrators hold, so they can
receive but not send.

## Fifth step built: recording production

A role that grants `production.view` and `production.record` can start a batch at one of its sites
and record the steps of any batch there (`app/features/execution/site_production.py`). A batch's stored site never
changes, so it answers for the batch, its steps and its files. A batch at another site, or at none, gets the answer
an unknown id gets (`tests/test_staff_site_production.py`).

| Endpoint | What it does |
| --- | --- |
| `record_step.record_page`, `record_step.get_record_options` | Batches at their sites, with every count and date over those alone. Every finished workflow, as a workflow has no site. |
| `core.flows_batches_start` | The recording screen. A new batch asks which of their sites it is made at; the stock to pick from follows it. |
| `core.create_execution` | A batch at one of their sites. A site left out means their only site, never the business's default. |
| `core.get_execution`, `core.get_execution_with_process` | Which step is next. Not what earlier steps used, made or said, nor who recorded them. |
| `core.complete_step` | A step of their batch, from lots at the batch's site. Untracked lots to reconcile, a lot named under another key, and evidence ids are refused. |
| `core.get_process`, `core.process_docs_list`, `core.process_docs_download`, `compliant.compliant_api.capture_context` | The steps, instructions and compliance prompts of a workflow. These belong to the business, not to a site. |
| `core.evidence_*` | The files on their batches, added, read and removed. |
| `record_step.get_site_lots` | The lots to pick from: those at the batch's site, with what is past its date, not ready or a customer's own. It needs `production.record`, not `inventory.view`, so recording works for a role that can't open Inventory. Someone at every site is refused, and `core.list_inventory` still needs `inventory.view` from everyone. |

Starting a batch and changing its files read the person's sites again under the organisation's SHARE lock.
Completing a step must lock the step first, so it checks before, and again once `complete_step` holds the
organisation; losing the site in between rolls the step back. The picker can't say "made with expired ingredients",
as that comes from tracing across the business; the lot's own expiry date is still flagged.

The batches list and page, corrections to a recorded step, untracked stock, wastage, planning and workflow editing
stay blocked.

## Sixth step built: stocktakes

`inventory.view` reads and `inventory.adjust` counts, at their own sites (`app/features/inventory/site_counting.py`).
A count is of one site and never changes site, so its stored site answers for the count, its lines and its
differences. A count of another site, or of the whole business from before sites were on, gets the answer an unknown
id gets, even for a line that names a lot of theirs (`tests/test_staff_site_stocktakes.py`). Every write reads the
person's sites again under the organisation's SHARE lock.

| Endpoint | What it does |
| --- | --- |
| `stocktake.stocktake_page`, `stocktake.list_stocktakes` | Counts, due dates and open differences of their sites. A site with no clock of its own shows no date, never the business's. |
| `stocktake.create_stocktake` | A count of one of their sites. A site left out means their only site, never the business's default. |
| `stocktake.get_stocktake`, `stocktake.count_stocktake_line`, `stocktake.complete_stocktake` | One of those counts. |
| `stocktake.resolve_stocktake_line` | Any reason. "Found elsewhere" and "came back" move stock, so they follow the rules of the seventh step; each line lists the places it can use (`place_ids`). |
| `stocktake.get_stock_position` | Lots at their sites, on screen or as a file, without the workflow that made them or what the business has declared. |

The reconciliation stays blocked, as it compares a count with what was declared for a licence, which can cover other
sites. So does the schedule's setting.

## Seventh step built: moves within a site

`inventory.adjust` moves a lot between places at its own site (`app/features/inventory/site_places.py`,
`tests/test_staff_site_moves.py`). Crossing the licensed area's boundary changes excise, so it stays with people who
work at every site.

| Endpoint | What it does |
| --- | --- |
| `stock_locations.move_stock` | A lot at their site, to a place there. Any other lot is the 404 an unknown one gets. A place at another site, one that doesn't exist and a stocktake's write-off place get one refusal. |

- Which licence a place is under is the compliance register's answer (`licensed_areas.same_licence_places`). Two
  licences at one site count as two areas, as each has its own entry. With no register, each place's own flag decides.
- The day of the move and today must both allow it, so a date from before a licence began isn't a way round.
- `move_lot` allows a crossing in one step when the multiple-sites plan has lapsed; for these staff it is still refused.
- The person's sites are read again under the organisation's SHARE lock (`own_lot`). Someone who worked at every site
  when the request began, and no longer does, is refused (`app/core/security/staff_site_recheck.py`).

## Next activation audit

The Inventory list, adding a delivery, correcting a count, moving stock between sites, recording production, stocktakes and moves within a site are done as above. All of the following remain blocked for selected staff until their reviewed integration.
Every server mutation must authorize trusted persisted subjects, rather than client tags.
An explicit selected/default site may narrow scope, never broaden it; an ungranted default
or unknown/null historical site fails closed. Customer ownership and staff sites intersect.

| Surface | Files / required guard or projection |
| --- | --- |
| Inventory CRUD, adjust, FIFO/manual sales | `app/core/backend/backend.py`, `inventory_repo.py`: explicit granted shipping site; all consumed/deposited lots checked before writes; selected queries filtered and aggregates recomputed. Carve routes first rather than expand the legacy file. |
| Barcode/CSV | `inventory_upload_routes.py`: barcode matches and CSV preview/commit only resolve authorized sites/lots; no preview or error leaking remote matches. |
| Production beyond recording | The batches list and page, `execution_record_routes.py` corrections, and reconciliation: persisted execution site, and every lot an earlier step names, require grants. Lock order Step → Execution → Order → Org/Site → sorted Inventory. |
| Locations | `stock_locations.py`: the list of places and adding one. Pages for these staff read their own sites' places from `sites.site_choices` and `site_transfers.options`. |
| Lineage | Workflow traces and reconciliation: authorize parent execution before file bytes, children, embedded JSON or historic graph traversal. Filtering only the current lot site is insufficient. |
| Wastage and stocktake reconciliation | Wastage routes: scope every debited lot before writes. The reconciliation: declared figures belong to a licence, not a site. |
| Planning | `features/planning`: batches/board/start plus material snapshots and dependent executions. Current demand headers are org-wide; narrowing batch rows alone does not secure their aggregates or cancellations. |
| Dashboard, activity and feeds | dashboard/activity routes and `changes_feed.py`: raw SQL, cursors, ETags, counts and JSON payloads require scoped sources. Deleted/legacy events lacking trusted site proof cannot be guessed to the default site. |
| CRM/sales valuation and reconciliation | Sales imports, manual consumption, value/cost reports and matches require granted shipping stock and the ownership guard; global totals can leak inaccessible lots. |
| Module registers/exports | Compliant CCA movement GET stays blocked until period aggregates and both-end source/destination snapshots are filtered. Module routes belong to their owner. |
| Customer portal realm | Customer principal authorization is separate; never turn an external customer principal into staff all-site access. Background jobs use an explicit system context, not implicit absence of scope. |

Query criteria are defense in depth, not a substitute for DTO/file/raw-SQL authorization.
Before-flush mutation guards must also catch retained identity-map instances, bulk paths,
children and inferred destinations. All unsupported paths remain denied during activation.

## Concurrency and prerequisites

This migration follows the two actual heads `contract_orders_001` and `multiple_sites_001`.
It does not rewrite applied planner/contract migration ancestry. The integration owner can
restack the new migration after intervening heads; submitted parents remain untouched.

Middleware does not take an ambient organisation lock: planned-batch services currently
upgrade to `FOR UPDATE`, and concurrent SHARE→UPDATE upgrades could deadlock. Before any
future stock write, refresh staff scope after the existing organisation SHARE lock and before
site/inventory locks. Admin assignment/grant changes use NO KEY UPDATE, which conflicts with
SHARE while remaining compatible with foreign-key KEY SHARE. Review this with the ownership
Step → Execution → Order → Org/Site → Inventory lock order and add revocation-versus-write
regressions in the activation MR. Read authorization is a single-statement snapshot.

Downgrade refuses assigned selected roles; removing restrictions must not silently broaden
holders to all sites. Privileged raw SQL bypasses API staging and can configure invalid data,
but request scope still rejects it. Full 7.1g remains open.
