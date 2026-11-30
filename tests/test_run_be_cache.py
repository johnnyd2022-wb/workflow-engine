"""scripts/run_be_cache.sh: be-cache's container (wb PERF-CACHE, docs/be-cache.md).

Runs the real script against tests/test_run_valkey.py's fake docker. be-cache must be its own container
(never valkey-<target>, which holds rate-limit counts), on the app's network with no published port
(loopback only for local), from the pinned image, with no persistence, a memory cap and LRU eviction,
the password never on a command line, and nothing ever removed.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_run_valkey import FAKE_DOCKER, _assert_nothing_destructive
from tests.valkey_support import VALKEY_IMAGE

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "run_be_cache.sh"
PASSWORD = "canary-be-cache-password"


@pytest.fixture
def run(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(f"#!{sys.executable}\n" + FAKE_DOCKER)
    docker.chmod(0o755)
    for name in ("python3", "uv", "keepassxc-cli"):
        (bin_dir / name).write_text("#!/bin/sh\nexit 1\n")
        (bin_dir / name).chmod(0o755)
    state = tmp_path / "state.json"

    def _run(
        target="test",
        *,
        containers=None,
        password=PASSWORD,
        networks=("workflow-observability", "workflow-engine-prod"),
    ):
        state.write_text(
            json.dumps({"calls": [], "containers": containers or {}, "networks": list(networks), "new_healthy": True})
        )
        env = {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "HOME": str(tmp_path),
            "FAKE_STATE": str(state),
            "BE_CACHE_HEALTH_ATTEMPTS": "3",
            "BE_CACHE_HEALTH_INTERVAL": "0",
        }
        if password is not None:
            env["BE_CACHE_PASSWORD"] = password
        out = subprocess.run(["bash", str(SCRIPT), target], env=env, capture_output=True, text=True, timeout=60)
        return out, json.loads(state.read_text())

    return _run


@pytest.mark.parametrize(
    "target,name,network,publish",
    [
        ("test", "be-cache-test", "workflow-observability", None),
        ("prod", "be-cache-prod", "workflow-engine-prod", None),
        ("local", "be-cache-local", "be-cache-local", "127.0.0.1:6390:6379"),
    ],
)
def test_a_missing_instance_is_created_separately_from_the_rate_limit_valkey(run, target, name, network, publish):
    out, state = run(target)
    assert out.returncode == 0, out.stderr
    (call,) = [c for c in state["calls"] if c[0] == "run"]
    assert call[call.index("--name") + 1] == name and not name.startswith("valkey-")
    assert call[call.index("--network") + 1] == network
    assert VALKEY_IMAGE in call
    published = [call[i + 1] for i, x in enumerate(call) if x == "-p"]
    assert published == ([publish] if publish else [])
    assert "-v" not in call  # no volume: nothing in it is worth keeping
    assert call[call.index("--memory") + 1] == "128m"
    script = call[-1]
    for setting in (
        r"save \"\"\n",
        r"appendonly no\n",
        r"maxmemory %s\n",
        r"maxmemory-policy allkeys-lru\n",
        r"maxclients 256\n",
    ):
        assert setting in script, setting  # exact lines: "save 60 1" or "noeviction" must not pass
    assert PASSWORD not in " ".join(" ".join(c) for c in state["calls"])
    assert PASSWORD not in out.stdout + out.stderr
    assert state["envs"][-1]["REDISCLI_AUTH"] == PASSWORD  # by name in the environment only
    _assert_nothing_destructive(state)


def test_a_healthy_instance_is_left_alone(run):
    out, state = run(containers={"be-cache-test": {"running": True, "password": PASSWORD, "healthy": True}})
    assert out.returncode == 0 and "already up" in out.stdout
    assert not [c for c in state["calls"] if c[0] in ("run", "start")]


def test_another_password_fails_and_touches_nothing(run):
    out, state = run(containers={"be-cache-test": {"running": True, "password": "other", "healthy": True}})
    assert out.returncode == 1 and "different password" in out.stderr
    _assert_nothing_destructive(state)


def test_no_password_stops_before_docker(run):
    out, state = run(password=None)
    assert out.returncode == 1 and "No BE_CACHE_PASSWORD" in out.stderr
    assert state["calls"] == []


def test_usage(run):
    out, _ = run("staging")
    assert out.returncode == 2


def test_the_image_matches_the_rate_limit_valkey_pin():
    pins = re.findall(r"^IMAGE=(\S+)", SCRIPT.read_text(), flags=re.M)
    valkey_pins = re.findall(r"^IMAGE=(\S+)", (ROOT / "scripts/run_valkey.sh").read_text(), flags=re.M)
    assert pins == valkey_pins == [VALKEY_IMAGE]


def test_the_deploy_scripts_start_be_cache_only_with_its_password_and_never_fail_on_it():
    prod = (ROOT / "scripts/run_prod.sh").read_text()
    assert "resolve_be_cache_password prod" in prod
    assert 'APP_ARGS=("${SECRET_ENV[@]}" -e VALKEY_PASSWORD "${BE_CACHE_ARGS[@]}"' in prod
    block = prod[prod.index("resolve_be_cache_password prod") : prod.index("backup_file=")]
    assert "exit" not in block  # be-cache is optional: its failure must not stop a deploy
    test_sh = (ROOT / "scripts/run_test.sh").read_text()
    assert "bash scripts/run_be_cache.sh test" in test_sh and "APP_ARGS+=(-e BE_CACHE_PASSWORD)" in test_sh


def _resolve(env: dict, target: str = "test") -> str:
    script = (
        f'source "{ROOT}/scripts/deploy_common.sh"; resolve_be_cache_password {target}; printf %s "$BE_CACHE_PASSWORD"'
    )
    out = subprocess.run(
        ["bash", "-c", script],
        env={"PATH": "/usr/bin:/bin", **env},
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    assert out.returncode == 0, out.stderr
    return out.stdout


def test_the_password_resolver_uses_the_ci_variable_for_test_only():
    assert _resolve({"BE_CACHE_PASSWORD_TEST": "ci-only"}) == "ci-only"
    assert _resolve({"BE_CACHE_PASSWORD_TEST": "ci-only"}, target="prod") == ""
    assert _resolve({"BE_CACHE_PASSWORD": "explicit", "BE_CACHE_PASSWORD_TEST": "ci-only"}) == "explicit"


@pytest.mark.parametrize("bad", ["PROTECTED", "two words", "export X=y", "a\nb"])
def test_the_password_resolver_rejects_what_is_not_a_password(bad):
    assert _resolve({"BE_CACHE_PASSWORD": bad}) == ""


def test_the_ci_test_deploy_starts_be_cache_optionally_and_passes_the_password_by_name():
    script = (ROOT / "scripts/deploy_test_simple.sh").read_text()
    block = script[script.index("resolve_be_cache_password test") : script.index("# Build and run Docker container")]
    assert 'run_be_cache.sh" test' in block and "exit" not in block  # optional: never stops the deploy
    assert 'if [ -n "$BE_CACHE_READY" ]; then\n    DOCKER_RUN_ARGS+=(-e BE_CACHE_PASSWORD)' in script
    assert "BE_CACHE_PASSWORD=" not in script.replace("BE_CACHE_PASSWORD_TEST", "")  # never by value


def test_a_failing_be_cache_never_stops_the_test_deploy():
    test_sh = (ROOT / "scripts/run_test.sh").read_text()
    block = test_sh[test_sh.index("resolve_be_cache_password test") : test_sh.index("== Migrations")]
    assert "if bash scripts/run_be_cache.sh test; then" in block  # set -e cannot abort on its failure
