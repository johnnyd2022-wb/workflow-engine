"""relevant_tests hands pytest one target per line, and a target can contain spaces.

Test impact analysis selects individual node IDs, and a parametrised ID can hold spaces, e.g.
``...ignores_letter_case[wildflower-Whistlebird Gin 44% - WILDFLOWER - 700ml trade]``. Splitting
the target file on spaces shredded such an ID into ``Gin``, ``44%``, ``-`` ...; pytest answered
"file or directory not found: Gin", collected 0 items and failed the job, for any MR whose diff
made that test relevant (seen on MR !542, which only touched the code the test covers).

These run the job's own shell lines (with /tmp redirected), so a rewrite of them is held to the
same contract.
"""

import os
import re
import subprocess
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TARGETS = "/tmp/relevant-pytest-targets"
ARGS = "/tmp/pytest-args"
SPACED_ID = (
    "tests/test_sales_traceability.py::test_reconcile_contains_mapping_ignores_letter_case"
    "[wildflower-Whistlebird Gin 44% - WILDFLOWER - 700ml trade]"
)


def conversion_lines() -> list[str]:
    """The relevant_tests shell lines that rewrite the target files, in the order they run."""
    text = (ROOT / "ci" / "pipeline.yml").read_text()
    job = text[text.index("\nrelevant_tests:") : text.index("\nmr_e2e:")]
    return [
        line.strip()
        for line in job.splitlines()
        if not line.strip().startswith("#") and re.search(r"\b(tr|sed)\b", line) and (TARGETS in line or ARGS in line)
    ]


def run(lines: list[str], targets: str, tmp_path: Path) -> list[str]:
    (tmp_path / "relevant-pytest-targets").write_text(targets)
    for line in lines:
        subprocess.run(["bash", "-c", line.replace("/tmp/", f"{tmp_path}/")], check=True, cwd=tmp_path)
    return (tmp_path / "pytest-args").read_text().splitlines()


def test_a_selected_test_id_containing_spaces_reaches_pytest_whole(tmp_path):
    # What tia.py writes: one node ID per line. Only the last line runs after it replaces the file.
    targets = f"{SPACED_ID}\ntests/test_crm.py\n"

    assert run(conversion_lines()[-1:], targets, tmp_path) == [SPACED_ID, "tests/test_crm.py"]


def test_path_rules_output_still_becomes_one_target_per_line(tmp_path):
    """[CONTROL] What select_relevant_tests.py prints: paths on one line, separated by spaces."""
    targets = "tests/test_crm.py tests/test_xero_sync_service.py\n"

    assert run(conversion_lines(), targets, tmp_path) == ["tests/test_crm.py", "tests/test_xero_sync_service.py"]


def test_job_runtime_gates_follow_the_final_tia_targets(tmp_path):
    text = (ROOT / "ci" / "pipeline.yml").read_text()
    job = text[text.index("\nrelevant_tests:") : text.index("\nmr_e2e:")]
    (tmp_path / "relevant-pytest-targets").write_text(
        "tests/test_ci_health.py\ntests/e2e/test_session_expiry.py::test_expiry[with spaces]\n"
    )
    gates = [line.strip()[3:-6] for line in job.splitlines() if "--needs-" in line]
    assert len(gates) == 5  # database, Node, browser, server, cleanup
    for gate in gates:
        result = subprocess.run(["bash", "-c", gate.replace("/tmp/", f"{tmp_path}/")], cwd=ROOT, capture_output=True)
        assert result.returncode == (1 if "--needs-node" in gate else 0), result.stderr


def _run_test_step(tmp_path, targets, *, exits=None):
    """The job's own last script step, with ``uv`` replaced by a recorder. Returns (exit code, pytest runs)."""
    text = (ROOT / "ci" / "pipeline.yml").read_text()
    job = text[text.index("\nrelevant_tests:") : text.index("\n  after_script:", text.index("\nrelevant_tests:"))]
    head = "    - &targets_run |\n"
    step = textwrap.dedent(job[job.index(head) + len(head) :])
    (tmp_path / "relevant-pytest-targets").write_text("\n".join(targets) + "\n")
    cases = " ".join(f"{group}) exit {code};;" for group, code in (exits or {}).items())
    stub = tmp_path / "bin" / "uv"
    stub.parent.mkdir()
    # Called as: uv run pytest @<file> -v [-n 6]
    stub.write_text(
        f"""#!/bin/bash
echo "$(basename "$3") ${{*:5}}" >> {tmp_path}/runs
case "$(basename "$3")" in {cases} *) exit 0;; esac
"""
    )
    stub.chmod(0o755)
    done = subprocess.run(
        ["bash", "-ec", step.replace("/tmp/", f"{tmp_path}/")],
        cwd=ROOT,
        env={**os.environ, "PATH": f"{stub.parent}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
    )
    runs = {}
    for line in (tmp_path / "runs").read_text().splitlines():
        name, _, options = line.partition(" ")
        runs[name] = ((tmp_path / name).read_text().splitlines(), options.strip())
    return done.returncode, runs


MANY = [f"tests/test_crm.py::test_{n}" for n in range(60)]
BROWSER = "tests/e2e/test_session_expiry.py::test_expiry[with spaces]"
LIVE = "tests/test_login_2fa_flow.py"


def test_one_browser_test_does_not_make_the_rest_run_one_at_a_time(tmp_path):
    code, runs = _run_test_step(tmp_path, [BROWSER, *MANY, LIVE])

    assert code == 0
    assert runs == {"pytest-alone": ([BROWSER, LIVE], ""), "pytest-parallel": (MANY, "-n 6")}


@pytest.mark.parametrize("failing", ["pytest-alone", "pytest-parallel"])
def test_a_failure_in_either_group_fails_the_job_and_both_still_run(tmp_path, failing):
    code, runs = _run_test_step(tmp_path, [BROWSER, *MANY], exits={failing: 1})

    assert code == 1
    assert len(runs) == 2


def test_the_full_suite_still_runs_on_six_workers(tmp_path):
    assert _run_test_step(tmp_path, ["tests/"]) == (0, {"pytest-parallel": (["tests/"], "-n 6")})


def test_a_small_selection_stays_in_one_process(tmp_path):
    assert _run_test_step(tmp_path, ["tests/test_crm.py"]) == (0, {"pytest-parallel": (["tests/test_crm.py"], "")})


@pytest.mark.parametrize(
    ("alone", "parallel", "expected"),
    [(0, 5, 0), (5, 0, 0), (5, 5, 5), (1, 5, 1), (5, 1, 1), (2, 1, 2)],
)
def test_a_group_with_no_tests_passes_only_when_the_other_ran_and_passed(tmp_path, alone, parallel, expected):
    """pytest exits 5 when it collects nothing, e.g. a changed helper such as tests/live_csrf.py."""
    exits = {"pytest-alone": alone, "pytest-parallel": parallel}
    assert _run_test_step(tmp_path, [BROWSER, "tests/live_csrf.py"], exits=exits)[0] == expected


def test_a_lone_target_with_no_tests_still_fails(tmp_path):
    assert _run_test_step(tmp_path, ["tests/live_csrf.py"], exits={"pytest-parallel": 5})[0] == 5


def test_workers_that_ran_nothing_fail_the_job(tmp_path):
    """With -n, pytest exits 5 (not 4) when any target is stale, and runs none of the others."""
    code, runs = _run_test_step(tmp_path, [BROWSER, *MANY], exits={"pytest-parallel": 5})

    assert runs["pytest-parallel"][1] == "-n 6"
    assert code == 1
