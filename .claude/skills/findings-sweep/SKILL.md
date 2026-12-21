---
name: findings-sweep
description: "Scheduled worker that fixes the problems code-scout files on the WB board. Each morning (09:15, an hour after code-scout) scripts/findings_sweep_run.py claims the top SCOUT- tasks off the board, as many as today's usage allows (1-4), and this skill verifies each is still real, fixes it with a test that fails on the old code, has the diff graded by a separate reviewer, and ships one MR, then moves each task on the board (in_review, or back with a reason). A task that three runs could not fix goes to the founder instead of being retried. Use on its daily timer, or when the user says 'work the board findings', 'fix what the scout found', 'pick up the next SCOUT task'. NOT for finding new problems (code-scout), NOT for a reported bug with a stack trace (fix-bug). Autonomous: opens at most one MR per run; the MR is the human gate."
---

# Findings Sweep

code-scout (08:15) files new problems on the WB board as `SCOUT-<date>-<slug>` tasks, at
most three a day, each with where it is, what goes wrong and how it was confirmed. This
skill fixes them. The board is the only worklist: not markdown reports, not TODO comments.

Read `.agents/autonomy.md` first. Three constraints from it dominate here:

1. **The MR is the gate.** Run to a finished, verified, pushed MR. Never stop halfway to
   ask permission: a half-fixed task with no MR is worse than an untouched one.
2. **One MR per run, maximum.** All of today's tasks ship in one MR, or go back on the
   board for tomorrow.
3. **Never weaken a gate to close a task.** Deleting a failing test, loosening an
   assertion or suppressing a scanner rule to make a task "go away" is the most tempting
   failure for a skill whose job is making a list shorter. A task you cannot honestly fix
   goes back on the board with a reason.

## Step 0: what you were given

The runner has already checked usage and the two-agent limit, cut this worktree off
origin/main, and **claimed** today's tasks on the board (status `claimed`, owner
`findings-sweep`). Their ids are in your prompt. Read each:

```bash
wb show <id>
```

Do not claim more than you were given, and do not touch any other board task.

## Step 1: prove each task is still real

The scout confirmed it this morning, but check against today's code: open the files the
task names and follow the path it describes. If it no longer holds, or the scout was wrong:

```bash
python3 scripts/wb_findings.py drop --id <id> --why "<what you checked, at path:line, and why it is not a problem>"
```

`drop` needs evidence, not an assumption. Dropping a real problem loses it, and the scout
will not file it again (the fingerprint is taken).

## Step 2: fix, at the right altitude

| The task is | Do |
|---|---|
| A scoped fix in code the task names | Fix it here, with a test that fails before and passes after. |
| A real bug with a reproduction | Follow `fix-bug`'s discipline: the failing repro test first. |
| A dependency CVE | Hand to `dependency-update`. |
| A schema change | `migration-safety` before writing the migration. |
| A product or money decision the code cannot make for the founder (what a number should mean, who may see what) | Do not guess. `python3 scripts/wb_findings.py escalate --id <id> --why "<the decision, in one plain sentence, and the options>"` |
| Architectural, rippling well past what the task describes | Do not start it. `escalate` with the scope in one sentence. |

**Every fix carries a test that would have caught it.** Run it against the old code (swap
the fixed files back with `git checkout origin/main -- <paths>`, run, restore; never
`git stash pop`) and confirm it goes red.

Run pytest from the worktree with `env -u ENVIRONMENT` and a private database
(`PYTEST_XDIST_WORKER=fsweep`, migrated once with `alembic upgrade head`). Never migrate
the shared test database.

## Step 3: independent grading

Never grade your own fixes. In Herdr, send the diff to Codex read-only:

```bash
python3 scripts/agent_launch.py launch findings-review --scope findings-sweep \
  --prompt-file <prompt> --cwd "$PWD"
python3 scripts/agent_launch.py wait <pane_id> --timeout 900000
```

Outside Herdr (`HERDR_ENV != 1`, the normal case under systemd) `launch` raises: grade with
a fresh read-only subagent instead and **say in the MR which grader ran**. Ask: does each
diff fix the task it claims, would each test go red if the fix were reverted, and does the
change do anything the task did not ask for? Cap at **2 rounds**.

## Step 4: one MR, and move the board

Open one MR with the repo template (`.gitlab/merge_request_templates/Default.md`):

- Changes to money, stock, excise, access or anything users see lead with **FOUNDER REVIEW
  REQUIRED** and a plain-English summary (`.agents/autonomy.md`). Otherwise write
  **No additional founder decisions**.
- Per task: the board id, what was wrong, what changed, and the test that proves it.
- Push with `git push origin HEAD:refs/heads/<branch>`; never push to main.

Then, for every task the MR fixes:

```bash
wb set <id> status=in_review reviewer=codex mr=<n>
wb log <id> findings-sweep note "fixed in !<n>; graded by <codex|subagent>"
```

For every task you claimed but did not fix:

```bash
python3 scripts/wb_findings.py release --id <id> --why "<what stopped you, in one honest sentence>"
```

A released task comes back tomorrow; after its third failed attempt the runner moves it to
`blocked_founder` on its own. Never set `merged` or `approved` yourself, never merge, and
never run `wb approve` or `wb review` on your own MR.

## Step 5: one line per run on the board

End with a short summary: the MR, each task and what happened to it, and the grader used.
The board events (`attempt`, `found`, status notes) are the run history; do not write run
reports into markdown files.

## Honesty rules

- **Nothing open is a good run.** The runner stands down before starting you; never go
  looking for other work to look productive.
- **`drop` requires verification against current code**, with the path you checked.
- **Report the grader you actually used**, including the fallback case.
- **If the task and the code disagree, the code wins**, and the board is what gets
  corrected, with a note saying why.

## Handoffs

- **Consumes:** `SCOUT-` tasks on the WB board, filed by `code-scout`.
- **Calls:** `fix-bug`, `dependency-update`, `migration-safety`, `git-commit-chain` /
  `merge-request`.
- **Graded by:** `findings-review` (Codex, read-only) per `.agents/model-routing.json`, or
  a subagent outside Herdr.
- **Invoked by:** `findings-sweep.timer` (daily 09:15) via `scripts/findings_sweep_run.py`,
  or a person saying "work the board findings".
