"""main runs ci/pipeline.yml twice: affected tests and deploy first, then the full suite in its own queue."""

from pathlib import Path

import yaml

from tests.test_ci_nightly_e2e import SCHEDULE, _pipeline

ROOT = Path(__file__).resolve().parents[1]
PUSH = {"CI_COMMIT_REF_NAME": "main", "BIZE_PIPELINE_SOURCE": "push", "BIZE_COMMIT_BEFORE_SHA": "a" * 40}
AFTER_BUILD = {"docker_build_publish", "deploy_test", "cd_e2e", "promote_test_stable", "rollback_test_on_failure"}
CHILD = yaml.safe_load((ROOT / "ci/pipeline.yml").read_text())
PARENT = yaml.safe_load((ROOT / ".gitlab-ci.yml").read_text())


def test_the_second_lane_runs_only_the_long_jobs_and_the_first_never_does():
    assert set(_pipeline(**PUSH, BIZE_LANE="tests")) == {"unit_tests", "perf_baseline"}
    assert not {"unit_tests", "perf_baseline"} & set(_pipeline(**PUSH))
    assert set(_pipeline(**SCHEDULE, BIZE_LANE="tests")) == {"unit_tests", "perf_baseline"}


def test_every_blocking_job_of_the_first_lane_must_pass_before_the_build():
    needs = {need if isinstance(need, str) else need["job"] for need in CHILD["docker_build_publish"]["needs"]}
    blocking = {name for name, may_fail in _pipeline(**PUSH).items() if may_fail is not True}
    assert blocking - AFTER_BUILD == needs


def test_a_job_that_does_not_always_run_is_an_optional_need():
    optional = {need["job"] for need in CHILD["docker_build_publish"]["needs"] if isinstance(need, dict)}
    conditional = {
        name
        for name in _pipeline(**PUSH)
        if any("changes" in rule and "$CI_DEFAULT_BRANCH" in rule["if"] for rule in CHILD[name].get("rules") or [])
    }
    assert optional == conditional == {"pulse_go"}


def test_main_is_green_only_after_the_full_suite_which_waits_for_the_deploy_in_its_own_queue():
    lane = PARENT["ci_main_tests"]
    assert lane["needs"] == ["ci_main"] and lane["variables"] == {"BIZE_LANE": "tests"}
    assert lane["resource_group"] == "ci-main-tests" and lane["interruptible"] is False
    assert "allow_failure" not in lane and "allow_failure" not in PARENT["ci_main"]
    assert _pipeline(**PUSH, BIZE_LANE="tests")["unit_tests"] is False


def test_a_full_run_in_the_first_lane_is_recorded_like_the_second():
    full = next(step for step in CHILD["unit_tests"]["script"] if "pytest tests/" in step)
    assert full in CHILD["affected_tests"]["script"]
    assert '--exit-status "${PYTEST_STATUS:-0}"' in full
    # TARGETED is set only when something narrower than the full suite was chosen.
    assert '[ -z "${TARGETED:-}" ]' in full
    assert '!= "tests/" ]; then TARGETED=1' in CHILD["affected_tests"]["script"][0]
