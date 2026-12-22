# Time to usable (TTU)

The target is at most two seconds from navigation start until a person can use the primary content. Keep LCP alongside TTU. A shell or spinner can paint before the data arrives. Use the same checks in Playwright and the Chrome keypad extension, without a telemetry service or an application endpoint.

## Plan

1. Map every route in the browser page audit, including parameterised details. Verify the selectors against seeded and empty states.
2. Observe the required results and controls in the document. Require successful primary data loads and check the result again after a paint opportunity. Ignore background polling and optional hints. A legitimate empty result counts. A loading placeholder, failed request or error message does not.
3. Record each navigation in the local metrics database with the existing page audit. Separate cold and warm samples, timeouts and errors. Keep route templates and timings only for TTU. Compare the median, p75 and p95 with sample counts. Use five cold/warm pairs per page for routine comparisons and more observations before drawing conclusions about tails.
4. Verify delayed data, late rendering, errors and unrelated work with Playwright. Validate a complete audit before updating the keypad. Retain the current metrics for other sites.

## Page criteria

These are initial page loads. Later interactions such as saving or changing a period need their own timers. Do not mutate records to test a button. The checks are observable proxies for readiness and do not prove that every action works.

| Page | First usable state |
| --- | --- |
| `/` | Landing message and primary link available |
| `/compliant` | Compliance module choices available |
| `/compliant/nz-alcohol` | Alcohol compliance summary and module choices populated |
| `/compliant/nz-alcohol/configuration` | Current settings and ABV rules available |
| `/compliant/nz-alcohol/customs` | Selected period, draft (including a nil return) and position figures displayed |
| `/compliant/nz-alcohol/customs/records` | Records register and control status available |
| `/compliant/nz-alcohol/customs/records/<control_id>` | Selected control and its evidence or empty state displayed |
| `/compliant/nz-alcohol/customs/settings` | Excise settings, product mapping, categories, rates and position available |
| `/compliant/nz-alcohol/customs/stock` | Stock position, relevant locations, inventory and count status displayed |
| `/compliant/nz-alcohol/customs/transfers` | Transfer list and destination choices available |
| `/compliant/nz-alcohol/food-registrations` | Registration list or add-first-registration state displayed |
| `/compliant/nz-alcohol/food-safety` | Verification and food safety audit summary displayed |
| `/compliant/nz-alcohol/food-safety/checks` | Audit checklist and statuses displayed |
| `/compliant/nz-alcohol/licensing` | Licence register or add-first-licence state displayed |
| `/compliant/nz-alcohol/np3-audit/check/<control_id>` | Selected check, evidence and available actions displayed |
| `/compliant/nz-alcohol/premises` | Registered premises or setup action available |
| `/compliant/nz-alcohol/wine` | Wine records or setup state available |
| `/compliant/tools` | Calculator choices available |
| `/core` | Workspace navigation and feature choices available |
| `/core/ai-assistants` | Assistant access settings and grant list loaded |
| `/core/cases` | Cases or create-first-case action available |
| `/core/cases/<case_id>` | Selected case and actions displayed |
| `/core/cases/new` | New case fields editable |
| `/core/contracts` | Orders or create-first-order action displayed |
| `/core/contracts/<order_id>` | Selected order and workflow controls available |
| `/core/contracts/<order_id>/portal-sharing` | Portal sharing status and options for this order available |
| `/core/contracts/materials` | Customer material register available |
| `/core/costing/costs` | Cost readiness, stock valuation and materials list displayed |
| `/core/costing/margins` | Margins or explanation of missing sales displayed |
| `/core/costing/purchases` | Purchases or connection instructions displayed |
| `/core/costing/rules` | Rules or add-first-rule state displayed |
| `/core/dashboard` | Summary cards and main actions populated |
| `/core/executions/<execution_id>/steps/<step_id>/record` | Selected execution step and recording fields available |
| `/core/executions/live` | Live batch list and process choices available |
| `/core/flows` | Flow entry points available |
| `/core/flows/batches/start` | Selected workflow, starting step and stock input choices ready |
| `/core/flows/create/evidence-and-prompts` | Current evidence choices and prompts available |
| `/core/flows/create/inputs` | Current inputs and inventory options displayed |
| `/core/flows/create/next-steps` | Next step choices for this workflow displayed |
| `/core/flows/create/outputs` | Current output definitions editable |
| `/core/flows/create/process-overview` | Process overview fields available |
| `/core/flows/create/start` | Flow creation choices available |
| `/core/flows/create/step-name` | Current step name editable |
| `/core/flows/create/summary` | Workflow summary populated |
| `/core/flows/create/template-catalog` | Template choices and starter packs available |
| `/core/getting-started` | Setup checklist and next action displayed |
| `/core/go-live` | Launch checklist and site choices displayed |
| `/core/integrations` | Integration status and available connection actions displayed |
| `/core/inventory/add` | Stock entry method choices available |
| `/core/inventory/add/barcode` | Site options and barcode input ready |
| `/core/inventory/add/csv` | Site options and CSV upload available |
| `/core/inventory/add/manual` | Site options and manual entry form ready |
| `/core/inventory/dispose` | Stock choices or no stock state displayed |
| `/core/inventory/dispose/confirm` | Selected disposal details and confirmation controls available |
| `/core/inventory/live` | Live stock list or empty state displayed |
| `/core/inventory/view` | Inventory results and site choices displayed |
| `/core/notifications` | Attention list or all-clear state displayed |
| `/core/people` | People and available roles displayed |
| `/core/planner` | Demand list and stock coverage displayed |
| `/core/planner/board` | Batch board, demand, capacity and material availability displayed |
| `/core/processes` | Process list or create-first-process action displayed |
| `/core/record` | Available recording options displayed |
| `/core/settings` | Account preferences and security controls loaded |
| `/core/site-transfers` | Transfer list and available transfer options displayed |
| `/core/sites` | Sites or setup action displayed |
| `/core/sourcemap` | Traceability search data and activity displayed |
| `/core/stocktake` | Current stock and stocktake list available |
| `/core/suppliers` | Suppliers and inventory associations displayed |
| `/core/tasks/configuration` | Task configuration fields populated |
| `/crm` | Sales overview and monthly performance displayed |
| `/crm/analytics` | Sales and customer analytics panels populated |
| `/crm/configuration` | Mapping choices, connection and sync settings displayed |
| `/crm/customers` | Customer results or empty state displayed |
| `/crm/customers/<contact_id>` | Customer details and available actions displayed |
| `/crm/excise` | Excise months and selected report displayed |
| `/crm/matching` | Matching queue or all-clear state displayed |
| `/crm/tasks` | Task lanes and task cards or empty board displayed |
| `/hub` | Feed and primary Hub actions displayed |
| `/hub/events` | Events or empty result displayed |
| `/hub/groups` | Groups or empty result displayed |
| `/hub/members` | Member directory or empty result displayed |
| `/hub/messages` | Conversation list or empty inbox displayed |
| `/hub/notifications` | Notifications or all-clear state displayed |
| `/hub/offers` | Offer list or empty state displayed |
| `/hub/offers/new` | Offer form and product choices available |
| `/hub/profile` | Business profile and membership controls displayed |
| `/hub/stories` | Stories or empty state displayed |
| `/invite/<token>` | Invitation response form available |
| `/landing-diagram` | Diagram content visible |
| `/portal/invite` | Portal invitation password entry available |
| `/portal/login` | Sign-in form or producer link instructions available |
| `/pricing` | Pricing options displayed |
| `/privacy` | Privacy text readable |
| `/terms` | Terms text readable |

