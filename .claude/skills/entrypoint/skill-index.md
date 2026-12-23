# Skill Index (cached)

Cached, categorized roster of every registered skill in `.claude/skills/`. This file is
**generated and maintained by the entrypoint skill** — it re-syncs it against the live
directory on every run (see SKILL.md, Step 0). Hand-edits are fine but will be preserved
only if the skill still exists; rows for deleted skills get pruned, new skills get added.

last_synced: 2026-12-22
skill_count: 59

## Wiring

Existence is not reachability. This index proves a skill *exists*; it cannot prove
anything *routes* to it — and a skill nothing routes to never fires, silently.
`scripts/skill_graph.py` is the check for that, run by entrypoint's Step 0 tier 4:

```bash
python3 scripts/skill_graph.py --check          # orphans / unindexed / stale roots
python3 scripts/skill_graph.py --skill <name>   # who calls it, what it calls
```

The graph is derived live from the SKILL.md files, so it never goes stale — the only
curated part is the `ROOTS` list in that script (skills legitimately invoked by a human
or a schedule rather than by another skill). Orphan fixes belong to `skill-smith`.

## Roster fingerprint

Sorted output of `ls -1 .claude/skills/`. If the live listing differs from this block,
the index is stale — re-sync before routing.

Scan scope (see SKILL.md Step 0 for the full procedure): `.claude/skills/` is the
registered roster this fingerprint tracks; `.claude/agents/skills/` is the founder-ops
source — entries there without a symlink in `.claude/skills/` get symlinked in during
sync; stray SKILL.md files elsewhere under `.claude/` are reported to the user, never
auto-registered. `.claude/takeaway/` (export copies, including the Codex-side breaker
skill) is always excluded.

```
bize-product-manager
business-operator
calendar-planner
call-list-builder
ci-gate
community-triage
competitor-watch
code-scout
compliance-project-assistant
content-producer
crm-updater
cto-software-architect
customer-success-onboarding
dependency-update
deploy-runner
discovery-synthesis
distillery-strategy-advisor
docs-truth
e2e-playwright
entrypoint
finance-advisor
findings-sweep
fix-bug
golive-ux
herdr-multi-agent-collab
html-review
js-review
lean-change
licence-study-coach
market-research
marketing-director
merge-request
migration-safety
mr-conflict-resolver
new-feature
observability
outbound-sales
page-design
perf-guardrails
preflight
prod-sentinel
project-manager
python-review
release-manager
repo-conventions
review-feature
sales-manager
sales-watches
security-audit
session-sweep
skill-smith
slack-watcher
spec-critic
spec-first
suite-warden
test-author
test-evaluator
test-fixtures
worktree-sweep
```

## Categories

### 1. Code — front doors (pick exactly one; it chains the specialists itself)

| Ask sounds like | Skill |
|---|---|
| "Build/add a new feature, endpoint, page, capability" | `new-feature` |
| "Review/audit/harden an existing feature", "is X solid", "check X before launch" | `review-feature` |
| "This is broken", a bug report, stack trace, request_id, regression | `fix-bug` |
| Any of the three above, unnamed, while `.agents/workflow-mode.json` is `lean` | `lean-change` (tiered: one implementer, one consolidated review) |
| WB GL-UX-*, "go-live UX", "apply the exemplar to this page" | `golive-ux` for the approved rollout. Use `page-design` for ordinary design work and alternatives. |
| "Make this page cleaner / slick", "redesign <page>", "this page is cluttered", "UX pass on <page>" | `page-design` (research, plan, screenshot loop; also chained by `new-feature` / `review-feature` when a page is built or reshaped) |
| A CVE/uv-audit finding, "bump this dependency" | `dependency-update` |
| "Deploy this", "ship to prod/test", "roll this back" | `deploy-runner` (technical) → hands off to `release-manager` |
| Already built + verified, needs the MR opened/pushed/watched | `merge-request` (front doors call this themselves) |

### 2. Code — specialists (normally chained by a front door; direct only for a narrow standalone ask)

| Ask sounds like | Skill |
|---|---|
| "Is my environment set up", "why won't the tests even start", unexplained connection errors | `preflight` |
| "What's the convention for X here" | `repo-conventions` |
| Need seeded test data / org+user fixtures | `test-fixtures` |
| "Write tests for X", "update the tests after this change", "is <flow> covered" | `test-author` |
| "Are these tests real", "did the test actually test anything", "check these tests aren't gamed" | `test-evaluator` |
| Set up/modify CI, `.gitlab-ci.yml`, pre-commit, protected branches | `ci-gate` |
| Security review, semgrep/gitleaks/uv-audit, tenant isolation, scheduled security sweep | `security-audit` |
| Browser/E2E tests, Playwright, "does the app actually work" | `e2e-playwright` |
| "The app is slow", "this page is slow", LCP, load times, perf budgets, N+1 triage | `perf-guardrails` |
| Migration reversibility, schema change safety | `migration-safety` |
| Logging, monitoring, "why did this fail in prod" | `observability` |
| Turn a feature request into a written spec | `spec-first` |
| Grade a spec for ambiguity before build, "poke holes in this spec", "is this spec ready" | `spec-critic` |
| "Are these failures real", flaky test, a test needing a live server, suite health | `suite-warden` |
| Merged-MR worktrees piling up, "clean up my worktrees", "what worktrees can I remove" | `worktree-sweep` |

### 2b. Code — autonomous watchers (built for `/schedule`; run unattended, MR is the gate)

