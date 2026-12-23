# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

Requires **uv >= 0.11.29** (matches `UV_VERSION` in `.gitlab-ci.yml`) — `uv audit`
(the CI security gate, see `uv_audit` job) doesn't exist before that version. Check
with `uv --version`; upgrade via however you installed it (`pip install --upgrade uv`,
`brew upgrade uv`, or `uv self update` for a standalone-installer uv).

```bash
# Install dependencies
uv sync --extra dev

# Run app (development)
python app/app.py
# or
uv run workflow start

# Lint & format
uv run ruff check app/
uv run ruff format app/
uv run workflow fix-all      # fix all ruff issues

# Preflight (what's actually up: env, DB, app server, herdr, tooling)
python3 scripts/preflight.py          # add --json for machine-readable

# Tests (requires test DB)
docker-compose -f docker-compose.test.yml up -d
uv run pytest tests/ -v
uv run pytest tests/test_executions.py -v   # single file

# OpenAPI document (docs/openapi.json is generated: routes + policy table + app/api/openapi/overlay/*.yaml)
uv run python scripts/check_openapi.py --write   # regenerate after adding or changing a route; CI fails if stale
# A new /api/ route needs a docstring (or an overlay summary) or tests/openapi/test_coverage.py fails.

# Pulse, the real-time service (Go, services/pulse/README.md). Go is user-local: ~/.local/go/bin
uv run workflow pulse start      # build + run next to `workflow start`; status | stop
(cd services/pulse && go vet ./... && staticcheck ./... && go test -race ./...)

# SQL profiling sweep: private DB, every page + its XHRs, the APIs, the DAG engine; writes bize_dev and
# .agents/reports/perf/sql-sweep-<date>.md (spec .agents/specs/sql-sweep.md). Slow: run it in the background.
uv run workflow perf sweep [--dataset fixture|10x] [--suite pages,api,dag] [--pgss]
# --pgss: throwaway postgres:16 with pg_stat_statements (docker), never :8401. Ends with the advisory detection
# report .agents/reports/perf/sql-detect-<date>.md (N+1 candidates, scaling, baseline deltas; spec .agents/specs/sql-detect.md)
uv run python scripts/perf_triage.py --sql --markdown   # the same detection, from bize_dev, without a sweep

# Database
uv run workflow init-db          # create schema
uv run alembic upgrade head      # run pending migrations
```

Run pytest from the host with **`ENVIRONMENT` unset**. It resolves to `local`
(`app/utils/config_loader.py:16`), and `local.ini` points at the test database on
`localhost:8401` — the same one `docker-compose.test.yml` starts. Setting
`ENVIRONMENT=test` from a host shell **hangs**: `test.ini` targets
`host.docker.internal`, which only resolves for the test app running inside Docker.

