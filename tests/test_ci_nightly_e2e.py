"""The nightly schedule runs every test, skips none, and must never deploy.

A pipeline schedule on main matches every main job, so without an opt-out the nightly run would
rebuild and redeploy the test environment every night. The jobs live in the child pipeline
(ci/pipeline.yml); their opt-out is the `*nightly_never` rule, which must come first.
"""

import re
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
NIGHTLY = '$BIZE_PIPELINE_SOURCE == "schedule" && $E2E_NIGHTLY == "1"'
NIGHTLY_JOBS = ("nightly_e2e", "nightly_unit")


def _jobs() -> dict[str, str]:
    text = (ROOT / "ci" / "pipeline.yml").read_text()
    parts = re.split(r"(?m)^([A-Za-z_][\w-]*):\n", text)
    return {parts[i]: parts[i + 1] for i in range(1, len(parts) - 1, 2)}


def _excludes_nightly(body: str) -> bool:
    m = re.search(r"(?m)^  rules:\n    - (.*)\n", body)
    return bool(m) and m.group(1).split("#")[0].strip() == "*nightly_never"


def test_the_nightly_opt_out_rule_never_runs_the_job():
    text = (ROOT / "ci" / "pipeline.yml").read_text()
    anchor = re.search(r"(?m)^  - &nightly_never\n((?:    .*\n)+)", text)
    assert anchor and f"if: {NIGHTLY}" in anchor.group(1) and "when: never" in anchor.group(1)


def test_build_and_deploy_jobs_skip_the_nightly_pipeline():
    jobs = _jobs()
    shipping = [n for n, b in jobs.items() if re.search(r"(?m)^  stage: (build|deploy)\s*$", b)]
    assert {"deploy_test", "docker_build_publish", "cd_e2e", "promote_test_stable"} <= set(shipping)
    assert [n for n in shipping if not _excludes_nightly(jobs[n])] == []


def test_other_scheduled_jobs_skip_the_nightly_pipeline():
    jobs = _jobs()
    scheduled = [n for n, b in jobs.items() if n not in NIGHTLY_JOBS and re.search(r"(?m)^    - \*if_schedule\s*$", b)]
    assert scheduled, "expected renovate/lockfile_consistency to be schedule jobs"
    assert [n for n in scheduled if not _excludes_nightly(jobs[n])] == []


def test_nightly_jobs_run_only_on_their_schedule_and_only_warn():
    for name in NIGHTLY_JOBS:
        body = _jobs()[name]
        assert NIGHTLY in body
        # Warn-only until the first green nightly: a red schedule pipeline is main's head pipeline,
        # which main_green would read as "main is red" and block every MR on it.
        assert "allow_failure: true" in body


def _holds(condition: str, variables: dict[str, str]) -> bool:
    """A GitLab `if:` for the operators ci/pipeline.yml uses. An unknown form raises rather than guessing."""
    for term in condition.split("&&"):
        name, operator, value = re.fullmatch(r"\$(\w+)(?:\s*(==|!=|=~)\s*(.+))?", term.strip()).groups()
        actual = variables.get(name)
        if operator is None:
            held = bool(actual)
        elif operator == "=~":
            held = bool(re.search(value.strip("/"), actual or ""))
        else:
            wanted = None if value == "null" else variables.get(value[1:]) if value[0] == "$" else value.strip('"')
            held = (actual == wanted) is (operator == "==")
        if not held:
            return False
    return True


def _pipeline(**variables: str) -> dict[str, object]:
    """{job: may it fail?} for the jobs that pipeline runs, taking `changes:` as matched."""
    config = yaml.safe_load((ROOT / "ci" / "pipeline.yml").read_text())
    variables = {"CI_DEFAULT_BRANCH": "main", **variables}

    def resolved(name):
        job = dict(config[name])
        return {**resolved(job["extends"]), **job} if "extends" in job else job

    running = {}
    for name in config:
        if name.startswith(".") or not isinstance(config[name], dict) or not {"script", "extends"} & set(config[name]):
            continue
        job = resolved(name)
        rule = next((r for r in job["rules"] if _holds(r["if"], variables)), None)
        if rule and rule.get("when") != "never":
            running[name] = rule.get("allow_failure", job.get("allow_failure", False))
    return running


ZEROS = "0" * 40
SCHEDULE = {"CI_COMMIT_REF_NAME": "main", "BIZE_PIPELINE_SOURCE": "schedule", "BIZE_COMMIT_BEFORE_SHA": ZEROS}


