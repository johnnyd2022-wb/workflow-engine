# Repo Conventions

Owned by the **repo-conventions** skill. Every builder (new-feature, review-feature,
fix-bug) reads this first. Extracted from evidence in this repo, not from a template —
each rule cites where it was observed. `new-feature`'s scaffold description is a rough
shape; this file is the actual, current pattern and wins on conflict.

Complements `cto-software-architect` (owns ADRs / architecture *decisions* in the
founder ops workspace). This file is code-level style + patterns, one level down from
architecture — link to ADRs when a rule exists because of one, don't restate the
decision here.

Append one lesson per shipped feature (new-feature's step 8) or fixed bug (fix-bug's
patch loop). Keep entries evidence-based: a rule without a file:line is a guess, not a
convention.

## 1. Blueprint / feature layout

Feature code lives under `app/features/<slug>/`, split by concern into subdirectories,
**not** flat files:

```
app/features/<slug>/
  routes/       # api_routes.py, page_routes.py, oauth_routes.py — thin, one Blueprint each
  services/     # <slug>_service.py — business logic, no Flask imports
  repositories/ # <name>_repo.py — one per model, all queries live here
  models/       # one file per SQLAlchemy model
  frontend/     # templates/, css/, js/
```
Evidence: `app/features/crm/{routes,services,repositories,models,frontend}/`, and the same
split under every other `app/features/*/` — the established split, not a one-off. The
always-on core blueprint predates it. `app/core/backend/backend.py` was a single
5,820-line route file when this section was written; it is now a remainder of a few
hundred lines, its routes carved out into sibling modules in `app/core/backend/`
(`execution_routes.py`, `inventory_routes.py`, `process_design_routes.py`, …). The
`backend_size` CI job (`ci/pipeline.yml:120`, `scripts/check_backend_size.py`) fails any MR
that makes `backend.py` longer, so a new route never goes there — put it in a feature
slice (or a `*_routes.py` module beside the others for Core) and don't copy the
monolith's shape.

Multiple `Blueprint()` objects per feature are normal: `app/features/crm/crm_bp.py:15`
(parent), plus `crm_api` (`routes/api_routes.py:14`), `crm_pages`
(`routes/page_routes.py:11`), `crm_oauth` (`routes/oauth_routes.py:18`).

## 2. Repository pattern (data access)

Every table gets a `<Name>Repository` class in `repositories/<name>_repo.py`, constructed
with a `Session`, one method per query shape. There is **no shared scoped-query helper**
— every method takes `org_id` explicitly and filters inline:

```python
# app/features/crm/repositories/product_mapping_repo.py:36-44
def get_by_id(self, mapping_id: UUID, org_id: UUID) -> ProductMapping | None:
    return (
        self.db.query(ProductMapping)
        .filter(ProductMapping.id == mapping_id, ProductMapping.org_id == org_id)
        .first()
    )
```
Same shape in `app/core/db/repositories/execution_repo.py:174,184,195` and
`app/features/crm/repositories/xero_token_repo.py:24,54,61`. Write new repository
methods the same way — explicit `org_id` parameter, inline `.filter(Model.org_id ==
org_id)` — rather than inventing a shared scoping helper the codebase doesn't have.

## 3. Auth/org-scope enforcement — a real discrepancy, not just a convention

`app/core/security/permissions.py` defines three decorators: `requires_auth` (29-52),
`requires_role` (10-26), `requires_org_scope` (29-39, checks `g.current_org_id`). In
practice **`requires_org_scope` is used almost nowhere** — only in
`app/api/routes/org_routes.py`, not in the 32 `@requires_auth`-decorated routes in
`app/features/crm/routes/api_routes.py` or the 61 in `app/core/backend/backend.py`.
Org scoping is actually enforced upstream, by `app/api/middleware/tenant_context.py`
populating `g.current_org_id`/`g.org_id` on every request (lines 44-98) before any route
runs — the decorator is a belt no one wears because the middleware is already the braces.
This matches CLAUDE.md's documented pipeline (middleware sets tenant context, decorator
just checks auth) — the decorator's existence just reads as more per-route enforcement
than actually happens. Not a bug, but new code should not assume `@requires_org_scope`
guards anything beyond `org_routes.py`; rely on the middleware having already run.

**Duplicate org-id accessor — flagged, not fixed.** The middleware sets *both*
`g.current_org_id` (already a `UUID`) and `g.org_id` (`str(org.id)`) —
`tenant_context.py:92,98`. 95 call sites read `g.org_id` (and then do `UUID(g.org_id)`
themselves, e.g. `app/features/crm/routes/api_routes.py:32`) vs 13 reading
`g.current_org_id` directly. Both work; the split is pure historical accretion, not two
intentional APIs. **Recommendation for new code: use `g.current_org_id`** (already typed,
no repeated `UUID(...)` cast) — but this file records the pattern, it doesn't migrate 95
call sites. Flagged to Johnny in the same pass that produced this file; a repo-wide
rename is a judgment call for him, not something to silently do mid-feature.