The suite is about 2,400 tests (2026-09-25: `2384 passed, 5 skipped, 7 failed` with
`uv run workflow start` up and Playwright's Chromium installed). With no dev server, the
live-server suites (`pytest.mark.live_server`) and the e2e tests auto-skip with a reason
instead. The 7 failures on plain `main` that day were all known and environmental — five
e2e tests (`tests/e2e/…`, not run by CI's relevant-test selection), the NP3 replay test
(collides with the real Whistlebird tenant in the shared local DB), and `test_ac9` (an
untracked `app/features/dilution_calculator/` left in one checkout). Don't pin an exact
count here again; it rots. See the **suite-warden** skill.

The test PostgreSQL instance runs on port 8401 (`workflow-engine-test` DB, user `workflow_rw`).
`docker-compose.test.yml` sets the password `secret`, but Postgres only applies that when the
volume is first created — an existing volume keeps whatever it was initialised with. The app
doesn't need it spelled out: it loads DB credentials from KeePassXC locally, or from
`POSTGRES_PASSWORD` / `POSTGRES_PASSWORD_TEST` (`app/utils/config_loader.py:213`). For
`psql`, use `PGPASSWORD="$POSTGRES_PASSWORD_TEST"`.

## Rules of the house

These three files are the operating contract. Read the relevant one before acting; don't
restate them here:

- `.agents/autonomy.md` — the MR is the gate. Run to a pushed, verified MR without
  asking. **Never** touch a production DB, merge/approve an MR, push to `main`, deploy, send
  external comms, print secrets, or weaken a gate (delete/loosen a test, suppress a rule)
  to get green.
- `.agents/conventions.md` — code patterns, with file:line evidence. Read it before writing
  feature code. Core now composes feature routes in `backend.py`. Test fixtures live in
  `tests/conftest.py` and `tests/factories.py`.
- `.agents/verification-chain.md` — how every code change is verified, and by which engine.

Use `.gitlab/merge_request_templates/Default.md` for every MR, including CLI submissions.
Only UI/UX changes and significant core logic changes (financial calculations, business
rules, regulatory interpretation, access or feature removal) need Johnny's approval.
Lead those MRs with **FOUNDER REVIEW REQUIRED** and a short plain-English summary
of what changes for users or numbers, why, the risk and your recommendation.
For non-UI work write "No UI change" and point to tests. Claude reviews Codex's code
and Codex reviews Claude's. After review, green CI and any required approval, only
Sauron merges. Follow `.agents/autonomy.md`.

Code rules that are easy to break:

- New feature code goes in `app/features/<slug>/{routes,services,repositories,models,frontend}/`.
  **Never add to `app/core/backend/backend.py`**: the `backend_size` CI job fails any MR
  that grows it. Inventory, Process Design, Execution and Traceability compose existing
  `core.*` routes from their feature packages. Keep route IDs stable and import public
  dependencies across features. Use page head blocks for page-owned styles so both
  direct visits and boosted navigation load them.
- Repository methods take `org_id` explicitly and filter inline. There is no shared
  scoping helper. New code reads `g.current_org_id` (a UUID), not `g.org_id` (a str).
  `@requires_org_scope` guards only `org_routes.py`; the tenant middleware does the real
  scoping.
- `inventory_items.quantity` writes go through `app/core/domain/inventory_quantity_guard.py`
  with a reason. No external I/O, HTTP or publishing inside that transaction. Do side
  effects after commit.

## Tracking lives on the WB board, not in md files

Founder rule, 2026-12-21. Markdown in this repo holds **context the code needs**: how
something works, conventions, architecture, runbooks, and specs that a reader of the code
relies on. It does **not** hold tracking or planning about working on the code. That lives
on the WB board (Postgres `bize_dev`, schema `work`, CLI `wb`; protocol in
`~/.local/share/bize-collab/PROTOCOL.md`):

| What | Where |
|---|---|
| Tasks, bugs, follow-ups, todos | `work.tasks` (`wb show`, `wb set`, `wb log`) |
| Briefs, plans, specs for work in progress | `work.doc_sections` (`wb doc <task> [section]`) |
| Readiness and quality assessments, scores | `work.assessments` and `work.assessment_items` |
| Review findings and decisions | MR threads, plus `wb log <task> <agent> finding\|decision` |
| Performance results | the metrics tables (`scripts/metrics_db.py`) |
| Things parked for later | `work.review_later` |

- Don't add new tracking md files (reports, checklists, status logs, assessment write-ups,
  sweep results) under `.agents/` or `docs/`, and don't add progress sections to docs.
- The md trackers still to move (`.agents/reports/`) are moving onto the board (task
  `TRACKING-TO-BOARD`). Until each one moves, keep it accurate when your MR delivers an
  item, but put anything new on the board.
- A skill or script that writes a tracking md file is out of date: point it at the board.

## Working alongside other agents

Several Claude and Codex sessions work this repo at once, each in its own worktree, and
they share one test DB and one git stash list. Most past breakage came from that:

- **Compare against `origin/main`, never local `main`.** Local `main` can be dozens of
  commits behind. `git fetch origin main && git rev-list --count origin/main..HEAD`.
- **Never `git stash pop`.** To run a test against old code, swap the files in with
  `git checkout origin/main -- <paths>`, then restore with `git checkout HEAD -- <paths>`.
- **Never `git checkout -f -B <branch>`** on a branch name another worktree may have
  checked out (`git worktree list`). Work detached and `git push origin HEAD:<branch>`.
- **Before you claim a plan item**, search open *and recently merged* MRs for its ID
  (`glab mr list --merged`). Main's checkboxes lag behind the merge queue.
- **Run long waits in the background**: the full suite and pipeline polling. A blocked
  pane stalls the other agents. Exception: in headless `claude -p` runs, keep the turn
  alive with a Monitor, or the process exits before you push.

## Tests and CI: traps

- **Main is red, or a security advisory fails `uv_audit` on main: the repair goes first**
  (`docs/main-repair.md`). Label its MR `fixes-main` when you create it, so it gets its own CI queue, and
  merge it with a `Repairs-Main: !<mr>` line in the merge commit. Everyone else then carries on without
  waiting for main's full suite, and MRs that failed only on `main_green` are rerun automatically. If you
  aren't the one repairing main, leave your MR alone.
- Run pytest as `env -u ENVIRONMENT uv run pytest ...`. An *empty* `ENVIRONMENT=` breaks
  config loading. A fresh worktree needs `uv sync --extra dev` first. Without it,
  conftest fails on `import factory` and `uv run ruff` picks up a stale system ruff (CI
  uses 0.14.7; to be safe, run `uv run --extra dev ruff`).
- **A branch with a migration gets a private DB. Never migrate the shared :8401 DB**
  (that broke main's deploy on 2026-10-27). `config_loader` appends `_$PYTEST_XDIST_WORKER`
  to the DB name, so: create `workflow-engine-test_<x>`, then
  `PYTEST_XDIST_WORKER=<x> env -u ENVIRONMENT uv run alembic upgrade head` and run pytest
  with the same prefix. Drop that DB once the branch merges.
- The shared test DB holds leaked rows. Before you blame your diff for a red test, run the
  same test on a clean `origin/main`. Known cases: ~39 planning tests (a leftover
  `planning_workflow_settings` row), `tests/test_tenant_filter.py` run alone (fails on
  leaked `test-user-N` emails, passes in the full suite), and the flaky
  `test_changes_feed.py::test_head_query_uses_the_partial_index` (retry the job). Don't
  delete rows you didn't create.
- CI runs in UTC and prod runs in NZ time. Also run date/time-sensitive tests with `TZ=UTC`.
- A fix needs proof: the regression test fails on the old code and passes on the new.
- **A branch push only runs GitLab's `semgrep-sast`** (green in ~50s, proves nothing). The
  real jobs run on the `merge_request_event` pipeline once the MR exists. Read that one:
  `glab api "projects/:id/merge_requests/<N>/pipelines"`.
- `glab mr create --description-file /tmp/...` fails because glab can't see `/tmp`. Use
  `--description "$(cat file)"`, then read the stored body back. Success output doesn't
  prove the body landed.

## Architecture

**Workflow Engine** is a multi-tenant manufacturing/inventory SPA. Tenants are isolated by `org_id` on every database table. Configuration is environment-specific `.ini` files in `app/config/`, selected by the `ENVIRONMENT` env var (`local`, `test`, `production`).

### Request lifecycle

```
HTTP Request
  → Middleware (HTTPS enforce, session security, tenant context → g.current_org_id)
  → @requires_auth → validates session, populates g.current_user
  → @requires_org_scope → validates org membership
  → Route handler → Repository → SQLAlchemy ORM → PostgreSQL
  → Response (JSON API or HTML, with CSP/HSTS headers)
```

### Blueprint structure

- `auth_routes` – `/auth/*` login, 2FA, signup
- `org_routes` – `/org/*` organisation management
- `core_bp` – `/api/core/*` and `/core/*` — processes, executions, inventory (always active)
- `crm_bp` – `/crm/*` — customer management, Xero invoicing (feature flag: `crm_enabled`)
- `compliant` – `/compliant/*`, `/api/compliant/*` — compliance modules, NZ Alcohol first (feature flag: `compliant_enabled`, plus a per-org subscription)
- `operational_cases` – `/core/cases/*`, `/api/core/cases/*` — operational cases (always mounted; access gated per org)
- `process_templates` – industry workflow template catalogue (always mounted; exposure gated per org)
- `oauth` / `mcp` – `/oauth/*`, `/.well-known/oauth-authorization-server` and `/api/core/mcp/*`: the OAuth server that lets
  an AI assistant sign in on a person's normal login, plus the org's switch, roles and connected apps
  (`app/features/mcp_oauth/`, always mounted; each org is off until an admin turns it on —
  `uv run workflow mcp enable --org-id <id> --roles admin,member` until the Settings page lands).
  A request may carry `Authorization: Bearer bza_…` instead of a session: `tenant_context` resolves it, and
  `access_policy.token_access` limits it to GET/HEAD on routes whose OpenAPI operation is marked
  `x-bize.mcp: true` in `app/api/openapi/overlay/` and whose rule names a view permission
  (`READ_PERMISSIONS`); a route with no overlay entry is out of scope. Spec `.agents/specs/public-mcp.md`.
  The assistant-facing server is a separate package, `bize_mcp/` (three tools: `discover`, `docs`, `execute`; its
  SDK is the optional `mcp` extra: `uv sync --extra dev --extra mcp`), documented in `docs/public-mcp-server.md`.

The app lives under `/core/*`. The legacy `/workflow-engine/settings` URL redirects to `/core/settings`. Lineage tracing is `/api/core/inventory/trace/*` and `/api/core/sourcemap/*`.

### Key subsystems

**Execution & DAG**: Processes are defined as DAGs of steps. `app/features/traceability/dagtraversal.py` walks them. `ApiIdempotencyKey` prevents duplicate operations. Lineage is recorded on the inventory side — `InventoryItem.source_execution_id` / `source_execution_step_id` — not in a separate table (the legacy `workflow_execution_lineage` in `app/initialize.py` has no model and no writer).

**Inventory**: Quantity writes require an `InventoryQuantityWriteReason` enum value (guards against untracked mutations). Unit conversion utilities live in `app/core/utils/`. Wastage is tracked in a separate table with batch-based entry hashing for idempotency.

**Security**: Session-based auth + TOTP 2FA (pyotp). CSRF via Flask-WTF — SPAs send `X-CSRFToken` header. Rate limiting via Flask-Limiter is per-route with no app-wide default (the `limiter` in `app/api/routes/auth_routes.py`): only `/auth/login`, `/auth/signup`, `/auth/accept-invite`, `/auth/verify-2fa`, the contract-manufacturing portal's sign-in, accept, logout and staff-invite routes, and the public `/telemetry*` ingest routes carry a limit. `/auth/verify-2fa` is keyed on the pending account (the IP only when no 2FA login is pending), and five wrong codes also end the pending session (F6 in `.agents/reports/auth/security-audit.md`, patched 2026-09-25, pinned by `tests/test_admin_2fa_policy.py`). Passwords hashed with bcrypt. The session is a signed cookie, so logout also records the session's
`sid` in `revoked_sessions` and `tenant_context` refuses it: clearing the cookie alone left every earlier copy valid.
Once that commits it sends Pulse a `disconnect` for that user in that org (best effort: a failure is
logged, the logout stands), so an open real-time stream is cut too (it holds a ticket, not the cookie,
and would otherwise run on for up to 15 minutes); for a ticket's lifetime Pulse also refuses a ticket
minted before the cut.
A session with no `sid` (one from before this) ends too, so a hand-built test session needs one
(`app/features/session_revocation/`, `tests/test_logout_revokes_session.py`).
The staff admin site (`app/admin_site/`, its own `bize_admin_session` cookie) does the same with
`revoked_admin_sessions` (staff belong to no org), checked in `require_admin`; every way an admin
session ends, a new sign-in included, records it (`tests/test_admin_sign_out_revokes_session.py`).

**Database sessions**: Scoped per request; cleaned up in `teardown_appcontext`. All queries are multi-tenant filtered by `org_id`.

**Secrets**: Local dev uses KeePassXC CLI (`scripts/local_secrets.py`). CI/CD uses env vars (`POSTGRES_USER`, `POSTGRES_PASSWORD`). Xero tokens and 2FA backup codes at rest are sealed with `XERO_TOKEN_ENCRYPTION_KEY` and `BACKUP_CODE_ENCRYPTION_KEY`: the environment, else (local and test, which share one database) the KeePassXC `_TEST` entries (`scripts/test_secrets.py`). There is no built-in fallback; pytest and CI use throwaway keys. Change a key with `workflow rotate-encryption-keys` (`app/core/security/key_rotation.py`).

### Frontend

The name is always written **biz-e**, lower case, even at the start of a sentence or heading (founder, 2026-12-23).

Vanilla JS SPA — no React/Vue. HTML templates live alongside their feature blueprints (`app/core/frontend/`, `app/features/*/frontend/`). Shared JS/CSS is in `app/ui/shared/`.

Settled UI decisions: the sidebar tabs are **Home / Production / Compliance / Sales / Hub / Settings**
(Hub, the cross-business Producer Hub, shows only for entitled orgs with its rollout switch on; it alone
uses the Hub-scoped glass look in `app/features/hub/frontend/static/hub-glass.css`).
"Core" and "Compliant" are plan names for pricing, never tab labels. The left rail
collapses to 80px.

Use `golive-ux` for WB GL-UX rollout work. Its exemplar gate does not block
small UI bug fixes or copy fixes outside the rollout.

### Any UI or UX change: look at it in a real browser, then iterate

This applies to every change a user can see: templates, CSS, frontend JS, copy, layout,
empty and error states, and any route whose response a page renders. Passing unit tests
and a clean diff don't show that a page works or looks right. Only a browser does.
**Never call UI work done without having looked at screenshots of it.**

1. **Seed, then shoot.** Use the Playwright harness `scripts/ui_shots.py`, which boots
   this checkout's code and signs in through the real login form:
   ```bash
   export UI_SHOTS_HOME=~/.cache/workflow-engine-ui-shots/<page>   # per worktree
   env -u ENVIRONMENT uv run python scripts/ui_shots.py seed stock lineage   # kinds: SEED_KINDS in the script
   env -u ENVIRONMENT uv run python scripts/ui_shots.py shoot OUT --scenarios FILE
   ```
   Scenarios are Python functions taking `(page, out)`. Copy the shape of
   `.claude/skills/page-design/scenarios.example.py`. `shoot` exits 1 if any page logs a
   console error; treat that as a failure, never as noise.
2. **Read every screenshot** with the Read tool, then fix what's wrong. Typical problems:
   overlap, clipping, cramped spacing, misalignment, unclear hierarchy, raw IDs, broken
   empty states. Re-shoot and repeat until nothing is left to fix. A single pass is not
   enough.
3. **Design and shoot every change at three layouts: desktop, laptop and mobile.** A
   change isn't done until it works at all three:

   | Layout  | Viewport | In `ui_shots.py` |
   |---------|----------|------------------|
   | Desktop | 1440×900 | `DESKTOP`        |
   | Laptop  | 1280×800 | `LAPTOP`         |
   | Mobile  | 390×844  | `PHONE`          |

   **On mobile, the page must never scroll sideways.** Wide content reflows, stacks or
   becomes cards; only a deliberately scrollable inner region, such as a wide data table,
   may scroll horizontally. `shot()` enforces this: at any width ≤ 480px it fails the
   scenario when the page scrolls sideways, and names the widest elements that stick out.
   The screenshot is saved first, so you can see the overflow. Never dismiss that failure;
   fix the layout.
4. **Cover the states that break.** At each layout, shoot each of these:
   - an empty list and a populated one
   - an error state
   - a long text value
   - the sidebar expanded and collapsed (desktop and laptop)
   - light and dark themes. For dark, set `localStorage.setItem('spa-theme','dark')` and
     reload; `theme()` doesn't survive a reload.

   Judge fixed chrome from viewport shots, not full-page captures.
5. **Prove the behaviour with a Playwright test.** If a change alters what a user can do,
   add or update a test in `tests/e2e/` (see the `e2e-playwright` skill). It must fail on
   the old code and pass on the new. CI runs only the e2e files your diff touches, so run
   it locally and say so in the MR.
6. **For UI/UX MRs**, use `scripts/ui_shots.py upload --pairs` per page or flow.
   Supply before then after for mobile, laptop and desktop (six viewport PNGs at
   CSS pixel scale). Paste the table in the MR and verify the uploads. Include all
   three styles when exploring alternatives.
7. **Purge afterwards** with `ui_shots.py purge` against your isolated test database.
   The seeded org breaks tests that count rows unscoped. Remove only your fixtures.

The founder's bar is "Room to breathe, simple, polished, almost too easy".
Outside GL-UX, use `page-design` for new pages and redesigns. It builds three styles,
with Style 1 matching Home’s board layout. For a small tweak,
follow steps 1–7 directly.

### System-finding module boundary

Product modules own the system-finding content and actions they expose to Core. They emit the generic `CheckResult.data["system_finding"]` and `CheckResult.data["system_alerts"]` contract; Core only renders that contract and must not branch on a product/module check ID. Read `docs/system-findings-module-contract.md` before adding or changing module alerts.

### Testing

Tests use a real PostgreSQL instance (not mocks). The test suite covers execution workflows, DAG traversal, business logic, login/2FA flows, and multi-tenant API isolation. See `tests/TEST_DOCUMENTATION.md` for details.

### Product plan

The product roadmap is on the board, with stable item IDs (e.g. `1.3`, `4.7c`):
`docs/source-to-sale-plan.md` says how to read it and holds the decisions already made.
Before starting product work, check whether an item covers the change. When an MR delivers
one, update its task and its row in assessment `S2S-2026-09-25`, not a file. Don't reopen
the "Decisions already made" without the founder.

## Observability

Structured logging (`structlog`, JSON), OpenTelemetry traces/metrics, and privacy-masked
browser RUM (pageviews, dwell, clicks, web-vitals, session replay) are wired into the app
factory and config-driven per environment (`app/config/*.ini`, `[observability]` section).
Same-origin `/telemetry` routes proxy only the specific SDK endpoints needed to Faro and
PostHog — nothing talks to a third-party collector directly.

A full local stack — Grafana LGTM (Loki/Tempo/Mimir/Pyroscope) + Alloy, and self-hosted
PostHog (event capture, session replay, feature flags) — runs via Docker Compose and a CLI:

```bash
uv run workflow observability secrets  # verify required KeePassXC entries exist
uv run workflow observability start    # start the full stack
uv run workflow observability status
uv run workflow observability stop     # stop containers, retain data
```

Stack secrets (PostHog secret key, encryption salt, Grafana admin password) live in
KeePassXC, not plaintext env files — `observability secrets` will tell you what's missing.
Full details, ports, and RUM config reference: `docs/observability-local-dev.md`.

## Founder operating workspace (`.claude/agents/`)

`.claude/agents/` is a separate, unrelated workspace for running the founder's two
businesses (Whistlebird, biz-e) — project plans, marketing, sales, compliance — not part
of this codebase's engineering surface. Its skills are registered as project-level Claude
Code skills via symlinks in `.claude/skills/` (e.g. `/sales-manager`, `/business-operator`)
so they're invocable from any session in this repo. See `.claude/agents/README.md` for
the full skill roster and `.claude/agents/AGENTS.md` for how those skills should behave.
`.claude/skills/{html,js,python}-review` are this codebase's own review skills and are
unrelated to that workspace. Not sure which of the 38+ registered skills (engineering or
business) fits an ask? `/entrypoint` routes across both.
