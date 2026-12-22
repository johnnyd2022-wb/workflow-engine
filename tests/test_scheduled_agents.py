"""code-scout and findings-sweep: the board rules and the timer runners' spend gates.

The board rules (three new findings a run, no duplicates, three attempts then the founder)
live in scripts/wb_findings.py so they hold whatever the agent decides; these tests pin
them without a database by stubbing the board calls. The runner tests pin the order that
keeps cost down: quota, then the two-agent limit, then the board, and only then a model.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


wbf = _load("wb_findings")
sa = _load("scheduled_agent")
fsr = _load("findings_sweep_run")
csr = _load("code_scout_run")


# --- finding identity and duplicate detection ------------------------------------------


def test_task_id_is_dated_and_slugged():
    tid = wbf.task_id("CRM export reads invoices from every org!", datetime(2026, 12, 22, 8, 15))
    assert tid == "SCOUT-20261222-CRM-EXPORT-READS-INVOICES-FROM-EVERY-ORG"


def test_task_id_slug_is_bounded():
    assert len(wbf.task_id("x" * 200, datetime(2026, 1, 1))) <= len("SCOUT-20260101-") + 40


def test_fingerprint_ignores_case_and_spacing():
    assert wbf.fingerprint_line(" Security:A.py:fn:X ") == wbf.fingerprint_line("security:a.py:fn:x")


def test_same_files_and_similar_title_is_a_probable_duplicate():
    existing = {
        "id": "PERF-1",
        "title": "Stock value read makes one query per inventory item",
        "files": ["app/core/backend/inventory_value.py"],
        "notes": "",
    }
    score = wbf.similarity(
        "Stock value read runs one query per inventory item", ["app/core/backend/inventory_value.py:40"], existing
    )
    assert wbf.is_probable_duplicate(score)


def test_shared_file_alone_is_not_a_duplicate():
    """A big service file holds many problems; the same file is weak evidence."""
    existing = {"id": "X", "title": "Invoice totals ignore credit notes", "files": ["app/crm/service.py"], "notes": ""}
    score = wbf.similarity("Export route reads another org's contacts", ["app/crm/service.py"], existing)
    assert not wbf.is_probable_duplicate(score)


def test_the_same_title_in_other_files_must_be_explained():
    """The same problem in another file may be a new finding, but the scout has to say so
    (--not-duplicate-of): a wrong refusal costs one sentence, a duplicate costs a run."""
    existing = {"id": "X", "title": "Missing org filter on export", "files": ["app/a.py"], "notes": ""}
    assert wbf.is_probable_duplicate(wbf.similarity("Missing org filter on export", ["app/b.py"], existing))


def test_a_loosely_related_title_in_other_files_is_not_a_duplicate():
    existing = {"id": "X", "title": "Missing org filter on the invoice export", "files": ["app/a.py"], "notes": ""}
    score = wbf.similarity("Contacts page has no empty state", ["app/b.py"], existing)
    assert not wbf.is_probable_duplicate(score)


def test_file_named_only_in_notes_still_counts():
    existing = {"id": "X", "title": "Missing org filter on export", "files": [], "notes": "see app/a.py:12"}
    assert wbf.is_probable_duplicate(wbf.similarity("Missing org filter on export", ["app/a.py"], existing))


def test_least_recent_area_prefers_never_scouted_then_oldest():
    areas = ["crm", "hub", "inventory"]
    assert wbf.least_recent_area(areas, {"crm": "2026-12-20"}) == "hub"
    seen = {"crm": "2026-12-20", "hub": "2026-12-18", "inventory": "2026-12-21"}
    assert wbf.least_recent_area(areas, seen) == "hub"


def test_pickable_qualifies_columns_with_the_alias():
    sql = wbf.pickable("c")
    assert "c.status = 'todo'" in sql and "c.owner = :'agent'" in sql and "c.heartbeat_at" in sql


# --- `add`: the three-a-run cap and the duplicate refusals -----------------------------


@pytest.fixture
def board(monkeypatch, tmp_path):
    """A fake board: existing tasks, fingerprints taken, and what `add` wrote."""
    state = {"tasks": [], "fingerprints": {}, "found": 0, "inserted": [], "events": []}
    monkeypatch.setattr(wbf, "all_tasks", lambda: state["tasks"])
    monkeypatch.setattr(wbf, "found_this_run", lambda run: state["found"])
    monkeypatch.setattr(wbf, "fingerprint_owner", lambda fp: state["fingerprints"].get(wbf.fingerprint_line(fp)))
    monkeypatch.setattr(wbf, "psql", lambda sql, params=None: state["inserted"].append(params) or "")
    monkeypatch.setattr(wbf, "log_event", lambda *a: state["events"].append(a))
    body = tmp_path / "body.md"
    body.write_text(
        "**Where:** app/a.py:10\n**What happens:** another org's invoices are returned.\n"
        "**How it was confirmed:** scratch test against a private DB returned 2 rows.\n"
    )
    state["body"] = str(body)
    return state


def _add(board, *extra, title="Export reads invoices from every org", files="app/a.py", fp="security:a:x"):
    return wbf.main(
        [
            "add",
            "--run",
            "r1",
            "--area",
            "security",
            "--title",
            title,
            "--files",
            files,
            "--fingerprint",
            fp,
            "--body-file",
            board["body"],
            *extra,
        ]
    )


def test_add_files_a_todo_task_with_its_fingerprint(board):
    assert _add(board) == 0
    params = board["inserted"][0]
    assert params["id"].startswith("SCOUT-")
    assert params["priority"] == str(wbf.AREA_PRIORITY["security"])
    assert "fingerprint: security:a:x" in params["notes"]
    assert board["events"][0][1:3] == (wbf.SCOUT, "found")


def test_add_refuses_a_fourth_finding_in_one_run(board):
    board["found"] = wbf.MAX_NEW_PER_RUN
    assert _add(board) == 4
    assert board["inserted"] == []


def test_add_refuses_a_taken_fingerprint_in_any_status(board):
    board["fingerprints"][wbf.fingerprint_line("security:a:x")] = "SCOUT-OLD"
    assert _add(board, title="Completely different words") == 3
    assert board["inserted"] == []


def test_add_refuses_a_near_match_unless_told_how_it_differs(board):
    board["tasks"] = [
        {
            "id": "OLD",
            "status": "dropped",
            "title": "Export reads invoices from every org",
            "files": ["app/a.py"],
            "notes": "",
        }
    ]
    assert _add(board) == 3
    assert board["inserted"] == []
    assert _add(board, "--not-duplicate-of", "OLD: that was the PDF export, this is CSV") == 0
    assert "not a duplicate of: OLD" in board["inserted"][0]["notes"]


def test_add_refuses_a_finding_without_evidence(board, tmp_path):
    thin = tmp_path / "thin.md"
    thin.write_text("bad")
    board["body"] = str(thin)
    assert _add(board) == 2


def test_add_refuses_an_unknown_area(board):
    rc = wbf.main(
        [
            "add",
            "--run",
            "r",
            "--area",
            "style",
            "--title",
            "t",
            "--files",
            "a.py",
            "--fingerprint",
            "f",
            "--body-file",
            board["body"],
        ]
    )
    assert rc == 2


def test_three_attempts_send_a_task_to_the_founder(monkeypatch):
    calls = []
    monkeypatch.setattr(wbf, "query_json", lambda sql, params=None: [{"id": "SCOUT-X", "n": 3}])
    monkeypatch.setattr(wbf, "set_status", lambda *a, **k: calls.append(a))
    assert wbf.escalate_exhausted(wbf.SWEEP) == ["SCOUT-X"]
    assert calls[0][:2] == ("SCOUT-X", "blocked_founder")


# --- the two-agent limit ---------------------------------------------------------------


def _touch(path: Path, age: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}")
    t = time.time() - age
    os.utime(path, (t, t))


def test_working_sessions_counts_recent_transcripts_only(tmp_path):
    claude, codex = tmp_path / "claude", tmp_path / "codex"
    _touch(claude / "proj" / "busy.jsonl", 60)
    _touch(claude / "proj" / "idle.jsonl", 3600)
    _touch(claude / "proj" / "busy" / "subagents" / "agent-1.jsonl", 60)  # part of "busy"
    _touch(codex / "2026" / "12" / "22" / "rollout-x.jsonl", 30)
    assert sa.working_sessions(roots=(claude, codex)) == ["busy", "rollout-x"]


def test_budget_reads_the_real_ladder():
    """Unstubbed: the runners call this first, so it has to import and answer."""
    result = sa.budget()
    assert isinstance(result["items"], int) and result["why"]


def test_two_working_sessions_is_too_busy(monkeypatch):
    monkeypatch.setattr(sa, "working_sessions", lambda: ["a", "b"])
    assert sa.too_busy()[0]
    monkeypatch.setattr(sa, "working_sessions", lambda: ["a"])
    assert not sa.too_busy()[0]


# --- findings_sweep_run: spend gates ---------------------------------------------------


@pytest.fixture
def sweep(monkeypatch, tmp_path):
    state = {"calls": [], "budget": 2, "busy": False, "open": 2, "picked": None}
    monkeypatch.setattr(fsr, "LOG_PATH", tmp_path / "run-log.jsonl")
    monkeypatch.setattr(fsr.sa, "budget", lambda: {"items": state["budget"], "why": "test"})
    monkeypatch.setattr(fsr.sa, "too_busy", lambda: (state["busy"], "test"))
    monkeypatch.setattr(fsr.shutil, "which", lambda name: "/usr/bin/claude")
    monkeypatch.setattr(fsr, "cut_worktree", lambda slug: state["calls"].append("worktree") or (tmp_path, "chore/b"))
    monkeypatch.setattr(fsr, "cleanup", lambda path, branch: None)

    def board(args):
        state["calls"].append(args[0])
        if args[0] == "open":
            return {"open": state["open"], "items": [{"id": f"SCOUT-{i}"} for i in range(state["open"])]}
        picked = state["picked"] if state["picked"] is not None else [{"id": "SCOUT-1", "title": "t", "area": "bug"}]
        return {"picked": picked, "escalated": []}

    monkeypatch.setattr(fsr, "board", board)
    monkeypatch.setattr(fsr, "run", lambda cmd, **k: state["calls"].append(cmd) or (0, "", ""))
    return state


def _launched(calls):
    return [c for c in calls if isinstance(c, list) and c and c[0] == "claude"]


def test_sweep_zero_budget_spends_nothing(sweep):
    sweep["budget"] = 0
    assert fsr.main([]) == 0
    assert sweep["calls"] == []


def test_sweep_stands_down_when_two_agents_are_working(sweep):
    sweep["busy"] = True
    assert fsr.main([]) == 0
    assert sweep["calls"] == []


def test_sweep_with_nothing_on_the_board_spends_nothing(sweep):
    sweep["open"] = 0
    assert fsr.main([]) == 0
    assert "pick" not in sweep["calls"] and not _launched(sweep["calls"])


def test_sweep_dry_run_claims_nothing(sweep):
    assert fsr.main(["--dry-run"]) == 0
    assert "pick" not in sweep["calls"] and not _launched(sweep["calls"])


def test_sweep_claims_then_launches_with_the_claimed_ids(sweep):
    assert fsr.main([]) == 0
    assert sweep["calls"].index("pick") < sweep["calls"].index(_launched(sweep["calls"])[0])
    cmd = _launched(sweep["calls"])[0]
    assert "SCOUT-1" in cmd[2]
    assert cmd[cmd.index("--permission-mode") + 1] == "auto"


def test_sweep_does_not_launch_when_nothing_could_be_claimed(sweep):
    sweep["picked"] = []
    assert fsr.main([]) == 0
    assert not _launched(sweep["calls"])


# --- code_scout_run: spend gates and what it hands the scout ---------------------------


@pytest.fixture
def scout(monkeypatch, tmp_path):
    state = {
        "calls": [],
        "budget": 2,
        "busy": False,
        "last": {"head": "abc1234", "at": "2026-12-21T19:15:00", "run": "old"},
        "recorded": False,
    }
    monkeypatch.setattr(csr, "LOG_PATH", tmp_path / "run-log.jsonl")
    monkeypatch.setattr(csr.sa, "budget", lambda: {"items": state["budget"], "why": "test"})
    monkeypatch.setattr(csr.sa, "too_busy", lambda: (state["busy"], "test"))
    monkeypatch.setattr(csr.shutil, "which", lambda name: "/usr/bin/claude")
    monkeypatch.setattr(
        csr.sa, "cut_worktree", lambda slug, branch=True: state["calls"].append(("worktree", branch)) or (tmp_path, "")
    )
    monkeypatch.setattr(csr.sa, "cleanup", lambda path, branch: state["calls"].append("cleanup"))

    def board(args):
        state["calls"].append(args[0])
        if args[0] == "next-area":
            return "app/features/crm"
        if args[0] == "last-run":
            return json.dumps(state["last"])
        if args[0] == "record-run":
            state["recorded"] = True
        return ""

    def run(cmd, **k):
        state["calls"].append(cmd)
        if cmd[:2] == ["git", "rev-parse"]:
            return 0, "def5678", ""
        return 0, "", ""

    monkeypatch.setattr(csr, "board", board)
    monkeypatch.setattr(csr, "run", run)
    return state


def test_scout_zero_budget_spends_nothing(scout):
    scout["budget"] = 0
    assert csr.main([]) == 0
    assert scout["calls"] == []


def test_scout_stands_down_when_two_agents_are_working(scout):
    scout["busy"] = True
    assert csr.main([]) == 0
    assert scout["calls"] == []


def test_scout_launches_read_only_on_the_next_area_and_new_commits(scout):
    assert csr.main([]) == 0
    assert ("worktree", False) in scout["calls"]  # detached: nothing to push
    cmd = _launched(scout["calls"])[0]
    prompt = cmd[2]
    assert "app/features/crm" in prompt and "abc1234..HEAD" in prompt and "at most 3" in prompt
    assert cmd[cmd.index("--permission-mode") + 1] == "auto"
    assert "cleanup" in scout["calls"]


def test_scout_records_the_run_when_the_agent_did_not(scout):
    """Otherwise tomorrow's change window and area rotation would not move on."""
    assert csr.main([]) == 0
    assert scout["recorded"]


def test_scout_area_rotation_covers_features_and_shared_code():
    found = csr.areas()
    assert "app/features/crm" in found and "app/core" in found
    assert all(not a.split("/")[-1].startswith(("_", ".")) for a in found)
