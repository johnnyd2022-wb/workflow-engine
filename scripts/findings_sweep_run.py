#!/usr/bin/env python3
"""Daily timer entrypoint (09:15): claim code-scout's findings off the WB board and fix them.

The worklist is the WB board, not markdown reports. code-scout (08:15, see
`scripts/code_scout_run.py`) files new problems as `SCOUT-` tasks; this run claims the
top ones and hands them to the findings-sweep skill, which fixes them and opens one MR.

Why this is a script and not just an `ExecStart=claude -p ...` line: **the expensive part
must be conditional on the cheap part.** Reading the board and the quota costs nothing;
most days one of them says there is nothing to do. So the order is always: check, decide,
and only then spend.

    quota 0, or two agents already working, or no open SCOUT- task  ->  exit 0, nothing spent
    otherwise  ->  claim N tasks on the board, cut a worktree, run the skill on them

Claiming happens here, before the model starts, so two runs can never work one task and
the board shows what today's run took. A run that dies leaves its claims; they become
pickable again after three hours, and a task that has been claimed three times without
reaching an MR goes to `blocked_founder` (see `scripts/wb_findings.py`).

    python3 scripts/findings_sweep_run.py             # what the timer runs
    python3 scripts/findings_sweep_run.py --dry-run   # decide and report, claim nothing
    python3 scripts/findings_sweep_run.py --force     # ignore budget and busy checks

Exit codes: 0 = ran or stood down cleanly, 1 = the run failed.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import datetime

import scheduled_agent as sa

REPO_ROOT = sa.REPO_ROOT
BOARD = REPO_ROOT / "scripts" / "wb_findings.py"
LOG_PATH = REPO_ROOT / ".agents" / "reports" / "findings-sweep" / "run-log.jsonl"

# Long, because a real run fixes code, runs pytest, and opens an MR. The systemd unit's
# TimeoutStartSec must stay comfortably above this or systemd will kill a healthy run.
AGENT_TIMEOUT_SEC = 5400

PROMPT = """/findings-sweep

Run the daily findings sweep, autonomously, per .claude/skills/findings-sweep/SKILL.md.

You are in a fresh worktree cut off origin/main; branch: {branch}
These WB board tasks are already claimed for you (owner findings-sweep):

{tasks}

Read each with `wb show <id>`. Work to a finished, pushed MR. Do not stop to ask for
permission: .agents/autonomy.md authorises everything up to (and never including) the
merge. A task you cannot honestly fix goes back with `wb_findings.py release`,
`escalate` or `drop` and a reason, never with a weakened test or scanner rule.
"""

log = sa.log
run = sa.run
cut_worktree = sa.cut_worktree
cleanup = sa.cleanup


def record(event: dict) -> None:
    sa.record(LOG_PATH, event)


def board(args: list[str]) -> dict | None:
    code, out, err = run([sys.executable, str(BOARD), *args], timeout=90)
    if code != 0 or not out:
        log(f"wb_findings.py {' '.join(args)} failed: {err or out}")
        return None
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        log(f"wb_findings.py {' '.join(args)} returned non-JSON")
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="decide and report, claim and launch nothing")
    parser.add_argument("--force", action="store_true", help="ignore the budget and busy checks (manual runs)")
    parser.add_argument("--limit", type=int, default=None, help="override the item count")
    args = parser.parse_args(argv)

    # 1. Quota. Free.
    budget = sa.budget()
    items = args.limit if args.limit is not None else int(budget.get("items", 0))
    why = budget.get("why", "")
    if args.force and items < 1:
        items, why = 1, "forced by --force"
    if items < 1:
        log(f"standing down: {why}")
        record({"event": "stood-down", "why": why})
        return 0

    # 2. The founder's two-agent limit. Free.
    busy, busy_why = sa.too_busy()
    if busy and not args.force:
        log(f"standing down: {busy_why}")
        record({"event": "stood-down", "why": busy_why})
        return 0

    # 3. Work on the board. Free.
    opened = board(["open"])
    if opened is None:
        record({"event": "board-failed"})
        return 1
    if not opened.get("open"):
        log("nothing open on the board for findings-sweep")
        record({"event": "nothing-to-do"})
        return 0
    log(f"budget {items} ({why}); {opened['open']} open; {busy_why}")

    if args.dry_run:
        top = ", ".join(t["id"] for t in opened["items"][:items])
        log(f"dry run — would claim: {top}")
        return 0

    if not shutil.which("claude"):
        log("claude CLI not on PATH; cannot launch")
        record({"event": "launch-failed", "why": "claude not on PATH"})
        return 1

    # 4. Isolate, claim, then spend.
    slug = f"findings-sweep-{datetime.now().astimezone():%Y%m%d}"
    cut = cut_worktree(slug)
    if cut is None:
        record({"event": "worktree-failed", "slug": slug})
        return 1
    path, branch = cut

    picked = board(["pick", "--limit", str(items)]) or {}
    tasks = picked.get("picked") or []
    if picked.get("escalated"):
        log("escalated to the founder after three attempts: " + ", ".join(picked["escalated"]))
    if not tasks:
        log("nothing left to claim (another agent took it, or it was escalated)")
        record({"event": "nothing-to-do", "escalated": picked.get("escalated", [])})
        cleanup(path, branch)
        return 0
    ids = [t["id"] for t in tasks]

    listing = "\n".join(f"- {t['id']} [{t.get('area')}] {t['title']}" for t in tasks)
    prompt = PROMPT.format(branch=branch, tasks=listing)
    log(f"launching findings-sweep in {path} on {branch} for {', '.join(ids)}")
    record({"event": "launched", "branch": branch, "items": len(ids), "ids": ids})

    code, out, err = run(
        [
            "claude",
            "-p",
            prompt,
            "--model",
            "sonnet",
            "--effort",
            "xhigh",
            # The brief comes from the founder's own board, not from untrusted chat input,
            # and the skill needs git/pytest/glab to reach an MR at all. `acceptEdits`
            # only auto-approves file Edit/Write tools, not Bash -- git commit/push and
            # `glab mr create` would still hit an interactive approval wall a headless
            # `-p` session can never clear. `auto`, like every other autonomous launcher
            # here (mr_conflict_watch.py, worktree_sweep_watch.py).
            "--permission-mode",
            "auto",
        ],
        timeout=AGENT_TIMEOUT_SEC,
        cwd=path,
    )
    if out:
        log(out[-4000:])
    if code != 0:
        log(f"agent exited {code}: {err[-2000:]}")
        record({"event": "agent-failed", "code": code, "branch": branch, "ids": ids})
        cleanup(path, branch)
        return 1

    record({"event": "completed", "branch": branch, "ids": ids})
    cleanup(path, branch)
    return 0


if __name__ == "__main__":
    sys.exit(main())