## 4. Request/response validation

No marshmallow/DRF-style schema layer repo-wide. Where a payload is complex or
security-sensitive enough to need a boundary, a **pydantic `BaseModel` with
`ConfigDict(extra="forbid")`** guards it, named after what it validates (not a generic
`schemas.py`) and colocated with the handler it guards:
`app/core/backend/complete_step_payload.py:11,39-46` — explicit size/depth/node-count
caps alongside the shape validation, because the endpoint accepts nested JSON from the
client. Simple CRUD payloads are parsed by hand in the route (`request.args.get(...)`,
manual `int()`/bounds-checking — see `list_customers` in
`app/features/crm/routes/api_routes.py:26-40`). Reach for a pydantic model at the same
bar `complete_step_payload.py` set: nested/dynamic JSON, or a mass-assignment risk — not
for a handful of scalar query params.

## 5. Inventory writes — hard rule, not a style preference

Any code touching `inventory_items.quantity` must go through the guard in
`app/core/domain/inventory_quantity_guard.py` and pass an
`InventoryQuantityWriteReason` — enforced in three layers (ORM `before_flush`, a
transaction-local Postgres GUC, and a DB trigger), documented at
`inventory_quantity_guard.py:1-20`. The module docstring's hard rule bears repeating
here because it's easy to violate from a new feature: **handlers that run inside the
same DB transaction as an inventory write must not perform external I/O, message
publishing, HTTP callbacks, or fire-and-forget async work** — side effects belong after
commit or in an out-of-band worker. This is enforced by review, not by a lint rule; treat
it as load-bearing.

## 6. Testing — flat files on shared fixtures (older files still carry their own)

Actual layout is `tests/test_<thing>.py`, flat — **not** `tests/unit/<slug>/` +
`tests/integration/<slug>/` as `new-feature`'s scaffold in step 2 suggests — with
`tests/e2e/` for Playwright and `tests/js/` for the browser-script suites. Shared
fixtures live in `tests/conftest.py` (owned by the **test-fixtures** skill; it also holds
the `live_server` gate owned by **suite-warden** and a session-end purge of the
organisations a run created): `db` (a session, closed and removed afterwards) and
`two_org_two_user` (the isolated two-tenant world `security-audit` and `e2e-playwright`
assume). Test data comes from the factory-boy factories in `tests/factories.py`
(`OrganisationFactory`, `UserFactory`, `InventoryItemFactory`, `ProcessFactory`,
`ExecutionFactory`, …); `factory-boy` is in `pyproject.toml`'s `dev` extra.

The older files predate this: many still redefine their own `db` fixture (e.g.
`tests/test_dashboard_summary.py:39`, which shadows the shared one) and some hand-seed two
organisations and tear them down in a `finally` block. That is legacy repetition, not the
pattern — write new tests as flat `tests/test_<slug>.py` files on the shared `db` fixture
and the factories, not the `tests/unit/<slug>/` shape in `new-feature`'s SKILL.md text.

## 7. Naming

- Files: `<name>_repo.py`, `<name>_service.py`, `<name>_routes.py` — suffix states the
  role, no `Impl`/interface split.
- Route functions: verb-first, resource-named (`list_customers`, `get_customer`) —
  `app/features/crm/routes/api_routes.py:27,44`.
- Utilities: shared/cross-feature helpers live in `app/core/utils/`; a feature's own
  helpers stay inside that feature's directory (no repo-wide `app/utils/misc.py`
  dumping ground) — confirmed by `app/utils/` holding only genuinely global things
  (`config_loader.py`) versus `app/core/utils/` and per-feature dirs holding the rest.

## 7a. IDs, not names (AUDIT-NAME-AS-ID, founder's rule of 2026-12-01)

- **A name is display text, never an identifier.** Joins, lookups, matching, dedupe, resolution and cache
  keys use UUIDs and foreign keys: a lot by its id or `source_output_id`, a product by its workflow output
  id, a customer by its contact id. Two products can share a name and any of them can be renamed.
  `consume_final_product_fifo` draining stock by product name is the cautionary case
  (`app/core/db/repositories/inventory_repo.py:456`, wb NAMEID-FIFO).
