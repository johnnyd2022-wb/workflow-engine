#!/usr/bin/env python3
"""Cancel main's queued pipelines that a newer queued one already covers.

Run every two minutes by main-queue.timer (docs/ci-one-pipeline.md). main runs one pipeline at a time, about
35 minutes each, so when several MRs merge together the queue grows to hours. The newest queued pipeline holds
the code of every older one, so testing and deploying it alone is enough.

GitLab's own `on_new_commit: conservative` can't do this: it only counts ordinary jobs as started, not the
trigger job main's pipeline consists of, so it would cancel a pipeline in the middle of its tests.

    python3 scripts/main_queue.py [--dry-run]
"""

from __future__ import annotations

import json
import subprocess
import sys

PROJECT = "projects/whistlebird%2Fworkflow-engine"
QUEUED = "waiting_for_resource"
# ci/pipeline.yml checks these on main only when they changed since the previous merge, so a later pipeline
# would miss them. tests/test_main_queue.py keeps this in step with the pipeline.
CHECKED_ONLY_WHEN_CHANGED = ("services/pulse",)


def glab(path: str, method: str = "GET"):
    command = ["glab", "api", "-X", method, f"{PROJECT}/{path}"]
    return json.loads(subprocess.run(command, capture_output=True, text=True, timeout=40, check=True).stdout)


def untouched(run: dict) -> bool:
    """Still queued, and never started. Retrying one job of an old pipeline queues it again while its deploy or
    tests may already be running, and cancelling it would also hide that it failed. started_at survives a retry.
    """
    now = glab(f"pipelines/{run['id']}")
    return now["status"] == QUEUED and now["started_at"] is None


def why_keep(run: dict) -> str | None:
    """What only this pipeline would do, or None when a newer one covers it."""
    # The CI jobs are in a child pipeline that does not exist yet. A job here is one that runs for this merge
    # alone: today that is the Terraform apply, which only applies the MR that was reviewed.
    if jobs := glab(f"pipelines/{run['id']}/jobs?per_page=100"):
        return f"runs {', '.join(sorted(job['name'] for job in jobs))}"
    before = glab(f"pipelines/{run['id']}")["before_sha"]
    for path in CHECKED_ONLY_WHEN_CHANGED:
        if glab(f"repository/commits?ref_name={before}..{run['sha']}&path={path}&per_page=1"):
            return f"changes {path}"
    return None


def contains(newer: dict, older: dict) -> bool:
    base = glab(f"repository/merge_base?refs[]={older['sha']}&refs[]={newer['sha']}")
    return base["id"] == older["sha"]


def main(argv: list[str]) -> int:
    dry = argv == ["--dry-run"]
    if argv and not dry:
        print(__doc__)
        return 2
    # source=push leaves out the nightly and Renovate schedules, which share the queue.
    runs = glab("pipelines?ref=main&source=push&per_page=50")
    queued = sorted((run for run in runs if run["status"] == QUEUED), key=lambda run: run["id"])
    if len(queued) < 2:
        return 0
    newest = queued[-1]
    for run in queued[:-1]:
        reason = why_keep(run) or (None if contains(newest, run) else f"is not part of {newest['sha'][:8]}")
        if reason:
            print(f"kept {run['id']} ({run['sha'][:8]}): {reason}")
            continue
        # Read again: the newest may have been cancelled, or this one may have started, since the list was read.
        # This one last, because cancelling also stops a pipeline that is running.
        if not (untouched(newest) and untouched(run)):
            print(f"kept {run['id']} ({run['sha'][:8]}): it or {newest['id']} has started, or left the queue")
            continue
        if not dry:
            glab(f"pipelines/{run['id']}/cancel", method="POST")
        verb = "would cancel" if dry else "cancelled"
        print(f"{verb} {run['id']} ({run['sha'][:8]}): {newest['id']} ({newest['sha'][:8]}) covers it")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
