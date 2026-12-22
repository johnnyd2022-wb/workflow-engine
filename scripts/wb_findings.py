#!/usr/bin/env python3
"""The WB board side of the scheduled code scout and the findings sweep.

Two scheduled agents share one worklist, the WB board (`work.tasks` in bize_dev):

    code-scout (08:15)      looks at the code for NEW problems and files at most three
                            board tasks a run, each `SCOUT-<date>-<slug>`, status `todo`
    findings-sweep (09:15)  claims `SCOUT-` tasks off the board, fixes them, opens one MR

Everything either agent does to the board goes through this script, so the rules that
matter hold whatever the agent decides:

  * the scout cannot file a fourth task in one run (`add` refuses);
  * the scout cannot file a task the board already has: the same fingerprint, or the
    same files with a similar title (`add` refuses unless the agent names the near
    match and says why it differs);
  * the sweep cannot retry one task forever: a third failed attempt moves the task to
    `blocked_founder` with the reason, instead of being picked again tomorrow.

    python3 scripts/wb_findings.py similar --title "..." --files a.py,b.py
    python3 scripts/wb_findings.py add --run R --area security --title "..." \\
        --files a.py --fingerprint "security:a.py:fn:missing-org-filter" --body-file f.md
    python3 scripts/wb_findings.py record-run --run R --areas crm --head <sha>
    python3 scripts/wb_findings.py next-area --areas crm,inventory,...
    python3 scripts/wb_findings.py open                       # pickable SCOUT- tasks
    python3 scripts/wb_findings.py pick --limit 2             # claim for findings-sweep
    python3 scripts/wb_findings.py release|escalate|drop --id SCOUT-... --why "..."

Stdlib only, no app imports: the timers run this before, and independently of, the app.
The board is reached the way `wb` reaches it (docker exec psql); set WB_PSQL to override.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
from datetime import datetime
from typing import Any

SCOUT = "code-scout"
SWEEP = "findings-sweep"
ID_PREFIX = "SCOUT-"

# The founder's rule: at most three new things a run. Enforced here, not in the prompt.
MAX_NEW_PER_RUN = 3
# A third failed attempt at the same task means it needs a person, not a fourth try.
MAX_ATTEMPTS = 3
# A claim older than this with no heartbeat is a dead run; the task can be picked again.
STALE_CLAIM_HOURS = 3

AREAS = ("security", "bug", "ux", "performance")
# Lower runs first, matching work.claim()'s ORDER BY priority. Board default is 50.
AREA_PRIORITY = {"security": 15, "bug": 25, "performance": 35, "ux": 35}

DEFAULT_PSQL = (
    "docker exec -i workflow-engine-terraform-state-db-1 "
    "psql -X -q -At -U bize_dev_admin -d bize_dev -v ON_ERROR_STOP=1"
)

STOPWORDS = frozenset(
    "a an and are as at be by can could does for from has have in into is it its may not "
    "of on or so that the their them then there this to was when where which while with "
    "without".split()
)


class BoardError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# pure helpers (unit-tested without a database)
# ---------------------------------------------------------------------------


def slugify(text: str, limit: int = 40) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:limit].rstrip("-") or "finding"


def task_id(title: str, now: datetime | None = None) -> str:
    now = now or datetime.now().astimezone()  # the founder's date (NZ), not UTC's
    return f"{ID_PREFIX}{now:%Y%m%d}-{slugify(title)}".upper()


def tokens(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9_]+", (text or "").lower())
    return {w for w in words if len(w) > 2 and w not in STOPWORDS}


def norm_path(path: str) -> str:
    path = path.strip().split(":", 1)[0]  # drop a :line suffix
    return path[2:] if path.startswith("./") else path


def similarity(title: str, files: list[str], task: dict[str, Any]) -> float:
    """0..1: how likely `task` already describes the finding (title + files).

    Shared files alone are weak evidence (a big service file holds many problems) and a
    similar title alone is weak too (every tenant bug says "org"). Both together is a
    probable duplicate, which is what the threshold in `is_probable_duplicate` wants.
    """
    mine = tokens(title)
    theirs = tokens(f"{task.get('title') or ''} {(task.get('notes') or '')[:400]}")
    words = len(mine & theirs) / len(mine) if mine else 0.0
    my_files = {norm_path(f) for f in files if f.strip()}
    their_files = {norm_path(f) for f in task.get("files") or []}
    their_files |= {norm_path(m) for m in re.findall(r"[\w./-]+\.(?:py|js|html|css|sql)\b", task.get("notes") or "")}
    shared = bool(my_files & their_files)
    return round(0.6 * words + (0.4 if shared else 0.0), 3)


def is_probable_duplicate(score: float) -> bool:
    return score >= 0.6


def rank_similar(title: str, files: list[str], tasks: list[dict[str, Any]], limit: int = 8) -> list[dict[str, Any]]:
    scored = []
    for t in tasks:
        s = similarity(title, files, t)
        if s >= 0.3:
            scored.append({**t, "score": s, "probable_duplicate": is_probable_duplicate(s)})
    scored.sort(key=lambda t: (-t["score"], t["id"]))
    return scored[:limit]


def fingerprint_line(fingerprint: str) -> str:
    return f"fingerprint: {fingerprint.strip().lower()}"


def least_recent_area(areas: list[str], last_seen: dict[str, str]) -> str:
    """The area scouted longest ago; never-scouted areas first, then in the given order."""
    never = [a for a in areas if a not in last_seen]
    if never:
        return never[0]
    return min(areas, key=lambda a: (last_seen[a], areas.index(a)))


# ---------------------------------------------------------------------------
# board access
# ---------------------------------------------------------------------------


def psql(sql: str, params: dict[str, str] | None = None) -> str:
    """Run SQL on the board. Values go in as psql variables (`:'name'`), which psql
    quotes itself, so titles and evidence with quotes or semicolons are safe."""
    argv = shlex.split(os.environ.get("WB_PSQL", DEFAULT_PSQL))
    for key, value in (params or {}).items():
        argv += ["-v", f"{key}={value}"]
    proc = subprocess.run(argv, input=sql, capture_output=True, text=True, timeout=60, check=False)
    if proc.returncode != 0:
        raise BoardError(proc.stderr.strip() or f"psql exited {proc.returncode}")
    return proc.stdout.strip()


def query_json(sql: str, params: dict[str, str] | None = None) -> list[dict[str, Any]]:
    out = psql(f"SELECT coalesce(json_agg(q), '[]') FROM ({sql}) q;", params)
    return json.loads(out or "[]")


def all_tasks() -> list[dict[str, Any]]:
    # Every status, dropped and merged included: a finding that was fixed, or judged not
    # real, must not come back as new.
    return query_json("SELECT id, title, area, status, files, left(coalesce(notes,''), 4000) AS notes FROM work.tasks")


def fingerprint_owner(fingerprint: str) -> str | None:
    rows = query_json(
        "SELECT id FROM work.tasks WHERE position(:'fp' in lower(coalesce(notes,''))) > 0 LIMIT 1",
        {"fp": fingerprint_line(fingerprint)},
    )
    return rows[0]["id"] if rows else None


def found_this_run(run: str) -> int:
    rows = query_json(
        "SELECT count(*) AS n FROM work.events WHERE actor = :'actor' AND kind = 'found' AND body = :'run'",
        {"actor": SCOUT, "run": f"run={run}"},
    )
    return int(rows[0]["n"])


def log_event(task: str | None, actor: str, kind: str, body: str) -> None:
    psql(
        "INSERT INTO work.events(task_id, actor, kind, body) VALUES (nullif(:'task',''), :'actor', :'kind', :'body');",
        {"task": task or "", "actor": actor, "kind": kind, "body": body},
    )


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------


def cmd_similar(args: argparse.Namespace) -> int:
    files = [f for f in (args.files or "").split(",") if f.strip()]
    print(json.dumps(rank_similar(args.title, files, all_tasks()), indent=1))
    return 0


def cmd_add(args: argparse.Namespace) -> int:
    if args.area not in AREAS:
        print(f"refused: area must be one of {', '.join(AREAS)}", file=sys.stderr)
        return 2
    body = open(args.body_file, encoding="utf-8").read().strip() if args.body_file else sys.stdin.read().strip()
    if len(body) < 80:
        print("refused: the body needs the evidence (where, what happens, how it was confirmed)", file=sys.stderr)
        return 2
    files = [norm_path(f) for f in args.files.split(",") if f.strip()]
    if not files:
        print("refused: name at least one file the problem is in", file=sys.stderr)
        return 2

    done = found_this_run(args.run)
    if done >= MAX_NEW_PER_RUN:
        print(f"refused: this run already filed {done} task(s); the cap is {MAX_NEW_PER_RUN}", file=sys.stderr)
        return 4

    owner = fingerprint_owner(args.fingerprint)
    if owner:
        print(f"refused: duplicate of {owner} (same fingerprint)", file=sys.stderr)
        return 3
    near = [t for t in rank_similar(args.title, files, all_tasks()) if t["probable_duplicate"]]
    if near and not args.not_duplicate_of:
        ids = ", ".join(f"{t['id']} [{t['status']}] {t['title'][:70]}" for t in near)
        print(
            f"refused: probable duplicate of {ids}. Read those tasks; if this is genuinely different, "
            "pass --not-duplicate-of '<ids>: <how it differs>'",
            file=sys.stderr,
        )
        return 3

    tid = task_id(args.title)
    notes = f"{body}\n\n{fingerprint_line(args.fingerprint)}\nfound by {SCOUT} run {args.run}"
    if args.not_duplicate_of:
        notes += f"\nnot a duplicate of: {args.not_duplicate_of}"
    priority = args.priority if args.priority is not None else AREA_PRIORITY[args.area]
    psql(
        "INSERT INTO work.tasks(id, title, area, priority, status, files, notes) "
        "VALUES (:'id', :'title', :'area', :'priority'::int, 'todo', string_to_array(:'files', ','), :'notes');",
        {
            "id": tid,
            "title": args.title,
            "area": args.area,
            "priority": str(priority),
            "files": ",".join(files),
            "notes": notes,
        },
    )
    log_event(tid, SCOUT, "found", f"run={args.run}")
    print(json.dumps({"id": tid, "filed_this_run": done + 1, "cap": MAX_NEW_PER_RUN}))
    return 0


def cmd_record_run(args: argparse.Namespace) -> int:
    body = json.dumps(
        {"run": args.run, "areas": args.areas.split(","), "head": args.head, "filed": args.filed, "note": args.note}
    )
    log_event(None, SCOUT, "scout-run", body)
    return 0


def last_runs(limit: int = 60) -> list[dict[str, Any]]:
    rows = query_json(
        "SELECT body, at FROM work.events WHERE actor = :'actor' AND kind = 'scout-run' ORDER BY at DESC LIMIT "
        + str(int(limit)),
        {"actor": SCOUT},
    )
    out = []
    for r in rows:
        try:
            out.append({**json.loads(r["body"]), "at": r["at"]})
        except (json.JSONDecodeError, TypeError):
            continue
    return out


def cmd_last_run(args: argparse.Namespace) -> int:
    runs = last_runs(1)
    print(json.dumps(runs[0] if runs else {}))
    return 0


def cmd_next_area(args: argparse.Namespace) -> int:
    areas = [a for a in args.areas.split(",") if a]
    seen: dict[str, str] = {}
    for run in reversed(last_runs()):
        for a in run.get("areas") or []:
            seen[a] = run["at"]
    print(least_recent_area(areas, seen))
    return 0


def pickable(t: str = "") -> str:
    """SQL condition: a task the sweep may take. `todo`, or its own claim from a run that died."""
    a = f"{t}." if t else ""
    return (
        f"({a}status = 'todo' OR ({a}status = 'claimed' AND {a}owner = :'agent' "
        f"AND coalesce({a}heartbeat_at, {a}updated_at) < now() - interval '{STALE_CLAIM_HOURS} hours'))"
    )


def escalate_exhausted(agent: str) -> list[str]:
    """Tasks this agent has already tried MAX_ATTEMPTS times go to the founder, once."""
    rows = query_json(
        f"SELECT t.id, count(e.id) AS n FROM work.tasks t JOIN work.events e "
        f"ON e.task_id = t.id AND e.actor = :'agent' AND e.kind = 'attempt' "
        f"WHERE t.id LIKE '{ID_PREFIX}%' AND {pickable('t')} GROUP BY t.id HAVING count(e.id) >= {MAX_ATTEMPTS}",
        {"agent": agent},
    )
    for r in rows:
        why = f"{r['n']} attempts by {agent} did not reach an MR: needs a person to look"
        set_status(r["id"], "blocked_founder", agent, why)
    return [r["id"] for r in rows]


def set_status(tid: str, status: str, actor: str, why: str, *, owner: str | None = None) -> None:
    psql(
        "UPDATE work.tasks SET status = :'status', owner = nullif(:'owner',''), heartbeat_at = now() WHERE id = :'id';",
        {"status": status, "owner": owner or "", "id": tid},
    )
    log_event(tid, actor, "note", f"{status}: {why}")


def cmd_open(args: argparse.Namespace) -> int:
    rows = query_json(
        f"SELECT id, title, area, priority, status FROM work.tasks WHERE id LIKE '{ID_PREFIX}%' AND {pickable()} "
        "ORDER BY priority, created_at",
        {"agent": args.agent},
    )
    print(json.dumps({"open": len(rows), "items": rows}, indent=1))
    return 0


def cmd_pick(args: argparse.Namespace) -> int:
    escalated = escalate_exhausted(args.agent)
    out = psql(
        f"""
        WITH u AS (
        UPDATE work.tasks t SET status = 'claimed', owner = :'agent', claimed_at = now(), heartbeat_at = now()
        WHERE t.id IN (
            SELECT c.id FROM work.tasks c
            WHERE c.id LIKE '{ID_PREFIX}%' AND {pickable("c")}
              AND NOT EXISTS (SELECT 1 FROM work.tasks d WHERE d.id = ANY(c.depends_on)
                              AND d.status NOT IN ('merged','dropped'))
            ORDER BY c.priority, c.created_at FOR UPDATE SKIP LOCKED LIMIT {int(args.limit)})
        RETURNING t.id, t.title, t.area, t.priority, t.files, t.notes, t.created_at)
        SELECT coalesce(json_agg(u ORDER BY u.priority, u.created_at), '[]') FROM u;
        """,
        {"agent": args.agent},
    )
    rows = json.loads(out or "[]")
    for r in rows:
        log_event(r["id"], args.agent, "attempt", f"claimed by {args.agent} for today's run")
    print(json.dumps({"picked": rows, "escalated": escalated}, indent=1))
    return 0


def cmd_release(args: argparse.Namespace) -> int:
    set_status(args.id, "todo", args.agent, args.why)
    return 0


def cmd_escalate(args: argparse.Namespace) -> int:
    set_status(args.id, "blocked_founder", args.agent, args.why)
    return 0


def cmd_drop(args: argparse.Namespace) -> int:
    set_status(args.id, "dropped", args.agent, args.why)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("similar", help="board tasks that may already describe a finding")
    s.add_argument("--title", required=True)
    s.add_argument("--files", default="")
    s.set_defaults(fn=cmd_similar)

    s = sub.add_parser("add", help="file one new finding (scout only)")
    s.add_argument("--run", required=True)
    s.add_argument("--area", required=True)
    s.add_argument("--title", required=True)
    s.add_argument("--files", required=True)
    s.add_argument("--fingerprint", required=True)
    s.add_argument("--priority", type=int)
    s.add_argument("--body-file")
    s.add_argument("--not-duplicate-of")
    s.set_defaults(fn=cmd_add)

    s = sub.add_parser("record-run", help="note what a scout run covered")
    s.add_argument("--run", required=True)
    s.add_argument("--areas", required=True)
    s.add_argument("--head", required=True)
    s.add_argument("--filed", type=int, default=0)
    s.add_argument("--note", default="")
    s.set_defaults(fn=cmd_record_run)

    s = sub.add_parser("last-run")
    s.set_defaults(fn=cmd_last_run)

    s = sub.add_parser("next-area", help="the area scouted longest ago")
    s.add_argument("--areas", required=True)
    s.set_defaults(fn=cmd_next_area)

    for name, fn in (("open", cmd_open), ("pick", cmd_pick)):
        s = sub.add_parser(name)
        s.add_argument("--agent", default=SWEEP)
        if name == "pick":
            s.add_argument("--limit", type=int, required=True)
        s.set_defaults(fn=fn)

    for name, fn in (("release", cmd_release), ("escalate", cmd_escalate), ("drop", cmd_drop)):
        s = sub.add_parser(name)
        s.add_argument("--id", required=True)
        s.add_argument("--why", required=True)
        s.add_argument("--agent", default=SWEEP)
        s.set_defaults(fn=fn)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except BoardError as exc:
        print(f"board error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
