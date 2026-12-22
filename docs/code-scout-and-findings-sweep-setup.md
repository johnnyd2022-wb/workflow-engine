# Code scout and findings sweep: setup

Two daily jobs share one worklist, the WB board (`work.tasks` in bize_dev):

| Time | Job | What it does | Writes code? |
|---|---|---|---|
| 08:15 | `code-scout` (`scripts/code_scout_run.py`) | Looks for **new** security, bug, UX and performance problems: in what merged since its last run, and in one app area on a rotation. Files at most three `SCOUT-<date>-<slug>` tasks, status `todo`. | No (read-only, detached checkout) |
| 09:15 | `findings-sweep` (`scripts/findings_sweep_run.py`) | Claims the top `SCOUT-` tasks (1-4, by usage), fixes them with tests, opens one MR, sets each task `in_review` for Codex or releases it with a reason. | Yes, one MR a run |

`scripts/wb_findings.py` is the only way either job touches the board, so its rules hold
whatever the agent decides:

- **Three new findings a run.** `add` refuses a fourth.
- **No duplicates.** `add` refuses a fingerprint already on the board in any status, and a
  title plus files that closely match an existing task (including `merged` and
  `dropped` ones) unless the scout says how its finding differs.
- **Three attempts, then the founder.** Each claim is an `attempt` event; a task claimed
  three times without reaching an MR moves to `blocked_founder` instead of being retried.
- **Dead runs don't hold tasks.** A `findings-sweep` claim with no heartbeat for three
  hours can be claimed again.

Both runners check, in this order, and spend nothing if any says no:

1. **Usage**: the budget ladder in `.agents/findings-index-config.json` (0 at 88% of the
   5h or 7d window). The scout runs if the ladder allows at least one item; the sweep
   takes as many items as the ladder allows.
2. **Two-agent limit**: if two Claude or Codex sessions have written to their transcript
   in the last 10 minutes, the run stands down rather than becoming a third.
3. **Work**: the sweep needs an open `SCOUT-` task; the scout always has an area.

Run history is in `.agents/reports/code-scout/run-log.jsonl` and
`.agents/reports/findings-sweep/run-log.jsonl` (gitignored), and on the board: `found`,
`attempt` and `scout-run` events.

## Install

`~/.config/systemd/user/code-scout.service`:

```ini
[Unit]
Description=Daily code scout: file up to three new problems on the WB board
Documentation=file:///home/johnny/workflow-engine/docs/code-scout-and-findings-sweep-setup.md
# Until the runner has merged and the main checkout has it, skip quietly.
ConditionPathExists=/home/johnny/workflow-engine/scripts/code_scout_run.py

[Service]
Type=oneshot
WorkingDirectory=/home/johnny/workflow-engine
# systemd's user PATH excludes ~/.local/bin (claude, uv, python3, wb) and /snap/bin (glab).
Environment=PATH=/home/johnny/.local/bin:/usr/local/bin:/usr/bin:/bin:/snap/bin
# NOT /usr/bin/python3: that is 3.10 on this box.
ExecStart=/home/johnny/.local/bin/python3 scripts/code_scout_run.py
# The agent's cap is 2700s (AGENT_TIMEOUT_SEC); this stays just above it.
TimeoutStartSec=3000
```

`~/.config/systemd/user/code-scout.timer`:

```ini
[Unit]
Description=Run the code scout daily, an hour before the findings sweep

[Timer]
OnCalendar=*-*-* 08:15:00
# A small spread only: the scout must finish before the sweep starts at 09:15.
RandomizedDelaySec=10min
Persistent=true

[Install]
WantedBy=timers.target
```

`findings-sweep.service` is unchanged apart from its `Documentation=` line.
`findings-sweep.timer` drops its spread to 10 minutes, for the same reason:

```ini
[Timer]
OnCalendar=*-*-* 09:15:00
RandomizedDelaySec=10min
Persistent=true
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now code-scout.timer findings-sweep.timer
systemctl --user list-timers code-scout.timer findings-sweep.timer
journalctl --user -u code-scout.service -f
```

The timers run the scripts in the main checkout (`~/workflow-engine`), so they pick up a
change once that checkout is on a `main` that has it. Each run then works in its own fresh
checkout of `origin/main`.

## Running by hand

```bash
python3 scripts/code_scout_run.py --dry-run           # which area, which commits; launches nothing
python3 scripts/code_scout_run.py --force --area app/features/crm
python3 scripts/findings_sweep_run.py --dry-run       # what it would claim
python3 scripts/wb_findings.py open                   # SCOUT- tasks waiting for the sweep
python3 scripts/wb_findings.py similar --title "..." --files a.py   # is it on the board already?
```

## The budget ladder

The founder's rule, *two a day, more when we can afford it*, as data in
`.agents/findings-index-config.json`:

| 5h window | 7d window | Sweep items |
|---|---|---|
| < 35% | < 45% | 4 |
| < 55% | < 65% | 3 |
| < 75% | < 80% | 2 (baseline) |
| < 88% | < 92% | 1 |
| ≥ 88% (either) | | 0: both jobs stand down |

The reading comes from `~/.claude/rate-limits-cache.json`, which refreshes only when an
interactive session renders, so a missing or stale reading is normal on an unattended box
and falls back to the baseline of 2.

## Model routing

From `.agents/model-routing.json`:

| Stage | Engine | Model | Effort | Access |
|---|---|---|---|---|
| `code-scout` | claude | sonnet | xhigh | read |
| `findings-sweep` | claude | sonnet | xhigh | write |
| `findings-review` | codex | gpt-5.6-sol | high | read |

## The old markdown index

`scripts/findings_index.py` still builds `.agents/findings-index.md` from findings sections
in reports and TODO comments, and still supplies the budget ladder, but the sweep no longer
works from it: tracking lives on the WB board. Anything still worth doing from that index
should be put on the board as a task.

## Troubleshooting

| Symptom | Cause |
|---|---|
| Every run dies with ENOENT | systemd's PATH excludes `~/.local/bin`; see `Environment=PATH` above |
| `standing down: N agent sessions are working` | Two other agents were active; the run comes back tomorrow |
| `budget 0` every day | 5h or 7d window at/above 88% |
| The scout files nothing for days | Read its `record-run` notes on the board: `wb sql "select at, body from work.events where actor='code-scout' and kind='scout-run' order by at desc limit 5"` |
| A task keeps coming back to the sweep | It is failing; at its third attempt it moves to `blocked_founder` |
| `worktree already exists — standing down` | A previous run's worktree is still there; inspect or remove it |
