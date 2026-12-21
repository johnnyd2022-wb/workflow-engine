# The verification chain

The single execution contract shared by every code front door — **new-feature**,
**fix-bug**, **review-feature**, and anything `/entrypoint` routes to code work. Each front
door owns *what* it builds; this file owns *how* the work gets verified, on which engine,
and what may block a ship.

The rule that makes it worth having: **a code change is a code change**. A bug fix that
skips the tenant-isolation audit because it "felt small" ships the same class of defect a
feature would have been stopped for. Front doors differ in step 1-2 and nowhere else.

## 1. Execution mode

`preflight` decides this once and every front door reads it — never re-probe:

| `verification_mode` | How stages run |
|---|---|
| `herdr-tabs` (preferred) | One labelled Herdr tab per stage via `scripts/agent_launch.py`, each on its own engine/model/effort |
| `herdr-adversarial` | Single Codex partner pane runs stages per herdr-multi-agent-collab Workflow A |
| `subagents` | In-process subagents, all inheriting the orchestrator's model |

`grader_engine` tells you whether graders get an independent engine (`codex`) or fall back
to `claude`. On a fallback, say so in the MR description: the review happened, but not with
independent eyes.

**The chain, its order, and its verdicts are identical in all three modes.** Only execution
differs. A skill that behaves differently by mode is a bug in that skill.

## 2. Model routing

`.agents/model-routing.json` is the single source of truth; `scripts/agent_launch.py` turns
it into flags so a skill cannot drift from it. Never pick a model inline.

```bash
python scripts/agent_launch.py plan                     # the live table
python scripts/agent_launch.py launch <stage> --scope <slug> --prompt-file <path>
python scripts/agent_launch.py wait <pane_id> --timeout 900000
```

The shape, and why:

- **Opus 5 appears exactly once** — spec authoring. An ambiguous spec is the most expensive
  error in the system because every downstream gate can pass while the result is wrong.
- **Sonnet 5 runs the build and every verify stage.** These are tool-driven: semgrep finds
  the vulns, `test_perf_budgets.py` measures the budgets, pytest runs the tests. The agent
  orchestrates tools and grades output against a written rubric.
- **Codex runs every grader** — `spec-critic`, `test-evaluator`, `build-review`,
  `security-tenant-audit`. Fresh eyes, and on dual $20 plans, a separate quota pool.
- **Effort is the second dial.** Stepping `xhigh` → `medium` often saves more than changing
  model, at less capability cost on rubric-following work. `gpt-5.6-sol` defaults to `low`,
  so an unset effort ships a shallow review that still looks like a review.

## 3. Graders are read-only

Every grader carries `access: read`. `agent_launch.py --check` **fails** if a grader is ever
given write access, and CI runs that check.

This is the fresh-eyes principle: a grader must not edit the code or tests it judges.
Findings come back to the orchestrator to fix. A grader that could "just fix it" is how a
weakened test gets written by the agent that was supposed to catch weakened tests.

**How strongly that is enforced depends on the mode — know which one you are in:**

| Mode | What stops a grader writing |
|---|---|
| `herdr-tabs`, Codex stage | Nothing mechanical. Codex runs with `--yolo` (the founder's rule for every Codex agent) |
| `herdr-tabs`, Claude stage | `--permission-mode auto` **plus** `--disallowed-tools Edit Write NotebookEdit`. `auto` alone auto-*approves* — it is not read-only. The denylist withholds the edit tools, but graders keep Bash (they run semgrep, pytest, git), so a stage that shells out can still write |
| `herdr-adversarial` | Nothing mechanical. The Breaker pane is a plain interactive `codex`, launched without a sandbox flag |
| `subagents` | Nothing mechanical. In-process subagents inherit the orchestrator's permissions — `access` is not consulted at all on this path |

The orchestrator must include the read-only prompt from §5 and keep writers out
of the worktree throughout grading (§6). For each grader, follow these steps.

1. Before launch, record `git rev-parse HEAD` and a manifest outside the worktree.
   Include the union of tracked and untracked paths from
   `git ls-files -z --cached --others --exclude-standard` and any ignored or external
   inputs in scope. Record each path, type, mode and digest of the actual file bytes
   (link target for symlinks). Mark missing tracked files explicitly.
2. After the grader finishes, before writing its report, regenerate the manifest
   from a fresh path listing and compare both HEAD and the complete manifest.
   A status letter alone cannot detect another edit to a modified file.
3. If either snapshot failed or anything differs, discard the verdict. Investigate
   the changes, preserve builder work and rerun from a verified baseline.

## 4. Blocking vs advisory

`blocking: true` stages hold the chain — the verdict must be green before the next stage.
`blocking: false` stages log findings, let the chain continue, and surface what they found
in the MR description.

Only `build-review` is advisory, deliberately: a Codex quota exhaustion must not strand an
unattended overnight run, and its findings still reach the human at the MR gate.

## 5. Stage prompt

Whatever the mode, each stage gets this and nothing else — the spec and the skill, not the
orchestrator's reasoning or excuses:

```
Read and follow the skill at: <absolute path to SKILL.md>
Scope: <slug>
Spec: .agents/specs/<slug>.md          (or: the repro test, for a fix)
Branch: <branch>
Preflight: <the decisions block>
Task: <one line>
```

Append exactly one of the following blocks according to the stage's access.

**For every `access: read` stage in every mode**

```
You are read-only. Do not create, edit or delete files anywhere, including
graded inputs in any directory. Do not stage or commit changes. These rules
override any skill instructions to patch files or write a report to disk.
Return the complete report only in your final message. Include file:line for
findings and leave fixes to the orchestrator. End with exactly one line:
VERDICT: clean | findings-open
```

**For `access: write` stages**

```
Write your report to .agents/reports/<slug>/<stage>.md and end your reply with
exactly one line: VERDICT: clean | patched | findings-open
```

After §3 passes, the orchestrator saves the read-only grader's complete final
message verbatim to `.agents/reports/<slug>/<stage>.md`. If the final message is
incomplete, rerun the stage. Read the saved report for each stage.

## 6. Concurrency

Run stages serially in a shared worktree. Finish `security-audit`, verify its
inputs and save its report before starting `e2e-playwright`. Every writer runs
alone, including the orchestrator when saving reports or applying fixes.

Only read-only groups explicitly listed in `.agents/model-routing.json` under
`concurrency.parallel_groups` may overlap. The list is currently empty.
`agent_launch.py --check` rejects any group containing a writer. For a declared
group, wait for all readers and verify all snapshots before saving any reports.
A mismatch invalidates the whole group's verdicts.

## 7. Circuit breaker

A finding that survives **two full patch rounds** stops the chain. Write what was tried and
the best two or three hypotheses, then do both: push a `Draft:` MR via merge-request with
the impasse and the failing stage's report linked, and fire a `PushNotification`. A third
round on the same wall usually means the spec or the design is wrong, which is a human
decision (`.agents/autonomy.md` → Escalation).

## 8. Record the run

Append one metrics row per stage that ran, so the scorecard can see the chain's shape:

```bash
python scripts/skill_metrics.py record --skill <stage> --run-type chained \
    --scope <slug> --verdict <clean|patched|findings-open> --findings <n> --ref <branch>
```

The MR's eventual merge/close is recorded later by `skill_metrics.py sweep`, not now.
