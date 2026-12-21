"""The nightly schedule runs every test, skips none, and must never deploy.

A pipeline schedule on main matches every main job, so without an opt-out the nightly run would
rebuild and redeploy the test environment every night. The jobs live in the child pipeline
(ci/pipeline.yml); their opt-out is the `*nightly_never` rule, which must come first.
"""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
NIGHTLY = '$E2E_NIGHTLY == "1"'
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
        assert '$BIZE_PIPELINE_SOURCE == "schedule"' in body and NIGHTLY in body
        # Warn-only until the first green nightly: a red schedule pipeline is main's head pipeline,
        # which main_green would read as "main is red" and block every MR on it.
        assert "allow_failure: true" in body
    # The Pulse build runs there for nightly_e2e, so it must not turn that pipeline red either.
    assert f"    - if: {NIGHTLY}\n      allow_failure: true\n" in _jobs()["pulse_go"]


def _pytest_commands(name: str) -> list[str]:
    script = yaml.safe_load((ROOT / "ci" / "pipeline.yml").read_text())[name]["script"]
    return [line for line in script if "uv run pytest" in line]


def test_the_nightly_runs_every_test_file():
    """Each file a job leaves out of its main run is named in one of its other runs."""
    e2e, unit = _pytest_commands("nightly_e2e"), _pytest_commands("nightly_unit")
    assert re.search(r"pytest tests/e2e/(\s|$)", e2e[0])
    assert re.search(r"pytest tests/(\s|$)", unit[0])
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
