"""scripts/socket_gate.sh: known malware stops the deploy; Socket being down only warns."""

import os
import subprocess
from pathlib import Path

import pytest

from tests.test_ci_main_lanes import CHILD

ROOT = Path(__file__).resolve().parents[1]

# Answers the repository scan and the known-bad scan with the exit codes the test gives.
SOCKETCLI = """#!/bin/sh
echo "$@" >> "$CALLS"
case "$*" in
  *socket-self-check*) cat requirements.txt >> "$CALLS"; exit "$SELF_CHECK" ;;
esac
exit "$SCAN"
"""


def run_gate(tmp_path, scan=0, self_check=1, pip=0):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("socketcli", SOCKETCLI), ("pip", f'#!/bin/sh\necho "pip $@" >> "$CALLS"\nexit {pip}\n')):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    calls = tmp_path / "calls"
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "CALLS": str(calls),
        "SCAN": str(scan),
        "SELF_CHECK": str(self_check),
        "CI_PROJECT_NAME": "workflow-engine",
        "CI_COMMIT_REF_NAME": "main",
        "CI_COMMIT_SHA": "abc",
    }
    result = subprocess.run(
        ["bash", str(ROOT / "scripts/socket_gate.sh")], cwd=tmp_path, env=env, capture_output=True, text=True
    )
    return result, calls.read_text().splitlines()


@pytest.mark.parametrize(
    ("answers", "code", "message"),
    [
        ({}, 0, ""),
        ({"scan": 1}, 1, "Socket blocks a package in uv.lock"),
        ({"scan": 3}, 3, "the packages were not checked"),
        ({"self_check": 0}, 3, "let known malware through"),
        ({"self_check": 3}, 3, "did not finish"),
        ({"pip": 1}, 3, "could not be installed"),
    ],
    ids=["clean", "malware", "socket-down", "misses-malware", "self-check-down", "no-scanner"],
)
def test_only_a_blocked_package_fails_the_job(tmp_path, answers, code, message):
    result, _ = run_gate(tmp_path, **answers)
    assert result.returncode == code, result.stderr
    assert message in result.stderr


def test_everything_locked_is_judged_and_the_known_bad_packages_are_only_named(tmp_path):
    _, calls = run_gate(tmp_path)
    scan = next(c for c in calls if "--repo workflow-engine" in c)
    assert "--strict-blocking" in scan and "--ignore-commit-files" in scan
    assert "lightning==2.6.2" in calls
    installs = [c for c in calls if c.startswith("pip ")]
    assert len(installs) == 1 and "socketsecurity==" in installs[0]


def test_the_job_blocks_the_build_on_everything_but_a_warning():
    assert CHILD["socket_security"]["allow_failure"] == {"exit_codes": [3]}
    assert "socket_security" in CHILD["docker_build_publish"]["needs"]
