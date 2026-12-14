"""deploy_test_simple.sh starts the Xero sync worker (xero-sync-test) after the app is healthy.

CD deploys test through deploy_test_simple.sh, not run_test.sh. The worker start was only wired into
run_test.sh/run_prod.sh, so on test "Sync now" queued a request that nothing ever ran (2026-12-08).
Runs the real deploy script with a fake docker on PATH (the harness from test_deploy_test_mcp.py).
"""

from __future__ import annotations

from tests.test_deploy_test_mcp import APP_REF, MCP_REF, _app_probe, _deploy


def _worker_runs(log):
    return [i for i, line in enumerate(log) if line.startswith("docker run") and "--name xero-sync-test" in line]


def test_the_xero_sync_worker_starts_from_the_deployed_image_after_the_app_is_healthy(tmp_path):
    out, log = _deploy(tmp_path, APP_REF, MCP_REF)
    assert out.returncode == 0, out.stdout + out.stderr
    runs = _worker_runs(log)
    assert len(runs) == 1, log
    line = log[runs[0]]
    assert runs[0] > _app_probe(log)
    assert line.endswith(f"{APP_REF} uv run workflow xero worker")
    assert "--network workflow-observability" in line
    assert "-e ENVIRONMENT=test" in line
    assert "--restart unless-stopped" in line


def test_the_worker_gets_the_apps_database_password_but_not_its_port_or_name(tmp_path):
    out, log = _deploy(tmp_path, APP_REF, MCP_REF)
    assert out.returncode == 0, out.stdout + out.stderr
    (run,) = _worker_runs(log)
    line = log[run]
    assert "-e POSTGRES_PASSWORD=leak-canary-77c1" in line  # same env as the app, or it can't reach its DB
    assert "-p 8001:8001" not in line
    assert "--name workflow-engine-test" not in line
    app_run = next(x for x in log if x.startswith("docker run -d --name workflow-engine-test "))
    assert "-p 8001:8001" in app_run and "-e ENVIRONMENT=test" in app_run
    assert "-e XERO_WEBHOOK_KEY_TEST" in app_run and "XERO_WEBHOOK_KEY_TEST" not in line


def test_a_worker_that_fails_to_start_never_fails_the_deploy(tmp_path):
    out, log = _deploy(tmp_path, APP_REF, MCP_REF, fail_on="xero-sync-test")
    assert out.returncode == 0, out.stdout + out.stderr
    assert "xero-sync-test did not start" in out.stderr
    assert _worker_runs(log), "the start was attempted"