def test_nothing_in_the_nightly_can_turn_main_red():
    """main_green reads the schedule pipeline as main's, so one blocking job there stops every merge."""
    nightly = _pipeline(**SCHEDULE, E2E_NIGHTLY="1")
    assert {*NIGHTLY_JOBS, "pulse_go", "uv_audit", "migration_reversibility"} <= set(nightly)
    assert {name for name, may_fail in nightly.items() if may_fail is not True} == set()


def test_pushes_to_main_and_merge_requests_still_block():
    push = _pipeline(CI_COMMIT_REF_NAME="main", BIZE_PIPELINE_SOURCE="push", BIZE_COMMIT_BEFORE_SHA="a" * 40)
    mr = _pipeline(CI_COMMIT_REF_NAME="x", CI_MERGE_REQUEST_IID="1", BIZE_PIPELINE_SOURCE="merge_request_event")
    for running in (push, mr):
        assert not set(NIGHTLY_JOBS) & set(running)
        assert not any(running[name] for name in ("ruff", "semgrep", "gitleaks", "migration_reversibility", "pulse_go"))
    assert push["affected_tests"] is False and push["deploy_test"] is False
    # The full suite blocks in main's second lane (tests/test_ci_main_lanes.py).
    lane = {"CI_COMMIT_REF_NAME": "main", "BIZE_PIPELINE_SOURCE": "push", "BIZE_COMMIT_BEFORE_SHA": "a" * 40}
    assert _pipeline(**lane, BIZE_LANE="tests")["unit_tests"] is False
    assert mr["relevant_tests"] is False and mr["mr_e2e"] is False


def test_the_nightly_flag_changes_nothing_outside_the_schedule():
    """The parent forwards every pipeline variable, so a push, MR or manual run can carry the flag."""
    for source, extra in (("push", {}), ("web", {}), ("merge_request_event", {"CI_MERGE_REQUEST_IID": "1"})):
        variables = {
            "CI_COMMIT_REF_NAME": "x" if extra else "main",
            "BIZE_PIPELINE_SOURCE": source,
            "BIZE_COMMIT_BEFORE_SHA": "a" * 40,
            **extra,
        }
        plain = _pipeline(**variables)
        # uv_audit may fail on exit code 3 alone; the flag must not widen that.
        assert plain["uv_audit"] == {"exit_codes": [3]}
        assert _pipeline(**variables, E2E_NIGHTLY="1") == plain


def _pytest_commands(name: str) -> list[str]:
    script = yaml.safe_load((ROOT / "ci" / "pipeline.yml").read_text())[name]["script"]
    return [line for line in script if "uv run pytest" in line]


def test_the_nightly_runs_every_test_file():
    """Each file a job leaves out of its main run is named in one of its other runs."""
    e2e, unit = _pytest_commands("nightly_e2e"), _pytest_commands("nightly_unit")
    assert re.search(r"pytest tests/e2e/(\s|$)", e2e[0])
    roots = re.search(r"pytest ((?:\S+/ )+)", unit[0]).group(1).split()
    tracked = subprocess.run(["git", "ls-files", "*.py"], cwd=ROOT, check=True, capture_output=True, text=True).stdout
    test_dirs = {re.sub(r"tests/.*", "tests/", path) for path in tracked.split() if re.search(r"(^|/)tests/", path)}
    assert set(roots) == test_dirs
    for commands, elsewhere in ((e2e, set()), (unit, {"tests/e2e"})):
        ignored = set(re.findall(r"--ignore=(\S+)", commands[0]))
        rerun = {path for command in commands[1:] for path in re.findall(r"(?<!=)\btests/\S+", command)}
        assert ignored == rerun | elsewhere
    # unit_tests would run beside nightly_unit and skip what it cannot reach.
    assert _excludes_nightly(_jobs()["unit_tests"])


def test_no_nightly_run_may_skip_or_filter_a_test():
    for name in NIGHTLY_JOBS:
        for command in _pytest_commands(name):
            assert "-p forbid_skips" in command and '-m ""' in command, command
            assert "PYTHONPATH=scripts" in command or name == "nightly_e2e"
    assert (
        yaml.safe_load((ROOT / "ci" / "pipeline.yml").read_text())["nightly_e2e"]["variables"]["PYTHONPATH"]
        == "scripts"
    )
