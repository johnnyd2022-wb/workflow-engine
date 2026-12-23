"""CI-ONE-PIPELINE: the runner runs at most one MR pipeline and one main pipeline at a time.

.gitlab-ci.yml (the parent) starts ci/pipeline.yml (the child, every CI job) through one trigger
job per queue, and that job holds a resource group until the whole child has finished. See
docs/ci-one-pipeline.md.
"""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
RESERVED = {"stages", "variables", "workflow", "default", "include", "image", "services", "cache"}
DEPLOY_CHAIN = {"docker_build_publish", "deploy_test", "cd_e2e", "promote_test_stable", "rollback_test_on_failure"}


def _load(path: str) -> dict:
    return yaml.safe_load((ROOT / path).read_text())


def _jobs(config: dict) -> dict[str, dict]:
    return {k: v for k, v in config.items() if k not in RESERVED and not k.startswith(".")}


def _resolved(config: dict, name: str) -> dict:
    """The job with `extends` applied (one level deep is all these files use, plus its own parent)."""
    job = dict(config[name])
    parent = job.pop("extends", None)
    if parent:
        base = _resolved(config, parent)
        # GitLab merges hashes such as `variables` key by key; everything else replaces the parent's.
        merged = {k: {**base[k], **v} for k, v in job.items() if isinstance(v, dict) and isinstance(base.get(k), dict)}
        return {**base, **job, **merged}
    return job


def test_the_parent_holds_only_the_gate_the_queue_triggers_and_terraform():
    parent = _load(".gitlab-ci.yml")
    assert set(_jobs(parent)) == {"main_green", "ci_mr", "ci_mr_repair", "ci_main", "ci_main_tests"}
    assert parent["include"] == [{"local": "terraform/ci.yml"}]


def test_each_trigger_holds_its_queue_until_the_child_finishes_and_mirrors_its_status():
    parent = _load(".gitlab-ci.yml")
    queues = {"ci_mr": "ci-mr", "ci_mr_repair": "ci-mr-repair", "ci_main": "ci-main", "ci_main_tests": "ci-main-tests"}
    for name, group in queues.items():
        job = _resolved(parent, name)
        assert job["resource_group"] == group
        # mirror: the trigger job (and so the MR's head pipeline) takes the child's exact status,
        # and the resource is not released before the child has finished.
        assert job["trigger"]["include"] == "ci/pipeline.yml"
        assert job["trigger"]["strategy"] == "mirror"
        # Schedule variables (E2E_NIGHTLY) only reach the child with pipeline_variables.
        assert job["trigger"]["forward"]["pipeline_variables"] is True
        assert job["variables"]["BIZE_PIPELINE_SOURCE"] == "$CI_PIPELINE_SOURCE"
        assert parent["stages"].index(job["stage"]) < parent["stages"].index("deploy")
    # Applied after main's tests and deploy, without waiting for the full suite that follows them.
    assert _load("terraform/ci.yml")["terraform_cloudflare_apply"]["needs"] == ["ci_main"]


def test_a_superseded_mr_pipeline_leaves_the_queue_but_main_never_does():
    parent = _load(".gitlab-ci.yml")
    assert parent["workflow"]["auto_cancel"]["on_new_commit"] == "interruptible"
    assert _resolved(parent, "ci_mr")["interruptible"] is True
    assert _resolved(parent, "ci_mr_repair")["interruptible"] is True
    assert _resolved(parent, "ci_main")["interruptible"] is False
    main_rule = next(r for r in parent["workflow"]["rules"] if r.get("if") == "$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH")
    assert main_rule["auto_cancel"]["on_new_commit"] == "none"


def test_main_and_mr_pipelines_go_to_different_queues():
    parent = _load(".gitlab-ci.yml")
    mr_rules = _resolved(parent, "ci_mr")["rules"]
    main_rules = _resolved(parent, "ci_main")["rules"]
    assert mr_rules[1] == {"if": '$CI_PIPELINE_SOURCE == "merge_request_event"'}
    assert main_rules[0] == {"if": '$CI_PIPELINE_SOURCE == "merge_request_event"', "when": "never"}
    assert "$CI_COMMIT_BRANCH != $CI_DEFAULT_BRANCH" in mr_rules[-1]["if"]
    assert main_rules[-1] == {"if": "$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH"}