| Ask sounds like | Skill |
|---|---|
| "Anything broken in prod", scheduled error sweep, post-deploy watch | `prod-sentinel` |
| A request arriving as a top-level `@claude` mention in Slack, triaged to `fix-bug`/`new-feature` | `slack-watcher` (driven by `scripts/slack_watch.py`, not invoked by hand) |
| An open MR GitLab reports as conflicted; "resolve the conflicts on MR !N" | `mr-conflict-resolver` (driven by `scripts/mr_conflict_watch.py`, not invoked by hand) |
| "Work the board findings", "fix what the scout found", scheduled fixing of `SCOUT-` tasks on the WB board | `findings-sweep` (driven by `scripts/findings_sweep_run.py` on a daily timer, 09:15) |
| "Scout for problems", "look for new bugs in <area>", scheduled search for new security, bug, UX and performance problems | `code-scout` (driven by `scripts/code_scout_run.py` on a daily timer, 08:15; files at most three WB tasks) |
| Weekly security sweep that remediates, not just reports | `security-audit` (§6) |
| Scheduled suite-health check | `suite-warden` |
| Scheduled core-flow coverage sweep, filling test gaps | `test-author` |
| Scheduled perf sweep: measure budgets, triage, remediate top item | `perf-guardrails` |
| Docs/commands drifted from reality, "the docs say X but Y happens" | `docs-truth` |
| Skill rot audit, "create a skill for X" | `skill-smith` |
| "Sweep my sessions", "what are we wasting tokens on", "make the skills better from what actually happened" | `session-sweep` (driven by `scripts/session_sweep_watch.py`, weekly) |
| Daily unattended worktree-cleanup detection (notifies only, never deletes) | `worktree-sweep` (driven by `scripts/worktree_sweep_watch.py`, daily) |

### 3. Code — ad hoc file review (single-file lint pass, outside any chain)

| Target | Skill |
|---|---|
| A Jinja2 template | `html-review` |
| A JS/TS file or script block | `js-review` |
| A Python module | `python-review` |

### 4. Multi-agent orchestration (Herdr)

| Ask sounds like | Skill |
|---|---|
| Cross-pane Claude↔Codex handoff, adversarial review, "hand this to Codex", Architect/Breaker | `herdr-multi-agent-collab` |

Only meaningful when `HERDR_ENV=1`. When routing code front doors inside Herdr, this
skill is the verification transport, not a destination on its own — see SKILL.md Step 3.

### 5. Business — cross-business operations (Whistlebird + biz-e)

Front door for "what should I work on" / weekly review / overwhelm: **`business-operator`**.

| Ask sounds like | Skill |
|---|---|
| New project, milestones, next actions | `project-manager` |
| "Plan my week", tonight's next action | `calendar-planner` |
| Margins, MRR, cashflow, runway, time/$ decisions | `finance-advisor` |

### 6. Business — demand & revenue

| Ask sounds like | Skill |
|---|---|
| Positioning, campaign, content calendar | `marketing-director` |
| Turn a brief into finished posts/copy/newsletter | `content-producer` |
| Pipeline review, follow-ups, outreach, objections | `sales-manager` |
| "Check my email", inbox triage (Gmail, drafts only) | `sales-watches` |
| Cold first-touch drafts from a contact list | `outbound-sales` |
| Build a cold-call list of stores/bars for a region | `call-list-builder` |
| Log a sales action, flag a stale lead | `crm-updater` |
| Daily subreddit/community scan for biz-e angles | `community-triage` |
| Debrief a demo/discovery call transcript | `discovery-synthesis` |
| Weekly competitor pricing/changelog/review check | `competitor-watch` |
| "Research this market", size TAM/SAM, find buyers or channels, monthly market pulse | `market-research` (sourced baseline/repeat pulse; for Whistlebird launch decisions use `distillery-strategy-advisor`, for biz-e roadmap decisions use `bize-product-manager`) |

### 7. Whistlebird-specific

| Ask sounds like | Skill |
|---|---|
| "Should we launch X", awards, retail, events strategy | `distillery-strategy-advisor` |
| Licence/label project tracking (not legal advice) | `compliance-project-assistant` |
| "Quiz me", mock interview for the duty manager's cert | `licence-study-coach` |

### 8. biz-e-specific

| Ask sounds like | Skill |
|---|---|
| Roadmap, PRDs, "should we build this", prioritisation | `bize-product-manager` |
| Architecture review, ADRs, before a build starts | `cto-software-architect` |
| Pre-release checklist, changelog, GTM handoff | `release-manager` |
| Onboarding, demo scripts, support drafts | `customer-success-onboarding` |

### 9. Meta

| Skill | Role |
|---|---|
| `entrypoint` | This router itself — never route to it. |
| `skill-smith` | Creates/audits the skills themselves (also listed in 2b). |

## Autonomy

Engineering skills run unattended under `.agents/autonomy.md`: the MR is the human gate,
no skill touches a production database, and none merges or deploys. Interactive steps have
defined unattended substitutes (see that file's table) — a scheduled run never blocks on a
question. The founder-ops pack keeps its own rules (drafts only, never send/post).

## Outside this index

Harness-provided skills (`code-review`, `verify`, `run`, `loop`, `schedule`,
`update-config`, `keybindings-help`, `claude-api`, plugin skills, …) are not files in
`.claude/skills/` and are not tracked here. If an ask is about the Claude Code harness
itself (config, keybindings, scheduling, code review of a diff), name the harness skill
directly rather than forcing a match from this index.
