#!/usr/bin/env python3
"""Cancel main's queued pipelines that a newer queued one already covers, stop the nightly on a commit that failed,
and rerun the merge requests a red main stopped once it is repaired (docs/main-repair.md).

Run every two minutes by main-queue.timer (docs/ci-one-pipeline.md). main runs one pipeline at a time, about
35 minutes each, so when several MRs merge together the queue grows to hours. The newest queued pipeline holds
the code of every older one, so testing and deploying it alone is enough. The full test suite has a queue of
its own, after the deploy (docs/main-fast-lane.md), and is thinned out the same way.

GitLab's own `on_new_commit: conservative` can't do this: it only counts ordinary jobs as started, not the
trigger job main's pipeline consists of, so it would cancel a pipeline in the middle of its tests.

    python3 scripts/main_queue.py [--dry-run]
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from check_main_pipeline import IN_PROGRESS, MAX_COMMITS, REPAIR  # noqa: E402

PROJECT = "projects/whistlebird%2Fworkflow-engine"
QUEUED = "waiting_for_resource"
NOTHING_TO_SEE = {"success", "skipped", "manual"}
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


def only_full_suite_left(run: dict) -> bool:
    """Tested what changed, deployed, and now queued for the full suite, which it has never started."""
    now = glab(f"pipelines/{run['id']}")
    if now["status"] != QUEUED or now["finished_at"] is not None:
        return False  # finished once: a retry, and cancelling it could hide that it failed
    if any(job["status"] not in NOTHING_TO_SEE for job in glab(f"pipelines/{run['id']}/jobs?per_page=100")):
        return False  # a Terraform apply still to run, or one that failed: cancelling would hide it
    lanes = {bridge["name"]: bridge for bridge in glab(f"pipelines/{run['id']}/bridges")}
    first, suite = lanes.get("ci_main"), lanes.get("ci_main_tests")
    return bool(
        first
        and suite
        and first["status"] == "success"
        and suite["status"] == QUEUED
        and not suite["downstream_pipeline"]
    )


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


def thin_out(waiting: list[dict], still_waiting, why_keep, dry: bool) -> None:
    """Cancel every pipeline waiting in one queue that the newest one waiting there covers."""
    if len(waiting) < 2:
        return
    newest = waiting[-1]
    for run in waiting[:-1]:
        reason = why_keep(run) or (None if contains(newest, run) else f"is not part of {newest['sha'][:8]}")
        if reason:
            print(f"kept {run['id']} ({run['sha'][:8]}): {reason}")
            continue
        # Read again: the newest may have been cancelled, or this one may have started, since the list was read.
        # This one last, because cancelling also stops a pipeline that is running.
        if not (still_waiting(newest) and still_waiting(run)):
            print(f"kept {run['id']} ({run['sha'][:8]}): it or {newest['id']} has started, or left the queue")
            continue
        if not dry:
            glab(f"pipelines/{run['id']}/cancel", method="POST")
        verb = "would cancel" if dry else "cancelled"
        print(f"{verb} {run['id']} ({run['sha'][:8]}): {newest['id']} ({newest['sha'][:8]}) covers it")


def stop_nightly_on_red(dry: bool) -> None:
    """Cancel the nightly when the commit it runs on failed its own pipeline. Nothing in the nightly may block, so
    it always passes, and main_green reads a commit's newest pipeline: a red main would count as green until the
    next merge. main_green blocks on a cancelled pipeline, and its job token can't look up the earlier one."""
    nightly = glab("pipelines?ref=main&source=schedule&per_page=1")
    if not nightly or nightly[0]["status"] not in IN_PROGRESS:
        return
    run = nightly[0]
    own = glab(f"pipelines?ref=main&source=push&sha={run['sha']}&per_page=1")
    if not own or own[0]["status"] != "failed":
        return
    if not dry:
        glab(f"pipelines/{run['id']}/cancel", method="POST")
    print(f"{'would cancel' if dry else 'cancelled'} nightly {run['id']}: {run['sha'][:8]} failed in {own[0]['id']}")


