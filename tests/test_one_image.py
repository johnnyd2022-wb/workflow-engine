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
        assert f"port = {port}\n" in (ROOT / f"app/config/{environment}.ini").read_text()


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
