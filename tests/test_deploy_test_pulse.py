"""deploy_test_simple.sh starts Pulse, the real-time service, as pulse-test once the app is healthy (PULSE-DEPLOY).

Pulse is optional: pages poll without it, so a missing secret, a failed pull, a failed start or an unhealthy Pulse
never fails the deploy, never rolls the app back and never stops the MCP step. Runs the real deploy script with a
fake docker on PATH (the harness in test_deploy_test_mcp.py). The CI wiring (the image build and the third
argument) is read from ci/pipeline.yml, as tests/test_mcp_deploy_wiring.py does for MCP.
"""

from __future__ import annotations

import re
import stat
import subprocess
from pathlib import Path

import yaml

from tests.test_deploy_test_mcp import APP_REF, MCP_REF, _app_probe, _deploy

ROOT = Path(__file__).resolve().parents[1]
PULSE_REF = "registry.example/pulse:test-abc"
SECRET = "pulse-secret-canary-" + "s" * 24  # 44 bytes: over Pulse's 32-byte minimum
DSN = "postgres://workflow_rw:dsn-canary-5e1f@host.docker.internal:8401/workflow-engine-test"
# How CD supplies them: CI/CD variables scoped to the test environment.
PULSE_ENV = {"PULSE_TICKET_SECRET_TEST": SECRET, "PULSE_DATABASE_URL_TEST": DSN}


def _runs(log, name):
    return [i for i, line in enumerate(log) if line.startswith("docker run") and f"--name {name} " in line]


def _env_for(tmp_path, name):
    path = tmp_path / "env.log"
    lines = path.read_text().splitlines() if path.exists() else []
    return [line.split(" | ", 1)[1] for line in lines if f"--name {name} " in line]


def _app_run(log):
    return next(line for line in log if line.startswith("docker run -d --name workflow-engine-test "))


def test_pulse_is_pulled_and_started_from_the_given_image_after_the_app_is_healthy(tmp_path):
    out, log = _deploy(tmp_path, APP_REF, MCP_REF, PULSE_REF, extra_env=PULSE_ENV)
    assert out.returncode == 0, out.stdout + out.stderr
    assert f"docker pull {PULSE_REF}" in log
    (run,) = _runs(log, "pulse-test")
    assert run > _app_probe(log)
    line = log[run]
    assert line.endswith(f" {PULSE_REF}")
    assert "--network workflow-observability" in line
    assert "--restart unless-stopped" in line
    # :8090 inside (the README's port, pulse-test:8090 on the network); loopback only on the host, for the tunnel.
    assert "-p 127.0.0.1:8091:8090" in line
    assert "-e PULSE_ALLOWED_ORIGINS=https://test.biz-e.app " in line
    assert "-e PULSE_TRUST_CF_HEADER=true" in line
    assert "--read-only" in line and "--cap-drop ALL" in line
    # Health: its own binary probes /healthz, after the start.
    probe = next(i for i, x in enumerate(log) if x == "docker exec pulse-test /pulse -healthcheck")
    assert probe > run
    assert "Started pulse-test" in out.stdout


def test_pulse_gets_both_secrets_by_name_and_neither_value_is_ever_printed(tmp_path):
    out, log = _deploy(tmp_path, APP_REF, MCP_REF, PULSE_REF, extra_env=PULSE_ENV)
    assert out.returncode == 0, out.stdout + out.stderr
    line = log[_runs(log, "pulse-test")[0]]
    assert re.search(r"-e PULSE_TICKET_SECRET -e PULSE_DATABASE_URL ", line)
    assert _env_for(tmp_path, "pulse-test") == [f"secret_len={len(SECRET)} dsn=set"]
    for text in [*log, out.stdout, out.stderr]:
        assert SECRET not in text
        assert "dsn-canary-5e1f" not in text


def test_the_app_gets_the_secret_by_name_and_the_public_url_from_test_ini(tmp_path):
    out, log = _deploy(tmp_path, APP_REF, MCP_REF, PULSE_REF, extra_env=PULSE_ENV)
    assert out.returncode == 0, out.stdout + out.stderr
    app = _app_run(log)
    assert re.search(r"-e PULSE_TICKET_SECRET( |$)", app)
    assert "-e PULSE_PUBLIC_URL=https://rt-test.biz-e.app" in app
    assert _env_for(tmp_path, "workflow-engine-test") == [f"secret_len={len(SECRET)} dsn=set"]
    # Nothing else needs the ticket secret: the Xero worker mints no tickets, the MCP server has no app secrets.
    for line in log:
        if line.startswith("docker run") and ("xero-sync-test" in line or "workflow-engine-mcp-test" in line):
            assert "PULSE_TICKET_SECRET" not in line


def test_the_app_never_switches_real_time_on_itself(tmp_path):
    """[realtime] enabled in test.ini is the founder's switch: the deploy never overrides it."""
    _out, log = _deploy(tmp_path, APP_REF, MCP_REF, PULSE_REF, extra_env=PULSE_ENV)
    assert not any("PULSE_ENABLED" in line for line in log)


