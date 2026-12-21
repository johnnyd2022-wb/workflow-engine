#!/usr/bin/env python3
"""Daily timer entrypoint (08:15): look at the code for NEW problems, file them on the WB board.

The code-scout skill reads code and reports; it never edits, commits or opens an MR. Each
run looks at two things, so it keeps finding new problems instead of re-reading the same
files:

  * what merged to origin/main since the last scout run (the head it saw is kept on the
    board as a `scout-run` event), and
  * one area of the app, the one scouted longest ago, rotating through every
    `app/features/*` package and the shared code (`app/core`, `app/api`, ...).

It files at most three `SCOUT-` tasks, deduplicated against everything already on the board
(`scripts/wb_findings.py` enforces both). findings-sweep claims them at 09:15.

    python3 scripts/code_scout_run.py             # what the timer runs
    python3 scripts/code_scout_run.py --dry-run   # decide and report, launch nothing
    python3 scripts/code_scout_run.py --force     # ignore budget and busy checks
    python3 scripts/code_scout_run.py --area crm  # scout one area by hand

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
LOG_PATH = REPO_ROOT / ".agents" / "reports" / "code-scout" / "run-log.jsonl"

# Reading and confirming three findings, not building anything. Kept well under an hour so
# a run that starts at 08:15 (plus the timer's 10-minute spread) is done before the
# findings sweep starts at 09:15. The unit's TimeoutStartSec sits just above this.
AGENT_TIMEOUT_SEC = 2700

# Shared code outside app/features, scouted in the same rotation as the feature packages.
SHARED_AREAS = ("app/core", "app/api", "app/admin_site", "app/ui", "app/utils", "bize_mcp")

PROMPT = """/code-scout

Run today's code scout, autonomously, per .claude/skills/code-scout/SKILL.md.

Run id: {run}
You are in a fresh, detached checkout of origin/main ({head}). Read only: never edit,
commit or push here.

Look at:
1. What changed since the last scout run: `git log --stat {since}..HEAD` ({since_note}).
2. Today's area: {area}

File at most {cap} findings with `python3 scripts/wb_findings.py add --run {run} ...`, then
finish with `python3 scripts/wb_findings.py record-run --run {run} --areas {area} --head {head} --filed <n>`.
"""

log = sa.log
run = sa.run


def record(event: dict) -> None:
    sa.record(LOG_PATH, event)


def board(args: list[str]) -> str | None:
    code, out, err = run([sys.executable, str(BOARD), *args], timeout=90)
    if code != 0:
        log(f"wb_findings.py {' '.join(args)} failed: {err or out}")
        return None
    return out


def areas() -> list[str]:
    features = sorted(
        f"app/features/{p.name}"
        for p in (REPO_ROOT / "app" / "features").iterdir()
        if p.is_dir() and not p.name.startswith(("_", "."))
    )
    return features + [a for a in SHARED_AREAS if (REPO_ROOT / a).exists()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="decide and report, launch nothing")
    parser.add_argument("--force", action="store_true", help="ignore the budget and busy checks (manual runs)")
    parser.add_argument("--area", help="scout this area instead of the rotation's next one")
    args = parser.parse_args(argv)

    # 1. Quota. The scout files at most three tasks whatever the ladder says; the ladder
    #    only decides whether it runs at all.
    budget = sa.budget()
    if int(budget.get("items", 0)) < 1 and not args.force:
        log(f"standing down: {budget.get('why', '')}")
        record({"event": "stood-down", "why": budget.get("why", "")})
        return 0

    # 2. The founder's two-agent limit.
    busy, busy_why = sa.too_busy()
    if busy and not args.force:
        log(f"standing down: {busy_why}")
        record({"event": "stood-down", "why": busy_why})
        return 0

    # 3. What to look at: the next area in the rotation, and everything merged since the
    #    last run's head.
    area = args.area or (board(["next-area", "--areas", ",".join(areas())]) or "").strip()
    if not area:
        record({"event": "board-failed"})
        return 1
    last = json.loads(board(["last-run"]) or "{}")
    since = last.get("head") or "HEAD~20"
    since_note = f"last scout run {last['at'][:10]}" if last.get("at") else "first run: the last 20 commits"

    if args.dry_run:
        log(f"dry run — would scout {area}, changes since {since}; {busy_why}")
        return 0

    if not shutil.which("claude"):
        log("claude CLI not on PATH; cannot launch")
        record({"event": "launch-failed", "why": "claude not on PATH"})
        return 1

    # 4. Isolate (read-only, so detached: nothing to push), then spend.
    run_id = f"{datetime.now().astimezone():%Y%m%d-%H%M}"
    cut = sa.cut_worktree(f"code-scout-{run_id}", branch=False)
    if cut is None:
        record({"event": "worktree-failed", "run": run_id})
        return 1
    path, _ = cut
    code, head, _ = run(["git", "rev-parse", "--short", "HEAD"], cwd=path)
    # A head the scout saw last time that is no longer in history (force-push, gc) would
    # make `git log since..HEAD` fail; fall back to the recent window.
    if run(["git", "merge-base", "--is-ancestor", since, "HEAD"], cwd=path)[0] != 0:
        since, since_note = "HEAD~20", f"last head {since} not in history: the last 20 commits"

    prompt = PROMPT.format(run=run_id, head=head, since=since, since_note=since_note, area=area, cap=3)
    log(f"launching code-scout {run_id} in {path}: area {area}, since {since}")
    record({"event": "launched", "run": run_id, "area": area, "since": since, "head": head})

    code, out, err = run(
        [
            "claude",
            "-p",
            prompt,
            # Routing per .agents/model-routing.json `code-scout`.
            "--model",
            "sonnet",
            "--effort",
            "xhigh",
            # Read-only work, but it runs git, rg, semgrep and pytest repros, and writes
            # to the board through wb_findings.py: Bash has to run unattended. `auto`
            # still refuses destructive actions, like every other launcher here.
            "--permission-mode",
            "auto",
        ],
        timeout=AGENT_TIMEOUT_SEC,
        cwd=path,
    )
    if out:
        log(out[-4000:])

    # The skill records the run itself; if it died first, record it here so tomorrow's
    # rotation and change window still move on.
    after = json.loads(board(["last-run"]) or "{}")
    if after.get("run") != run_id:
        board(["record-run", "--run", run_id, "--areas", area, "--head", head, "--note", f"agent exited {code}"])

    sa.cleanup(path, "")
    if code != 0:
        log(f"agent exited {code}: {err[-2000:]}")
        record({"event": "agent-failed", "code": code, "run": run_id})
        return 1
    record({"event": "completed", "run": run_id, "area": area})
    return 0


if __name__ == "__main__":
    sys.exit(main())