def test_a_repair_of_main_has_its_own_queue_and_runs_the_same_checks():
    parent = _load(".gitlab-ci.yml")
    normal, repair = _resolved(parent, "ci_mr"), _resolved(parent, "ci_mr_repair")
    labelled = """$CI_PIPELINE_SOURCE == "merge_request_event" && $CI_MERGE_REQUEST_LABELS =~ /(^|,)fixes-main(,|$)/"""
    # Every merge request starts exactly one of the two.
    assert normal["rules"][0] == {"if": labelled, "when": "never"}
    assert repair["rules"] == [{"if": labelled}]
    assert repair["trigger"] == normal["trigger"] and repair["variables"] == normal["variables"]
    assert "allow_failure" not in repair


def test_a_red_main_stops_a_merge_request_before_it_takes_the_queue():
    parent = _load(".gitlab-ci.yml")
    gate = parent["main_green"]
    assert gate["script"] == ["python3 scripts/check_main_pipeline.py"] and gate["allow_failure"] is False
    assert gate["rules"] == [{"if": '$CI_PIPELINE_SOURCE == "merge_request_event"'}]
    assert "resource_group" not in gate
    # Optional, because a branch with no merge request has no gate.
    assert parent["ci_mr"]["needs"] == [{"job": "main_green", "optional": True}]
    assert parent["ci_mr_repair"]["needs"] == ["main_green"]
    # Asked again after the queue: main can go red during the wait, and this answer would be an hour old.
    again = _load("ci/pipeline.yml")["main_green"]
    assert again["script"] == gate["script"] and again["allow_failure"] is False and "needs" not in again


def test_child_jobs_never_read_the_pipeline_source_a_child_cannot_see():
    """In a child CI_PIPELINE_SOURCE is always parent_pipeline: `only: merge_requests` and
    `$CI_PIPELINE_SOURCE == "merge_request_event"` would silently drop every MR job."""
    text = (ROOT / "ci" / "pipeline.yml").read_text()
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert "CI_PIPELINE_SOURCE" not in code
    assert not re.search(r"(?m)^\s+(only|except):", code)


def test_every_child_changes_rule_names_its_base():
    """A child pipeline has no push event, so `changes:` without compare_to is always true."""
    child = _load("ci/pipeline.yml")
    checked = 0
    for name, job in _jobs(child).items():
        for rule in job.get("rules") or []:
            if "changes" in rule:
                assert "compare_to" in rule["changes"], name
                checked += 1
    assert checked >= 4


def test_the_child_never_takes_a_queue_lock_itself():
    """A child job in the parent's resource group would deadlock under oldest_first."""
    text = (ROOT / "ci" / "pipeline.yml").read_text()
    assert not re.search(r"resource_group:\s*ci-(mr|mr-repair|main|main-tests)\b", text)


def test_the_deploy_chain_is_never_interrupted_mid_deploy():
    child = _load("ci/pipeline.yml")
    assert child["default"]["interruptible"] is True
    for name in DEPLOY_CHAIN:
        assert child[name]["interruptible"] is False, name


def test_pytest_workers_stay_capped_per_job():
    text = (ROOT / "ci" / "pipeline.yml").read_text()
    workers = [int(n) for n in re.findall(r"-n (\d+)", text)]
    assert workers and max(workers) <= 8


def test_a_newer_main_merge_never_cancels_an_older_main_child():
    """GitLab's auto-cancel judges each older pipeline on the ref by its OWN on_new_commit,
    child pipelines included; the parent's `none` does not protect the child. Without this the
    child defaults to `conservative` and is cancelled mid-test by the next merge to main."""
    child = _load("ci/pipeline.yml")
    workflow = child["workflow"]
    assert workflow["auto_cancel"]["on_new_commit"] == "interruptible"
    main_rule = workflow["rules"][0]
    assert main_rule["if"] == "$CI_COMMIT_REF_NAME == $CI_DEFAULT_BRANCH && $CI_MERGE_REQUEST_IID == null"
    assert main_rule["auto_cancel"]["on_new_commit"] == "none"
    # Workflow rules gate pipeline creation: the last rule must let every other child run.
    assert workflow["rules"][-1] == {"when": "always"}


def test_tia_records_main_runs_under_the_ref_a_child_always_has():
    """tia.py select reads runs WHERE ref = 'main'; CI_COMMIT_REF_NAME is set in every child,
    CI_COMMIT_BRANCH is not guaranteed there."""
    script = "\n".join(_load("ci/pipeline.yml")["unit_tests"]["script"])
    assert '--ref "$CI_COMMIT_REF_NAME"' in script