def test_without_the_ci_variables_pulse_is_skipped_with_a_note_and_the_deploy_succeeds(tmp_path):
    out, log = _deploy(tmp_path, APP_REF, MCP_REF, PULSE_REF)
    assert out.returncode == 0, out.stdout + out.stderr
    assert "Pulse not started" in out.stderr
    assert not any("pulse" in line for line in log)
    app = _app_run(log)
    assert "PULSE_TICKET_SECRET" not in app
    assert "-e PULSE_PUBLIC_URL=https://rt-test.biz-e.app" in app  # harmless alone: no secret, no tickets
    assert "MCP server up" in out.stdout


def test_a_secret_shorter_than_32_bytes_counts_as_none(tmp_path):
    env = {**PULSE_ENV, "PULSE_TICKET_SECRET_TEST": "s" * 31}
    out, log = _deploy(tmp_path, APP_REF, MCP_REF, PULSE_REF, extra_env=env)
    assert out.returncode == 0, out.stdout + out.stderr
    assert "Pulse not started" in out.stderr
    assert not _runs(log, "pulse-test")
    assert "PULSE_TICKET_SECRET" not in _app_run(log)


def test_an_unhealthy_pulse_is_removed_and_never_fails_the_deploy_or_touches_the_app(tmp_path):
    out, log = _deploy(tmp_path, APP_REF, MCP_REF, PULSE_REF, extra_env=PULSE_ENV, pulse_healthy=False)
    assert out.returncode == 0, out.stdout + out.stderr
    assert "pulse-test did not pass its health check" in out.stderr
    assert "docker rm -f pulse-test" in log, "a broken Pulse is not left crash-looping"
    after = log[_app_probe(log) :]
    for line in after:
        words = line.split()
        if words[1:2] and words[1] in ("stop", "rm", "rename", "kill", "restart"):
            assert "workflow-engine-test" not in words[2:], line
    assert "MCP server up" in out.stdout


def test_a_failed_pull_leaves_the_running_pulse_alone(tmp_path):
    out, log = _deploy(tmp_path, APP_REF, MCP_REF, PULSE_REF, extra_env=PULSE_ENV, pulse_pull_ok=False)
    assert out.returncode == 0, out.stdout + out.stderr
    assert "pulse-test is not up" in out.stderr
    assert not any("pulse-test" in line for line in log), "the old container is neither stopped nor replaced"


def test_a_failed_start_never_fails_the_deploy(tmp_path):
    out, log = _deploy(tmp_path, APP_REF, MCP_REF, PULSE_REF, extra_env=PULSE_ENV, fail_on="pulse-test")
    assert out.returncode == 0, out.stdout + out.stderr
    assert _runs(log, "pulse-test"), "the start was attempted"
    assert "pulse-test is not up" in out.stderr


def test_the_old_pulse_is_stopped_gracefully_before_the_new_one_starts(tmp_path):
    _out, log = _deploy(tmp_path, APP_REF, MCP_REF, PULSE_REF, extra_env=PULSE_ENV)
    stop = log.index("docker stop -t 15 pulse-test")
    assert stop < _runs(log, "pulse-test")[0]


def test_a_rollback_to_test_stable_leaves_pulse_as_it_is(tmp_path):
    out, log = _deploy(tmp_path, "registry.example/app:test-stable", extra_env=PULSE_ENV)
    assert out.returncode == 0, out.stdout + out.stderr
    assert "leaving pulse-test as it is" in out.stdout
    assert not any("pulse-test" in line or "pulse:" in line for line in log)


def test_an_unhealthy_app_exits_3_and_never_reaches_pulse(tmp_path):
    out, log = _deploy(tmp_path, APP_REF, MCP_REF, PULSE_REF, extra_env=PULSE_ENV, app_healthy=False)
    assert out.returncode == 3
    assert not any("pulse" in line for line in log)


# --- CI -------------------------------------------------------------------------------------------


def _job(name: str) -> str:
    text = (ROOT / "ci" / "pipeline.yml").read_text()
    return re.split(r"(?m)^[A-Za-z_][\w-]*:\n", text.split(f"\n{name}:\n", 1)[1], maxsplit=1)[0]


def test_docker_build_publish_builds_and_pushes_the_pulse_image_under_test_and_prod_tags():
    job = _job("docker_build_publish")
    assert "docker build -f services/pulse/Dockerfile" in job
    assert re.search(r"(?m)services/pulse( &&)?$", job), (
        "the build context is services/pulse (the Dockerfile's COPY . .)"
    )
    for tag in ("pulse:test-$CI_COMMIT_SHORT_SHA", "pulse:prod-$CI_COMMIT_SHORT_SHA"):
        assert f'-t "$CI_REGISTRY_IMAGE/{tag}"' in job
        assert f'docker push "$CI_REGISTRY_IMAGE/{tag}"' in job