## Main pages first

Until the UI refactor, TTU work concentrates on the landing page of each main tab. Sub-pages are measured by the full audit but not tuned yet.

| Tab | Page |
| --- | --- |
| Home | `/core/dashboard` |
| Production | `/core` |
| Compliance | `/compliant` |
| Sales | `/crm` |
| Settings | `/core/settings` |

`PAGE_LOAD_SCOPE=main` limits the audit to these five pages, for example:

```bash
env -u ENVIRONMENT -u E2E_BASE_URL PYTEST_XDIST_WORKER=ttu PAGE_LOAD_AUDIT=1 PAGE_LOAD_SCOPE=main \
  PAGE_LOAD_DATASET=10x PAGE_LOAD_SAMPLES=5 PAGE_LOAD_LABEL=ttu-main \
  uv run pytest -qs tests/e2e/test_page_load_audit.py
```

## Pages reached through separate browser journeys

The invitation journey uses the same portal form rule as a direct visit. The additional six routes use the session prepared by their respective browser tests.

| Page | First usable state |
| --- | --- |
| `/auth/google/challenge` | Second factor input or passkey action available |
| `/crm/xero/select-tenant` | Organisation choices and connect action displayed |
| `/oauth/authorize` | Consent choices and decision controls displayed |
| `/portal` | Order list or empty category displayed |
| `/portal/orders/<order_id>` | Order reference and progress displayed |
| `/core/site-transfers/<transfer_id>/docket` | Transfer header and dispatch details displayed |

## Local measurement

Use a migrated private Playwright worker database. The audit writes samples to the existing local `bize_dev` metrics tables. The larger dataset is opt-in and requires the in-process test server. Omit `PAGE_LOAD_DATASET` for the usual fixtures.

```bash
env -u ENVIRONMENT -u E2E_BASE_URL PYTEST_XDIST_WORKER=ttu PAGE_LOAD_AUDIT=1 \
  PAGE_LOAD_DATASET=10x PAGE_LOAD_SAMPLES=5 PAGE_LOAD_LABEL=ttu-baseline \
  uv run pytest -qs tests/e2e/test_page_load_audit.py
uv run python scripts/metrics_db.py page-load-runs
uv run python scripts/metrics_db.py page-load-summary RUN_ID
uv run python scripts/metrics_db.py page-load-samples RUN_ID
```

The main audit covers 94 routes. Six further routes need the state set up by the mobile, portal, site transfer and OAuth browser journeys. Run those with `PAGE_LOAD_AUDIT=1` too. Each pair uses a fresh browser context followed by a second visit with the same cache. The server and database caches may be warm for both.

The observer checks all required selectors twice across animation frames after the required same-origin responses. This gives a paint opportunity. It cannot measure physical screen presentation. `ttu_data_ms` is the elapsed time to the last required API response observed, where applicable. The difference from TTU can include other work. Network idle is used separately for resource accounting. A failed document or unexpected redirect fails the test. An observed critical HTTP error or a 15-second readiness timeout is recorded separately. Check status counts even when pytest passes. Only ready samples contribute to timings. The p75 and p95 use nearest rank, so with five observations p95 is the slowest sample.

The keypad also measures boosted navigation from the start of the HTMX request and clears the timing on history restoration. Copy the same `tests/e2e/page_readiness.js` to the local Page Health extension when updating the rules. No deployed application scripts or observability services are required.