def repaired_at() -> str | None:
    """Since when merge requests may merge, or None while main is red: the same answer as main_green's."""
    newer_to_come = False
    ref = "main"
    for _ in range(MAX_COMMITS):
        commit = glab(f"repository/commits/{ref}")
        last = commit.get("last_pipeline") or {}
        status = last.get("status") if last.get("ref") == "main" and last.get("sha") == commit["id"] else None
        if status == "success":
            return glab(f"pipelines/{last['id']}")["finished_at"]
        newer_to_come = newer_to_come or status in IN_PROGRESS
        if status is not None and status not in IN_PROGRESS and not (status == "canceled" and newer_to_come):
            return None
        if REPAIR.search(commit["message"]):
            return commit["committed_date"]
        ref = commit["parent_ids"][0]
    return None


def stopped_by_main(pipeline: int) -> dict | None:
    """The main_green job that is the only thing wrong with this pipeline, or None."""
    failed = glab(f"pipelines/{pipeline}/jobs?per_page=100&scope[]=failed")
    for bridge in glab(f"pipelines/{pipeline}/bridges"):
        if child := bridge["downstream_pipeline"]:
            failed += glab(f"pipelines/{child['id']}/jobs?per_page=100&scope[]=failed")
    blocking = [job for job in failed if not job["allow_failure"]]
    return blocking[0] if [job["name"] for job in blocking] == ["main_green"] else None


OPEN_REQUESTS = """{ project(fullPath: "whistlebird/workflow-engine") {
  mergeRequests(state: opened, first: 100) { nodes { iid draft diffHeadSha headPipeline { id sha status } } } } }"""


def failed_requests() -> list[tuple[str, int]]:
    """(merge request, pipeline) for each one whose newest pipeline failed. One question for all of them:
    GitLab allows 100 requests a minute, and main_green in every pipeline needs some of those."""
    command = ["glab", "api", "graphql", "-f", f"query={OPEN_REQUESTS}"]
    answer = json.loads(subprocess.run(command, capture_output=True, text=True, timeout=40, check=True).stdout)
    return [
        (request["iid"], int(run["id"].rsplit("/", 1)[1]))
        for request in answer["data"]["project"]["mergeRequests"]["nodes"]
        if not request["draft"]
        and (run := request["headPipeline"])
        and run["status"] == "FAILED"
        and run["sha"] == request["diffHeadSha"]
    ]


def rerun_if_stopped(request: str, pipeline: int, since: str, dry: bool) -> None:
    gate = stopped_by_main(pipeline)
    # Only a verdict from before the repair, so a gate that still says no is not rerun every two minutes.
    if gate is None or datetime.fromisoformat(gate["finished_at"]) >= datetime.fromisoformat(since):
        return
    if not dry:
        glab(f"pipelines/{gate['pipeline']['id']}/retry", method="POST")
    print(f"{'would rerun' if dry else 'rerun'} !{request}: main is repaired")


def rerun_stopped(dry: bool) -> None:
    """Rerun each merge request whose newest pipeline failed only because main was red when it started."""
    failed = failed_requests()
    since = repaired_at() if failed else None
    if since is None:
        return
    for request, pipeline in failed:
        try:
            rerun_if_stopped(request, pipeline, since, dry)
        except subprocess.SubprocessError as error:  # GitLab refused or is slow: the others still get their turn
            print(f"could not rerun !{request}: {type(error).__name__}")


def main(argv: list[str]) -> int:
    dry = argv == ["--dry-run"]
    if argv and not dry:
        print(__doc__)
        return 2
    # source=push leaves out the nightly schedule, which shares the queue.
    runs = glab("pipelines?ref=main&source=push&per_page=50")
    queued = sorted((run for run in runs if run["status"] == QUEUED), key=lambda run: run["id"])
    # One queue to deploy, one for the full suite. A pipeline is in at most one of them.
    thin_out([run for run in queued if untouched(run)], untouched, why_keep, dry)
    thin_out([run for run in queued if only_full_suite_left(run)], only_full_suite_left, lambda _run: None, dry)
    stop_nightly_on_red(dry)
    rerun_stopped(dry)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
