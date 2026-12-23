"""Fail an MR gate while the default branch has no successful pipeline.

A red main would otherwise block the very merge request that repairs it. A merge request
labelled ``fixes-main`` passes this gate while main is red; every other job still has to
pass. The label is read when the pipeline is created, so add it before running the pipeline.

main mid-pipeline is not main red. When the newest main commit's pipeline is still running
(or not created yet, right after a merge), the gate walks back along main's first parents to
the newest commit whose main pipeline has finished, and that one decides. Before this, every
merge request whose pipeline started while main was building failed here and needed a whole
new pipeline (docs: .agents/reports/ci/pipeline-health-2026-11.md).

A cancelled pipeline is passed over the same way, but only behind a newer one that is still to
finish: scripts/main_queue.py cancels queued pipelines the newest one covers. With nothing newer
to decide, a cancelled pipeline still blocks. Cancelling a failing main pipeline by hand while a
newer one is queued therefore hides that failure until the newer one finishes.

Once a repair is merged the others carry on at once (Johnny, 2026-12-23): its own merge request passed CI, so
nobody waits for main's full suite. The merge commit says so with a ``Repairs-Main: !<mr>`` line. If main's
pipeline for it then fails, main is red again. See docs/main-repair.md.
"""

import json
import os
import re
import ssl
import sys
import time
from http.client import HTTPSConnection
from urllib.parse import quote, urlsplit

FIX_LABEL = "fixes-main"
REPAIR = re.compile(r"^Repairs-Main: !\d+\s*$", re.MULTILINE)
# Statuses that mean "not decided yet". Anything else is a finished verdict.
IN_PROGRESS = {"created", "waiting_for_resource", "preparing", "pending", "running", "scheduled"}
# How many first-parent commits to walk back past in-progress or pipeline-less commits, and past those
# plus the cancelled ones (a busy day leaves many of those in a row).
MAX_WALK = 10
MAX_COMMITS = 60


# GitLab allows 100 requests a minute. Many merge requests rerun together after a repair, and a refused request
# must not be read as a red main.
WAITS = (15, 30, 45)


class GateError(Exception):
    pass


class BusyError(GateError):
    """GitLab refused or failed this time; asking again may work."""


def _repairs_main() -> bool:
    labels = os.environ.get("CI_MERGE_REQUEST_LABELS", "")
    return FIX_LABEL in {label.strip() for label in labels.split(",")}


def _commit(server_host, port, base_path, project_id, ref, job_token) -> dict:
    path = f"{base_path}/projects/{quote(project_id, safe='')}/repository/commits/{quote(ref, safe='')}"
    connection = HTTPSConnection(server_host, port, timeout=20, context=ssl.create_default_context())
    try:
        connection.request("GET", path, headers={"JOB-TOKEN": job_token})
        response = connection.getresponse()
        if response.status == 429 or response.status >= 500:
            raise BusyError(f"HTTP {response.status}")
        if response.status != 200:
            raise GateError(f"HTTP {response.status}")
        return json.load(response)
    except (OSError, TimeoutError, ValueError) as exc:
        raise GateError(str(exc)) from exc
    finally:
        connection.close()


def _commit_when_free(*where) -> dict:
    for wait in WAITS:
        try:
            return _commit(*where)
        except BusyError as exc:
            print(f"GitLab is busy ({exc}); asking again in {wait} seconds.")
            time.sleep(wait)
    return _commit(*where)


def _blocked(target: str) -> int:
    if _repairs_main():
        print(f"{target} is not green, but this merge request is labelled {FIX_LABEL!r}: allowed through to repair it.")
        return 0
    print(
        f"Merge blocked until the latest {target} pipeline succeeds. "
        f"If you are repairing it, label your merge request {FIX_LABEL!r}. If not, do nothing: this pipeline is "
        f"rerun once {target} is repaired. See docs/main-repair.md.",
        file=sys.stderr,
    )
    return 1


def main() -> int:
    try:
        api_url = os.environ["CI_API_V4_URL"]
        server_host = os.environ["CI_SERVER_HOST"]
        project_id = os.environ["CI_PROJECT_ID"]
        # Stacked MRs target feature branches, but the gate must always inspect main.
        target = os.environ["CI_DEFAULT_BRANCH"]
        job_token = os.environ["CI_JOB_TOKEN"]
    except KeyError as exc:
        print(f"Missing CI variable: {exc.args[0]}", file=sys.stderr)
        return 2

    parsed = urlsplit(api_url)
    if parsed.scheme != "https" or parsed.hostname != server_host or parsed.username:
        print("CI API must use HTTPS on the configured GitLab host.", file=sys.stderr)
        return 2
    base_path = parsed.path.rstrip("/")

    ref = target
    undecided = 0
    newer_to_come = False
    for step in range(MAX_COMMITS):
        try:
            commit = _commit_when_free(server_host, parsed.port, base_path, project_id, ref, job_token)
        except GateError as exc:
            print(f"Could not inspect {target} pipeline: {exc}", file=sys.stderr)
            return 1
        sha = commit.get("id")
        pipeline = commit.get("last_pipeline") or {}
        ours = pipeline.get("sha") == sha and pipeline.get("ref") == target
        status = pipeline.get("status") if ours else None
        label = "head" if step == 0 else f"head~{step}"
        print(f"{target} {label} {sha[:8] if isinstance(sha, str) else '?'}: pipeline {status or 'missing'}")
        if status == "success":
            if step:
                print(f"{target} head is still building; its newest finished pipeline is green, so this gate passes.")
            return 0
        if status in IN_PROGRESS:
            newer_to_come = True
        elif status is not None and not (status == "canceled" and newer_to_come):
            return _blocked(target)
        if REPAIR.search(commit.get("message") or ""):
            print(f"This merge repairs {target}, so other merge requests carry on while its pipeline runs.")
            return 0
        if status != "canceled":
            undecided += 1
            if undecided > MAX_WALK:
                break
        parents = commit.get("parent_ids") or []
        if not parents:
            break
        ref = parents[0]
    print(f"No finished {target} pipeline in the last {step + 1} commits.", file=sys.stderr)
    return _blocked(target)


if __name__ == "__main__":
    raise SystemExit(main())
