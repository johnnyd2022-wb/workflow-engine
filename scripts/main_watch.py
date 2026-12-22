#!/usr/bin/env python3
"""Tell Johnny when main goes red, and when it is green again.

Run every five minutes by main-watch.timer (docs/main-watch.md). It reads main's newest finished pipeline with
glab. It starts a model only when there is something to say, because only a Claude session can send a push
notification. A red main is repeated every REMIND_HOURS until it is green.

It also puts on the WB board any security advisory main is waiting on a fix for: uv_audit lets those through
with a warning (scripts/uv_audit_gate.py), so without a task nobody would see them.

    python3 scripts/main_watch.py [--dry-run]
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
STATE = Path.home() / ".local/state/workflow-engine/main-watch.json"
PROJECT = "projects/whistlebird%2Fworkflow-engine"
REMIND_HOURS = 4
# systemd's user PATH has neither ~/.local/bin (claude, wb) nor /snap/bin (glab).
PATH = f"{Path.home()}/.local/bin:/usr/local/bin:/usr/bin:/bin:/snap/bin"


def glab(path: str, raw: bool = False):
    out = subprocess.run(["glab", "api", f"{PROJECT}/{path}"], capture_output=True, text=True, timeout=40, check=True)
    return out.stdout if raw else json.loads(out.stdout)


def newest_finished() -> dict | None:
    runs = glab("pipelines?ref=main&source=push&per_page=50")  # a busy day queues and cancels many
    return next((run for run in runs if run["status"] in ("success", "failed")), None)


def failed_jobs(pipeline: int) -> list[dict]:
    ids = [pipeline] + [
        bridge["downstream_pipeline"]["id"]
        for bridge in glab(f"pipelines/{pipeline}/bridges")
        if bridge.get("downstream_pipeline")
    ]
    return [job for i in ids for job in glab(f"pipelines/{i}/jobs?per_page=100&scope[]=failed")]


def decide(state: dict, run: dict, blocking: list[str], now: float) -> tuple[dict, str | None]:
    """(new state, what to tell Johnny). State holds only the current red spell."""
    if run["status"] == "success":
        if run["id"] < state.get("red_run", 0):
            return state, None  # the red one is being retried, so this is an older pass
        return {}, "Main is green again." if state.get("red_since") else None
    since = state.get("red_since", now)
    state = state | {"red_run": run["id"]}
    if now - state.get("told_at", 0) < REMIND_HOURS * 3600:
        return state, None
    hours = round((now - since) / 3600)
    message = f"Main has been red for {hours} hours: " if hours else "Main is red: "
    message += (
        f"{', '.join(blocking) or 'see the pipeline'} failed. No MR can merge until it is fixed. {run['web_url']}"
    )
    return state | {"red_since": since, "told_at": now}, message


def unfixed_advisories(trace: str) -> list[tuple[str, str]]:
    return re.findall(r"^UNFIXED\s+([A-Za-z0-9._-]+): ([A-Za-z0-9:._-]+)", trace, re.M)


def file_advisory(package: str, advisory: str) -> None:
    # Both values are matched against a safe character set above, so they can't end the SQL string.
    title = f"{package}: {advisory} has no fix yet; upgrade when one is out"
    sql = (
        "INSERT INTO work.tasks (id, title, status) "
        f"VALUES ('SEC-{advisory}', '{title}', 'todo') ON CONFLICT (id) DO NOTHING"
    )
    subprocess.run(["wb", "sql", sql], check=True, capture_output=True, text=True, timeout=40)


def notify(message: str) -> None:
    prompt = (
        "Call PushNotification with exactly this message, then stop. Do not run any other tool, read or "
        f"change any file, or try to fix anything:\n\n{message}"
    )
    subprocess.run(
        [
            # --wait, so a session that could not start or sign in counts as not told and is tried again.
            *("systemd-run", "--user", "--collect", "--wait", f"--unit=main-watch-notify-{uuid.uuid4().hex[:8]}"),
            *("--property=RuntimeMaxSec=180", f"--working-directory={REPO}", f"--setenv=PATH={PATH}", "--"),
            *("claude", "-p", prompt, "--permission-mode", "auto"),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=200,
    )


def save(state: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state))


def main(argv: list[str]) -> int:
    dry = argv == ["--dry-run"]
    run = newest_finished()
    if not run:
        return 0
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    jobs = failed_jobs(run["id"]) if run["id"] != state.get("seen") or run["status"] == "failed" else []
    blocking = sorted({job["name"] for job in jobs if not job["allow_failure"]})
    spell, message = decide({k: v for k, v in state.items() if k != "seen"}, run, blocking, time.time())
    print(f"main {run['id']} {run['status']}: {message or 'nothing to say'}")
    if message and not dry:
        notify(message)
    # Saved only once he has been told, so a failed notification is tried again on the next run. The board
    # comes after both: when it is down, he still hears about main.
    if not dry:
        save(spell | {"seen": state.get("seen")})
    for job in jobs:
        if job["name"] == "uv_audit":
            for package, advisory in unfixed_advisories(glab(f"jobs/{job['id']}/trace", raw=True)):
                print(f"waiting for a fix: {package} {advisory}")
                if not dry:
                    file_advisory(package, advisory)
    if not dry:
        save(spell | {"seen": run["id"]})
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
