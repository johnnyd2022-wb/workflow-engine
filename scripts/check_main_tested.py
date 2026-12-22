#!/usr/bin/env python3
"""Exit 0 only if main's whole pipeline passed for this commit, full test suite included.

main deploys to test before the full suite has run (docs/main-fast-lane.md), so the newest commit on main may
not be fully tested yet. scripts/run_prod.sh asks this before it does anything.

    python3 scripts/check_main_tested.py <sha>
"""

from __future__ import annotations

import json
import subprocess
import sys

PROJECT = "projects/whistlebird%2Fworkflow-engine"


def main(argv: list[str]) -> int:
    sha = argv[0]
    try:
        command = ["glab", "api", f"{PROJECT}/pipelines?ref=main&source=push&sha={sha}"]
        out = subprocess.run(command, capture_output=True, text=True, timeout=40, check=True).stdout
        runs = [run for run in json.loads(out) if run["sha"] == sha]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
        print(f"Could not read main's pipeline for {sha[:8]}: {type(error).__name__}", file=sys.stderr)
        return 1
    newest = max(runs, key=lambda run: run["id"], default=None)
    if newest and newest["status"] == "success":
        return 0
    state = newest["status"] if newest else "missing"
    print(f"main's pipeline for {sha[:8]} is {state}: the full test suite has not passed.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
