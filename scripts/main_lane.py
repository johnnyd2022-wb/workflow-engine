#!/usr/bin/env python3
"""What main must test before it deploys to test, and what it still has to test afterwards.

main deploys once the tests a change affects have passed; the full suite runs next, in its own queue
(docs/main-fast-lane.md). Both answers come from the recorded full runs (tia.runs, scripts/tia.py).

    main_lane.py targets --head SHA --out FILE   # pytest targets to run before the deploy, one per line
    main_lane.py passed --sha SHA                # exit 0 if this commit already passed the full suite

"Affected" is counted from the newest recorded full run that is part of this commit, not from the previous
merge: a change deployed since then, or one whose full run was skipped, is tested again. If that run failed,
or anything here is unavailable, the answer is the full suite.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import select_relevant_tests as rules  # noqa: E402
import tia  # noqa: E402

FULL = ["tests/"]


def passed(cur, sha: str) -> bool:
    cur.execute("SELECT failed FROM tia.runs WHERE ref = 'main' AND sha = %s ORDER BY id DESC LIMIT 1", (sha,))
    row = cur.fetchone()
    return row is not None and row[0] == 0


def targets(cur, head: str) -> tuple[list[str], str]:
    _, base = tia.newest_ancestor_run(cur, head)
    if base is None:
        return FULL, "no recorded full run is part of this commit"
    if not passed(cur, base):
        return FULL, f"the last full run, at {base[:8]}, failed"
    result = tia.plan(cur, base, head)
    if result["decision"] == "full":
        return FULL, "; ".join(result["reasons"]["full"])
    # The path rules add their hand-mapped tests, as they do on a merge request.
    chosen = tia.combine(result, rules.select(result["paths"])["tests"]) if result["paths"] else []
    # Not the browser tests: the merge request ran them, and cd_e2e opens the deployed app in a browser.
    chosen = [target for target in chosen if not target.startswith("tests/e2e")]
    return tia.order_pytest_targets(chosen), f"{len(chosen)} targets for the changes since {base[:8]}, which passed"


def ask(question):
    """question(cursor), or an exception if the records can't be read."""
    connection = tia.connect()
    try:
        with connection, connection.cursor() as cur:
            return question(cur)
    finally:
        connection.close()


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    select = commands.add_parser("targets")
    select.add_argument("--head", required=True)
    select.add_argument("--out", required=True, type=Path)
    commands.add_parser("passed").add_argument("--sha", required=True)
    args = parser.parse_args(argv)
    if args.command == "passed":
        try:
            done = ask(lambda cur: passed(cur, args.sha))
        except Exception as error:  # noqa: BLE001 - unknown means not tested
            print(f"main lane: could not read the recorded runs ({type(error).__name__}: {error})")
            return 1
        print(f"main lane: {args.sha[:8]} {'already passed' if done else 'has not passed'} the full suite")
        return 0 if done else 1
    try:
        chosen, why = ask(lambda cur: targets(cur, args.head))
    except Exception as error:  # noqa: BLE001 - never deploy on a guess: run everything
        chosen, why = FULL, f"selection failed ({type(error).__name__}: {error})"
    args.out.write_text("".join(f"{target}\n" for target in chosen))
    print(f"main lane: {'the full suite first: ' if chosen == FULL else ''}{why}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
