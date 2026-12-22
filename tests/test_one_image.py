"""Test and production run one image. It gets its production tag only after passing on test."""

import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = (ROOT / "Dockerfile.multi").read_text()
JOBS = yaml.safe_load((ROOT / "ci/pipeline.yml").read_text())
APP = re.split(r"(?m)^FROM ", DOCKERFILE.split("FROM web AS app\n", 1)[1], maxsplit=1)[0]


def _script(job: str) -> str:
    return "\n".join(JOBS[job]["script"])


@pytest.mark.parametrize(("environment", "port"), [("prod", 8000), ("test", 8001), ("", None)])
def test_the_health_check_calls_the_port_of_the_environment_it_runs_in(tmp_path, environment, port):
    command = re.search(r"HEALTHCHECK .*\\\n\s+CMD ((?:.*\\\n)*.*)", APP)[1].replace("\\\n", "")
    (tmp_path / "curl").write_text('#!/bin/sh\necho "$@"\n')
    (tmp_path / "curl").chmod(0o755)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "ENVIRONMENT": environment}
    done = subprocess.run(["sh", "-c", command], env=env, capture_output=True, text=True)
    if port is None:
        assert done.returncode == 1 and not done.stdout
    else:
        assert done.returncode == 0 and done.stdout.split()[-1] == f"https://localhost:{port}/healthcheck"
        # The committed file: CI's test job rewrites the port in its working copy (ci/setup_database.sh).
        config = subprocess.run(
            ["git", "show", f"HEAD:app/config/{environment}.ini"], cwd=ROOT, capture_output=True, text=True, check=True
        )
        assert f"port = {port}\n" in config.stdout


def test_the_app_image_is_built_once_and_names_no_environment():
    assert not re.search(r"(?m)^\s*ENV\s+ENVIRONMENT\b", APP)
    assert "AS test" not in DOCKERFILE and "AS production" not in DOCKERFILE
    build = _script("docker_build_publish")
    assert build.count("--target app ") == build.count("--target mcp ") == 1
    assert build.count('--label "$COMMIT_LABEL"') == 2
    assert 'COMMIT_LABEL="org.opencontainers.image.revision=$CI_COMMIT_SHA"' in build


def test_only_the_job_after_the_browser_check_makes_production_tags():
    makers = {
        name
        for name, job in JOBS.items()
        if isinstance(job, dict)
        and re.search(r"(?m)^(?!.*pulse).*:prod-\$CI_COMMIT_SHORT_SHA", str(job.get("script")).replace("\\n", "\n"))
    }
    assert makers == {"promote_test_stable"}
    assert JOBS["promote_test_stable"]["needs"] == ["cd_e2e"]
    promote = _script("promote_test_stable")
    assert "docker build" not in promote
    assert "for image in app mcp; do" in promote


@pytest.mark.parametrize(
    ("running", "ok"),
    [
        ({"workflow-engine-test": "sha256:app", "workflow-engine-mcp-test": "sha256:mcp"}, True),
        ({"workflow-engine-test": "sha256:rolled-back", "workflow-engine-mcp-test": "sha256:mcp"}, False),
        ({"workflow-engine-test": "sha256:app", "workflow-engine-mcp-test": "sha256:older"}, False),
        ({"workflow-engine-mcp-test": "sha256:mcp"}, False),
    ],
)
def test_the_check_passes_only_when_test_runs_this_commits_images(tmp_path, running, ok):
    images = {"reg/app:test-abc": "sha256:app", "reg/mcp:test-abc": "sha256:mcp"}
    cases = "\n".join(f'"{name}") echo "{value}" ;;' for name, value in {**images, **running}.items())
    docker = tmp_path / "docker"
    docker.write_text(f'#!/bin/bash\ncase "${{@: -1}}" in\n{cases}\n*) exit 1 ;;\nesac\n')
    docker.chmod(0o755)
    command = ["bash", str(ROOT / "ci/assert_on_test.sh"), "reg", "abc"]
    done = subprocess.run(command, env={"PATH": f"{tmp_path}:/usr/bin:/bin"}, capture_output=True, text=True)
    assert (done.returncode == 0) is ok, done.stderr


def test_a_retried_job_cannot_promote_an_image_that_is_not_on_test():
    """After a rollback, a retried cd_e2e would test the old app and promote_test_stable would tag the new one."""
    check = 'ci/assert_on_test.sh "$CI_REGISTRY_IMAGE" "$CI_COMMIT_SHORT_SHA"'
    browser, promote = _script("cd_e2e"), _script("promote_test_stable")
    assert browser.index(check) < browser.index("uv run pytest") < browser.rindex(check)
    assert promote.index(check) < promote.index("docker tag")
    assert "docker pull" not in promote  # a pull could swap in other bytes after the check