- **Legitimate name matches say so.** A uniqueness check on a display name, a search over what a person
  typed, or an import that refuses an ambiguous match is fine; it carries
  `# nosemgrep: name-as-identifier-filter -- <reason>` (e.g. `app/features/inventory/suppliers.py:138`).
  The advisory rules are `.semgrep/advisory/ids-not-names.yml`.
- **No UUID in text a person reads**: HTML text, `title`/`aria-*`/`alt`/`placeholder`, PDFs, CSVs, emails.
  APIs, URLs and `data-*` attributes may carry ids. A missing name falls back to a word ("Unknown
  owner"), never `|| x.id`: the blocking rule `ui-text-falls-back-to-id` (`.semgrep/rules/ids-not-names.yml`)
  and `tests/test_no_uuid_in_rendered_text.py` enforce it. Scan new rendered output with `tests/uuid_text.py`.
- **When labels collide, disambiguate the display** ("Workflow – Output"); never silently pick one
  (`app/features/crm/services/sales_returns.py:172` does, wb NAMEID-RETURN-CONTACT).
- The full sweep: `.agents/reports/audit/name-as-id-2026-12.md`.

## Open items for Johnny (from this pass, not silently changed)

1. `g.org_id` vs `g.current_org_id` duplication (§3) — consider a repo-wide migration to
   `g.current_org_id` once there's a quiet window; 95 call sites, mechanical but not
   zero-risk.
2. `requires_org_scope` is effectively dead code outside `org_routes.py` (§3) — either
   start using it as real defense-in-depth on new routes, or accept the middleware is
   the actual enforcement and stop implying otherwise.
3. §3 was not re-checked in the 2026-11-03 pass that fixed §1 and §6, and two of its
   claims no longer match the tree: `requires_org_scope` is applied 45 times across
   `org_routes.py`, `planning/routes.py` and four `compliant/routes/*` modules (not "only in
   `org_routes.py`"), and `backend.py` now holds 7 `@requires_auth` routes (not 61). Open
   item 2 rests on the first claim. The `g.org_id` / `g.current_org_id` counts (95 and 13)
   were not recounted either. Re-derive §3 before relying on it.

## 8. A second way in must be added where the first one is resolved (public MCP 8.2b)

- **Resolve a bearer token in `tenant_context`, and only when there is no session user.**
  `app/api/middleware/tenant_context.py` (`_authenticate_bearer`): a request that carries a session
  user is always a session request, so a token can never be used to step round the session's CSRF
  check. Everything after it (the two-factor, staff-site and access-policy hooks) then runs on the
  same `g.current_user` as for a session.
- **Narrow a token in `POLICY`, not in each route.** `access_policy.token_access` lets a token
  through only on GET/HEAD where the rule names a view permission (`READ_PERMISSIONS`), is
  `PUBLIC`, or is `MCP_TOKEN_ENDPOINTS`. A new route is closed to tokens until its rule names a view
  permission. A new anonymous endpoint (the OAuth ones) also goes in `tenant_context.PUBLIC_ENDPOINTS`
  so a stray cookie or bearer header never gives it a tenant.
- **Endpoints that look up a row by a secret are the one place a repository method has no `org_id`
  yet.** `GrantRepository.find_*_by_hash` runs `unscoped()` for exactly that lookup, then the caller
  works inside `tenant_scope(row.org_id)`.
- **A consent form posts to our own origin, so its referrer policy is `same-origin`.** Flask-WTF
  checks the Referer on HTTPS; `no-referrer` made every approval fail with "The referrer header is
  missing" (caught by `tests/e2e/test_mcp_oauth_consent.py`, not by the unit tests, which run with
  CSRF off).

## 9. A server that only forwards a token must be tested against the real app (public MCP 8.2c)

- **Drive `bize_mcp` against the Flask app, not a stub**, through a transport adapter
  (`tests/mcp_server/support.py: FlaskTransport`). The access policy, tenant filter and the bearer
  path are what make a call safe; a stub only proves the adapter calls what it was told to.
- **The app's HTTP client must not keep state between callers.** `httpx` keeps cookies the app sets;
  `bize_mcp/client.py` clears them after every response (`tests/mcp_server/test_security.py`).
- **Anything a model can type is untrusted in a log line or a path.** Operation ids are sanitised before
  they reach the `mcp.execute` event, and path values are encoded and refused if they hold `/`, `..` or
  control characters.
- **An absent optional dependency is a skip, not a failure.** The MCP tests `importorskip("mcp")`; CI's
  `relevant_tests` and `unit_tests` jobs install `--extra mcp`, so they run there.

## 10. A cross-organisation feature keeps its own tables and its own read rules (Producer Hub)

- **Don't inherit `TenantScoped` on a deliberately cross-org table**; the global filter would hide other
  businesses' rows. Give every row an `org_id` anyway (the test purge and org admins need it) and make every
  repository/service read take the *viewer*, applying the feature's own rules (`app/features/hub/services/`).
- **Another org's account status is read through Core `table()` objects**, never the tenant-scoped ORM
  entity, and only the status columns (`app/features/hub/services/liveness.py`). That keeps the tenant filter
  out of it and makes the narrow read auditable in one place.
- **Evaluate membership live per request** (`services/membership.py`) and evaluate *other* people's
  liveness in SQL on read; a flush hook (`services/membership_hook.py`) is only a belt. A cut-off that
  depends on a hook misses the writes the hook can't see (an access end date passing).
- **Never `NOT IN (NULL)`**: `col.notin_(ids or {None})` matches nothing. Only add the filter when the
  set is non-empty (`services/feed.py`, caught by `tests/hub/test_hub_feed.py`).
- **A page-scoped look is a stylesheet whose every selector sits under one root class**, with a test that
  parses it (`tests/hub/test_hub_boundary.py::test_ac9_*`); a per-response CSP addition goes through
  `g.csp_frame_src`, popped by the app's after_request.

## 11. Finished product images follow recorded lineage

Use the finished inventory type and the recorded terminal execution step when displaying a
workflow photo on a stock lot. A legacy lot may have only its source batch. A recorded step must
agree with the recorded batch. Lists use a single metadata query for their returned lots and
the binary photo loads through an authenticated endpoint. See
`app/core/db/repositories/product_image_repo.py:72` and `tests/test_product_images.py:66`.

## 12. Slow third-party work runs in a worker; a request only queues it (Xero sync, XERO-BG-SYNC)

- **A request handler never runs Xero sync code.** It calls `app/features/xero_sync/services/queue.py`
  (`enqueue_sync`, `enqueue_sync_quietly` for a follow-up that must not fail its caller) and answers 202; the
  `workflow xero worker` process runs it. `tests/test_xero_sync_import_guard.py` walks the static import graph
  from every route module, function-local imports included, and fails if `xero_sync_service` is reachable.
- **Coalesce with a partial unique index, not read-then-insert**: `INSERT … ON CONFLICT DO NOTHING` against
  `uq_xero_sync_requests_queued (org_id, kind, coalesce_key) WHERE status='queued'`
  (`repositories/sync_request_repo.py`). Proved with four racing threads in `tests/test_xero_sync_worker.py`.
- **A lock that must survive commits is session-level, on its own connection** (`runner.org_lock`). A
  transaction-level advisory lock ends at the sync's first per-phase commit.
- **An upsert into a be-cache dependency table compares before it writes** (`app/core/db/column_values.py`).
  Any UPDATE fires the generation trigger whatever it wrote, and a Xero float `0.1` vs a stored
  `Decimal('0.1000')` is unequal to SQLAlchemy, so compare the way the column stores the value.
- **Tests drain only their own org** (`XeroSyncWorker(...).run_pending(org_ids=[org.id])`), and stub Xero at
  `XeroAPIClient`'s methods, so a row another test left behind can never reach the real Xero API.

## 13. Shared design system

Start with the user's next decision. Give the page one clear primary action,
visible at 390px for recording work. Prefill known values, keep exceptions actionable
and reveal supporting detail on demand. Use concise NZ English. Preserve precise
financial and regulatory meaning. A medium producer's extra complexity should stay
out of the way of the same everyday task at a small producer.

- Inspect `app/core/frontend/css/design-system.css` (tokens and primitives),
  `app/core/frontend/shared/` (templates) and `app/ui/shared/` (behaviour) first.
  Reuse or extend containers, text styles, cards, tabs, bars, inputs, dialogs,
  charts and graphic interactions. Keep shared colours, type, spacing, focus
  and interaction states consistent. Avoid page-specific copies and hard-coded
  substitutes for shared tokens. Add a missing common pattern once, with accessible
  keyboard, touch and text alternatives. Keep business logic in its module.
- Record shared changes and examples on `GL-UX-SYSTEM`. Declare shared files on WB,
  coordinate one writer per file and test other consumers, including direct and
  boosted navigation. Use separate worktrees and isolated test databases.
- Exercise the journey with `GL-UX-FIXTURES` when available. Compare small and medium
  producers and test each applicable restricted role, including denied API actions
  and cross-organisation isolation. Inspect console, network and accessibility
  evidence. Compare performance on matching datasets against
  `.agents/perf/budgets.json`. Investigate advisory findings even on green pipelines.
- Compare the exemplar, target and final screenshots for hierarchy, consistency,
  language and effort. Fix, retest and recapture. Record the revision, roles,
  states, measurements, screenshot links and unresolved issues on WB.
