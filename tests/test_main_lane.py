"""main deploys after the tests affected since the last commit that passed everything, else after the full suite."""

import json
import subprocess

import pytest

from scripts import check_main_tested, main_lane


class Runs:
    """tia.runs, newest first: (sha, failed tests)."""

    def __init__(self, *runs):
        self.runs = runs

    def execute(self, sql, params):
        assert "ref = 'main'" in sql and "ORDER BY id DESC" in sql
        self.row = next(((failed,) for sha, failed in self.runs if sha == params[0]), None)

    def fetchone(self):
        return self.row


@pytest.fixture
def lane(monkeypatch):
    def start(plan, *runs):
        asked = []
        monkeypatch.setattr(main_lane.tia, "newest_ancestor_run", lambda *_: (7, runs[0][0]) if runs else (None, None))
        monkeypatch.setattr(main_lane.tia, "plan", lambda _cur, base, head: asked.append((base, head)) or plan)
        return Runs(*runs), asked

    return start


def _plan(decision, tests, paths=("docs/x.md",), **reasons):
    return {"decision": decision, "tests": tests, "paths": list(paths), "reasons": reasons}


def test_only_the_affected_tests_run_counted_from_the_last_full_pass(lane):
    cur, asked = lane(_plan("select", ["tests/test_a.py::test_x"]), ("base", 0))
    assert main_lane.targets(cur, "head")[0] == ["tests/test_a.py::test_x"]
    assert asked == [("base", "head")]


@pytest.mark.parametrize("runs", [[], [("base", 2), ("older", 0)]])
def test_after_a_failed_or_missing_full_run_everything_runs(lane, runs):
    cur, _ = lane(_plan("select", ["tests/test_a.py"]), *runs)
    assert main_lane.targets(cur, "head")[0] == ["tests/"]


def test_a_change_that_can_affect_everything_runs_everything(lane):
    """The path rules would narrow it on a merge request; before a deploy they may not."""
    plan = _plan("full", ["tests/"], ["app/core/db/migrations/versions/x.py"], full=["global input"])
    cur, _ = lane(plan, ("base", 0))
    assert main_lane.targets(cur, "head")[0] == ["tests/"]


def test_the_path_rules_add_their_tests_and_browser_tests_are_left_to_the_deployed_check(lane, monkeypatch):
    cur, _ = lane(_plan("select", ["tests/test_a.py", "tests/e2e/test_b.py"], ["app/x.py"]), ("base", 0))
    monkeypatch.setattr(main_lane.rules, "select", lambda _paths: {"tests": ["tests/test_rule.py", "tests/e2e/c.py"]})
    assert sorted(main_lane.targets(cur, "head")[0]) == ["tests/test_a.py", "tests/test_rule.py"]


def test_nothing_changed_since_the_pass_runs_nothing(lane):
    cur, _ = lane(_plan("none", [], []), ("base", 0))
    assert main_lane.targets(cur, "head")[0] == []


def test_without_the_database_everything_runs_and_nothing_counts_as_passed(monkeypatch, tmp_path):
    def down():
        raise main_lane.tia.UnavailableError("database unreachable")

    monkeypatch.setattr(main_lane.tia, "connect", down)
    out = tmp_path / "targets"
    assert main_lane.main(["targets", "--head", "h", "--out", str(out)]) == 0
    assert out.read_text() == "tests/\n"
    assert main_lane.main(["passed", "--sha", "h"]) == 1


@pytest.mark.parametrize(("failed", "code"), [(0, 0), (3, 1), (None, 1)])
def test_the_full_suite_is_skipped_only_for_a_commit_that_passed_it(monkeypatch, failed, code):
    cur = Runs() if failed is None else Runs(("a", failed))
    monkeypatch.setattr(main_lane, "ask", lambda question: question(cur))
    assert main_lane.main(["passed", "--sha", "a"]) == code


def test_a_run_that_crashed_outside_a_test_is_not_recorded_as_a_pass():
    ok, bad = ["passed", 0.1], ["failed", 0.1]
    assert main_lane.tia.failures({"t": ok}, 0) == 0
    assert main_lane.tia.failures({"t": ok}, 1) == 1
    assert main_lane.tia.failures({"t": ok, "u": bad, "v": bad}, 1) == 2


def test_a_commit_passed_only_if_its_newest_full_run_did():
    assert main_lane.passed(Runs(("a", 0)), "a")
    assert not main_lane.passed(Runs(("a", 1), ("a", 0)), "a")
    assert not main_lane.passed(Runs(("a", 0)), "b")


@pytest.mark.parametrize(
    ("runs", "code"),
    [
        ([{"id": 1, "sha": "abc", "status": "success"}], 0),
        ([{"id": 2, "sha": "abc", "status": "running"}, {"id": 1, "sha": "abc", "status": "success"}], 1),
        ([{"id": 1, "sha": "abc", "status": "failed"}], 1),
        ([{"id": 1, "sha": "other", "status": "success"}], 1),
        ([], 1),
        ({"message": "401 Unauthorized"}, 1),
    ],
)
def test_production_needs_a_whole_green_pipeline_for_that_commit(monkeypatch, runs, code):
    done = subprocess.CompletedProcess([], 0, stdout=json.dumps(runs))
    monkeypatch.setattr(check_main_tested.subprocess, "run", lambda *_, **__: done)
    assert check_main_tested.main(["abc"]) == code


def test_production_is_refused_when_gitlab_cannot_be_asked(monkeypatch):
    def missing(*_, **__):
        raise FileNotFoundError("glab")

    monkeypatch.setattr(check_main_tested.subprocess, "run", missing)
    assert check_main_tested.main(["abc"]) == 1