def test_deploy_test_passes_the_pulse_image_but_its_rollbacks_do_not():
    job = _job("deploy_test")
    assert (
        './scripts/deploy_test_simple.sh "$CI_REGISTRY_IMAGE/app:test-$CI_COMMIT_SHORT_SHA" '
        '"$CI_REGISTRY_IMAGE/mcp:test-$CI_COMMIT_SHORT_SHA" "$CI_REGISTRY_IMAGE/pulse:test-$CI_COMMIT_SHORT_SHA"'
    ) in job
    for name in ("deploy_test", "rollback_test_on_failure"):
        for line in _job(name).splitlines():
            if "app:test-stable" in line:
                assert "pulse" not in line


def test_the_pulse_image_listens_on_the_port_the_deploy_publishes():
    dockerfile = (ROOT / "services" / "pulse" / "Dockerfile").read_text()
    assert "EXPOSE 8090" in dockerfile
    assert "HEALTHCHECK" in dockerfile and '"/pulse", "-healthcheck"' in dockerfile


def test_a_pulse_that_is_up_but_not_listening_is_a_warning_naming_the_dsn_not_a_failure(tmp_path):
    """/healthz answers while LISTEN is down: a wrong PULSE_DATABASE_URL would otherwise deploy silently."""
    out, log = _deploy(tmp_path, APP_REF, MCP_REF, PULSE_REF, extra_env=PULSE_ENV, pulse_listening=False)
    assert out.returncode == 0, out.stdout + out.stderr
    assert "not listening to the database" in out.stderr and "PULSE_DATABASE_URL" in out.stderr
    assert "docker rm -f pulse-test" not in log, "it keeps retrying the database on its own"
    assert "dsn-canary-5e1f" not in out.stdout + out.stderr


def test_a_listening_pulse_says_so(tmp_path):
    out, _log = _deploy(tmp_path, APP_REF, MCP_REF, PULSE_REF, extra_env=PULSE_ENV)
    assert "pulse-test is listening for events." in out.stdout
    assert "not listening" not in out.stderr


def test_a_listening_pulse_with_a_long_log_is_still_seen_as_listening(tmp_path):
    """The deploy runs under pipefail: `docker logs | grep -q` fails once the log outgrows the pipe buffer, because
    grep -q quits at the first match and docker logs then dies of SIGPIPE. That printed a false DSN warning."""
    out, _log = _deploy(tmp_path, APP_REF, MCP_REF, PULSE_REF, extra_env=PULSE_ENV, pulse_log_noise=20000)
    assert out.returncode == 0, out.stdout + out.stderr
    assert "pulse-test is listening for events." in out.stdout
    assert "not listening" not in out.stderr


_BUILD_OF = {"pulse": "services/pulse/Dockerfile", "app": "--target app"}  # a `docker build` argument naming it


def _build_publish(tmp_path, fail_build_of):
    """Runs docker_build_publish's real script with a fake docker that fails `docker build` of one target."""

    class _Loader(yaml.SafeLoader):
        pass

    _Loader.add_multi_constructor("!", lambda loader, suffix, node: None)
    pipeline = yaml.load((ROOT / "ci" / "pipeline.yml").read_text(), Loader=_Loader)
    script = "\n".join(pipeline["docker_build_publish"]["script"])
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls.log"
    docker = bin_dir / "docker"
    docker.write_text(
        "#!/bin/bash\n"
        f'echo "docker $*" >> {calls}\n'
        f'case "$1 $*" in "build "*{_BUILD_OF[fail_build_of]}*) exit 1 ;; esac\n'
        "exit 0\n"
    )
    docker.chmod(docker.stat().st_mode | stat.S_IEXEC)
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "CI_REGISTRY": "registry.example",
        "CI_REGISTRY_USER": "ci",
        "CI_REGISTRY_PASSWORD": "pw",
        "CI_REGISTRY_IMAGE": "registry.example/we",
        "CI_COMMIT_SHA": "abcdef",
        "CI_COMMIT_SHORT_SHA": "abc",
    }
    out = subprocess.run(["bash", "-c", script], cwd=ROOT, env=env, capture_output=True, text=True, timeout=30)
    return out, calls.read_text().splitlines()


def test_a_failed_pulse_image_build_never_stops_the_app_deploying(tmp_path):
    """docker_build_publish gates deploy_test. Pulse is optional, so its image must not be able to fail that job."""
    out, log = _build_publish(tmp_path, "pulse")
    assert out.returncode == 0, out.stdout + out.stderr
    assert "docker push registry.example/we/app:test-abc" in log
    assert "docker push registry.example/we/mcp:test-abc" in log
    assert not any("pulse:" in line for line in log if line.startswith("docker push")), "nothing half-built is pushed"
    assert "The Pulse image did not build or push" in out.stdout


def test_a_failed_app_image_build_still_fails_the_job(tmp_path):
    """The other side of the guard above: only Pulse is optional."""
    out, _log = _build_publish(tmp_path, "app")
    assert out.returncode != 0
