"""deploy_test_simple.sh starts the MCP server once the app is healthy, and never rolls the app back for it.

Public MCP 8.2d (AC31, AC32). Runs the real deploy script, and through it the real run_mcp.sh, with a
fake docker on PATH. The CI job rolls the app back only on exit 3 ("the new app never became
healthy"), so an MCP failure must exit with something else.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "deploy_test_simple.sh"
APP_REF = "registry.example/app:test-abc"
MCP_REF = "registry.example/mcp:test-abc"


def _exe(path: Path, body: str) -> None:
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _deploy(
    tmp_path,
    *args,
    app_healthy=True,
    mcp_healthy=True,
    mcp_pull_ok=True,
    valkey_password=None,
    fail_on=None,
    pulse_healthy=True,
    pulse_pull_ok=True,
    pulse_listening=True,
    pulse_log_noise=0,
    extra_env=None,
):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fail_case = f'case "$1 $*" in "run "*{fail_on}*) exit 1 ;; esac\n' if fail_on else ""
    calls = tmp_path / "calls.log"
    # Pulse logs this once its LISTEN connection is up; start_pulse waits for it (and only warns without it).
    pulse_log = """echo '{"event":"pulse_bus_listening"}'""" if pulse_listening else ":"
    if (
        pulse_log_noise
    ):  # lines logged after it; like the real docker logs, a reader that quits early kills it (SIGPIPE)
        pulse_log += f'; seq 1 {pulse_log_noise} | sed \'s/^/{{"event":"pulse_noise","n":/;s/$/}}/\' || exit $?'
    # env.log: for each `docker run`, its --name and whether the Pulse secrets were in docker's environment (the
    # script passes them by name, so the command line alone cannot show they arrived).
    envs = tmp_path / "env.log"
    _exe(
        bin_dir / "docker",
        f'echo "docker $*" >> {calls}\n'
        f'[ "$1" = run ] && echo "$* | secret_len=${{#PULSE_TICKET_SECRET}} dsn=${{PULSE_DATABASE_URL:+set}}" >> {envs}\n'
        f"{fail_case}"
        'case "$1" in\n'
        "  inspect) echo true ;;\n"
        '  logs) echo "boot log line"\n'
        f'        case "$*" in *pulse-test*) {pulse_log} ;; esac ;;\n'
        f'  pull) case "$2" in *mcp*) {"exit 0" if mcp_pull_ok else "exit 1"} ;; *pulse*) {"exit 0" if pulse_pull_ok else "exit 1"} ;; esac ;;\n'
        '  exec) case "$*" in\n'
        "    *valkey-cli*) echo PONG; exit 0 ;;\n"
        f"    *healthz*) {'exit 0' if mcp_healthy else 'exit 1'} ;;\n"
        f"    *-healthcheck*) {'exit 0' if pulse_healthy else 'exit 1'} ;;\n"
        f"    *) {'exit 0' if app_healthy else 'exit 1'} ;;\n"
        "  esac ;;\n"
        "esac\n"
        "exit 0\n",
    )
    _exe(bin_dir / "curl", "exit 99\n")
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "FLASK_SECRET_KEY": "x" * 40,
        "XERO_TOKEN_ENCRYPTION_KEY": "k" * 44,
        "BACKUP_CODE_ENCRYPTION_KEY": "b" * 44,
        "GOOGLE_CLIENT_ID": "id",
        "GOOGLE_CLIENT_SECRET": "secret",
        "POSTGRES_PASSWORD": "leak-canary-77c1",
        "DEPLOY_HEALTH_ATTEMPTS": "3",
        "DEPLOY_HEALTH_INTERVAL": "0",
        "MCP_HEALTH_ATTEMPTS": "3",
        "MCP_HEALTH_INTERVAL": "0",
        "PULSE_HEALTH_ATTEMPTS": "3",
        "PULSE_HEALTH_INTERVAL": "0",
        "HOME": str(tmp_path),
    }
    if valkey_password is not None:
        env["VALKEY_PASSWORD_TEST"] = valkey_password  # how CD supplies it: a protected CI/CD variable
    env.update(extra_env or {})
    argv = ["bash", str(SCRIPT), *args]
    out = subprocess.run(argv, cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    log = calls.read_text().splitlines() if calls.exists() else []
    return out, log


def _app_probe(log):
    return next(i for i, line in enumerate(log) if line.startswith("docker exec workflow-engine-test "))


def test_the_mcp_server_is_pulled_and_started_after_the_app_is_healthy(tmp_path):
    out, log = _deploy(tmp_path, APP_REF, MCP_REF)
    assert out.returncode == 0, out.stdout + out.stderr
    assert f"docker pull {MCP_REF}" in log
    app_up = _app_probe(log)
    mcp_runs = [i for i, line in enumerate(log) if line.startswith("docker run") and "workflow-engine-mcp-test" in line]
    assert len(mcp_runs) == 2, "a candidate, then the real container"
    assert min(mcp_runs) > app_up
    assert MCP_REF in log[mcp_runs[-1]]
    assert "-p 127.0.0.1:8030:8030" in log[mcp_runs[-1]]
    assert "MCP server up" in out.stdout


def test_no_app_secret_reaches_the_mcp_container(tmp_path):
    _out, log = _deploy(tmp_path, APP_REF, MCP_REF)
    for line in log:
        if line.startswith("docker run") and "workflow-engine-mcp-test" in line:
            assert "leak-canary-77c1" not in line
            assert "FLASK_SECRET_KEY" not in line
            assert "GOOGLE_CLIENT" not in line


def test_an_unhealthy_mcp_server_fails_the_deploy_with_4_and_leaves_the_app_alone(tmp_path):
    out, log = _deploy(tmp_path, APP_REF, MCP_REF, mcp_healthy=False)
    assert out.returncode == 4, out.stdout + out.stderr
    assert out.returncode != 3, "exit 3 would make the CI job roll the app back"
    assert "left alone" in out.stdout
    after = log[_app_probe(log) :]
    for line in after:
        words = line.split()
        if words[1:2] and words[1] in ("stop", "rm", "rename", "kill", "restart"):
            assert "workflow-engine-test" not in words[2:], line
    assert "workflow-engine-test did not pass" not in out.stdout


def test_a_failed_mcp_pull_fails_the_deploy_with_4_and_starts_nothing(tmp_path):
    out, log = _deploy(tmp_path, APP_REF, MCP_REF, mcp_pull_ok=False)
    assert out.returncode == 4, out.stdout + out.stderr
    assert not any(line.startswith("docker run") and "workflow-engine-mcp" in line for line in log)


def test_a_rollback_to_test_stable_leaves_the_mcp_server_as_it_is(tmp_path):
    """The CD job redeploys :test-stable with only the app image."""
    out, log = _deploy(tmp_path, "registry.example/app:test-stable")
    assert out.returncode == 0, out.stdout + out.stderr
    assert "leaving the MCP server as it is" in out.stdout
    assert not any("mcp" in line for line in log)


def test_an_unhealthy_app_exits_3_and_never_reaches_the_mcp_step(tmp_path):
    out, log = _deploy(tmp_path, APP_REF, MCP_REF, app_healthy=False)
    assert out.returncode == 3
    assert not any("mcp" in line for line in log)


# --- design review S4: the shared rate-limit store ----------------------------------------------

VALKEY_CANARY = "canary-test-valkey-password"


def test_s4_valkey_is_checked_before_the_old_app_is_touched_and_passed_by_name(tmp_path):
    out, log = _deploy(tmp_path, APP_REF, MCP_REF, valkey_password=VALKEY_CANARY)
    assert out.returncode == 0, out.stdout + out.stderr
    ping = next(i for i, line in enumerate(log) if "valkey-cli" in line and "valkey-test" in line)
    stop = next(i for i, line in enumerate(log) if line.startswith("docker stop"))
    assert ping < stop, "a Valkey that will not come up must stop the deploy before the app is replaced"
    app_run = next(line for line in log if line.startswith("docker run -d --name workflow-engine-test "))
    assert "-e VALKEY_PASSWORD " in app_run
    mcp_run = [line for line in log if line.startswith("docker run") and "workflow-engine-mcp-test" in line][-1]
    assert "BIZE_RATELIMIT_URI=redis://valkey-test:6379/0" in mcp_run and "-e VALKEY_PASSWORD" in mcp_run
    assert not any(VALKEY_CANARY in line for line in log)
    assert VALKEY_CANARY not in out.stdout + out.stderr


def test_s4_without_a_valkey_password_the_deploy_warns_and_the_mcp_server_counts_alone(tmp_path):
    out, log = _deploy(tmp_path, APP_REF, MCP_REF)
    assert out.returncode == 0, out.stdout + out.stderr
    assert "No VALKEY_PASSWORD" in out.stdout
    assert not any("valkey" in line for line in log)
