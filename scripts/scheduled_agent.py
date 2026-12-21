"""Shared plumbing for the two scheduled agents: code-scout (08:15) and findings-sweep (09:15).

Both runners follow the same order: cheap checks first, and only then spend quota.

  1. quota       the statusline cache's 5h/7d reading, through the budget ladder in
                 `.agents/findings-index-config.json` (0 means stand down)
  2. busy        the founder allows at most two working agents. A scheduled run that
                 starts while two other sessions are working would be a third, so it
                 stands down instead
  3. isolation   a fresh worktree off origin/main, removed afterwards unless the run left
                 something a person should look at

Stdlib only, no app imports: this runs on a timer, before and independently of the app.
"""

from __future__ import annotations

import json
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKTREES_DIR = REPO_ROOT / ".claude" / "worktrees"

# A session whose transcript changed this recently is working, not idle.
BUSY_WINDOW_SEC = 10 * 60
# The founder's rule: at most two working agents at once.
MAX_WORKING_AGENTS = 2

CLAUDE_TRANSCRIPTS = Path.home() / ".claude" / "projects"
CODEX_TRANSCRIPTS = Path.home() / ".codex" / "sessions"


def log(msg: str) -> None:
    print(f"[{datetime.now(UTC):%Y-%m-%d %H:%M:%S}Z] {msg}", flush=True)


def record(log_path: Path, event: dict) -> None:
    """Append one line of run history. Best-effort: a logging failure must never be the
    reason a run fails, so every error here is swallowed deliberately."""
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        event["at"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event) + "\n")
    except OSError:
        pass


def run(argv: list[str], timeout: int = 120, cwd: Path | None = None) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout, cwd=str(cwd or REPO_ROOT), check=False
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except subprocess.TimeoutExpired:
        return 124, "", f"timed out after {timeout}s"
    except (OSError, FileNotFoundError) as exc:
        return 1, "", str(exc)


def budget() -> dict:
    """How many items today's usage affords: findings_index.py's ladder, unchanged.

    A plain import (scripts/ is on sys.path when a runner is started as a script): loading
    it by file path without registering it in sys.modules breaks its dataclasses.
    """
    import findings_index

    return findings_index.compute_budget()


def working_sessions(now: float | None = None, roots: tuple[Path, Path] | None = None) -> list[str]:
    """Agent sessions (Claude or Codex) whose transcript changed in the last few minutes.

    Only top-level Claude transcripts count: a session's subagents write under
    `<session>/subagents/` and are part of that one working agent.
    """
    now = now or time.time()
    claude_root, codex_root = roots or (CLAUDE_TRANSCRIPTS, CODEX_TRANSCRIPTS)
    paths = list(claude_root.glob("*/*.jsonl")) if claude_root.exists() else []
    if codex_root.exists():
        paths += list(codex_root.rglob("*.jsonl"))
    busy = []
    for p in paths:
        try:
            if now - p.stat().st_mtime <= BUSY_WINDOW_SEC:
                busy.append(p.stem)
        except OSError:
            continue
    return sorted(busy)


def too_busy() -> tuple[bool, str]:
    busy = working_sessions()
    if len(busy) >= MAX_WORKING_AGENTS:
        return True, f"{len(busy)} agent sessions are working (limit {MAX_WORKING_AGENTS}); not starting a third"
    return False, f"{len(busy)} agent session(s) working"


def cut_worktree(slug: str, *, branch: bool = True) -> tuple[Path, str] | None:
    """Fresh checkout off origin/main, per entrypoint's §4.2 convention.

    `git fetch` first: branching off a stale local `main` is how an autonomous run ends up
    re-fixing something that merged days ago. `branch=False` gives a detached checkout for
    a read-only run that will never push.
    """
    name = f"chore/{slug}" if branch else ""
    path = WORKTREES_DIR / slug
    if path.exists():
        log(f"worktree {path} already exists — a previous run may still be in flight; standing down")
        return None
    code, _, err = run(["git", "fetch", "origin", "main"], timeout=180)
    if code != 0:
        log(f"git fetch failed: {err}")
        return None
    WORKTREES_DIR.mkdir(parents=True, exist_ok=True)
    argv = ["git", "worktree", "add", str(path)]
    argv += ["-b", name, "origin/main"] if branch else ["--detach", "origin/main"]
    code, _, err = run(argv, timeout=180)
    if code != 0:
        log(f"git worktree add failed: {err}")
        return None
    return path, name


def worktree_is_untouched(path: Path, branch: str) -> bool:
    """True when the run left nothing behind: no commits past origin/main, no dirty files.

    Anything the run *did* produce is kept for a human to look at: deleting an agent's
    only output because it failed to open an MR would destroy the evidence of why.
    """
    code, out, _ = run(["git", "status", "--porcelain"], cwd=path)
    if code != 0 or out.strip():
        return False
    code, out, _ = run(["git", "rev-list", "--count", f"origin/main..{branch or 'HEAD'}"], cwd=path)
    return code == 0 and out.strip() == "0"


def cleanup(path: Path, branch: str) -> None:
    if not worktree_is_untouched(path, branch):
        log(f"worktree kept for inspection: {path} ({branch or 'detached'})")
        return
    run(["git", "worktree", "remove", "--force", str(path)], timeout=120)
    if branch:
        run(["git", "branch", "-D", branch], timeout=60)
    log(f"worktree {path} was untouched; removed")
