"""Exercise production and staging deploy orchestration with real Git and a fake Docker daemon.

No production credentials, services, or database connections are used.
"""

import fcntl
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

# A small daemon model records container identity/running state and injects failures.
# The actual run_prod.sh AND prod_db.sh execute unchanged inside a disposable repo.
FAKE = r"""import fcntl, json, os, pathlib, signal, subprocess, sys
state_path = pathlib.Path(os.environ["DEPLOY_STATE"])
lock = (state_path.parent / (state_path.name + ".lock")).open("w")
fcntl.flock(lock, fcntl.LOCK_EX)
s = json.loads(state_path.read_text())
a = sys.argv[1:]
command = pathlib.Path(sys.argv[0]).name
s["calls"].append([command, *a])
scenario = s["scenario"]
app_name = os.environ["DEPLOY_APP"]
rc = 0
out = ""
if command == "uv":
    rc = int(scenario == "secrets")
    out = "fixture-only-session-key-at-least-32-chars"
elif command == "python3":
    if "check_main_tested.py" in a[0]:
        rc = int(scenario == "untested")
    elif scenario == "secrets":
        rc = 1
    else:
        out = "\n".join("export " + k + "=fixture-only" for k in (
            "POSTGRES_PASSWORD", "FLASK_SECRET_KEY", "BACKUP_CODE_ENCRYPTION_KEY",
            "XERO_TOKEN_ENCRYPTION_KEY", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "VALKEY_PASSWORD"))
elif command == "curl":
    app = s["containers"].get(app_name, {})
    rc = int(not app.get("running") or (scenario in ("final_health", "restore_lookup") and app.get("image") != "old"))
elif command == "docker":
    op = a[0]
    if op == "build":
        context = pathlib.Path(a[-1])
        s["build_context"] = str(context)
        if not (context / "Dockerfile.multi").is_file(): rc = 1
        if not (context / "tracked").read_text() == "original": rc = 1
        if (context / "untracked").exists(): rc = 1
        s["build_snapshot_clean"] = not rc
        if scenario == "build": rc = 1
        if scenario == "build_signal": os.kill(os.getppid(), signal.SIGTERM)
        if scenario == "edit_during_build": pathlib.Path("tracked").write_text("changed")
        if scenario == "commit_during_build":
            subprocess.run(["git", "commit", "--allow-empty", "-m", "new"], check=True, capture_output=True)
            subprocess.run(["git", "push", "origin", "main"], check=True, capture_output=True)
    elif op == "pull":
        rc = int(scenario == "build")  # production's counterpart of a failed build: CI promoted no image
    elif a[:2] == ["image", "inspect"]:
        name = "mcp" if "/mcp:prod-" in a[-1] else "app"
        if "-f" not in a:
            rc = int(scenario in ("build", "not_here"))
        elif "revision" in a[a.index("-f") + 1]:
            out = subprocess.run(["git", "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
            if scenario == f"wrong_{name}_commit": out = "0" * 40
        else:
            out = f"sha256:tested-{name}"
            # The last thing before the second checkout check, as the end of a build is for the test script.
            if name == "mcp" and scenario == "build_signal": os.kill(os.getppid(), signal.SIGTERM)
            if name == "mcp" and scenario == "edit_during_build": pathlib.Path("tracked").write_text("changed")
            if name == "mcp" and scenario == "commit_during_build":
                subprocess.run(["git", "commit", "--allow-empty", "-m", "new"], check=True, capture_output=True)
                subprocess.run(["git", "push", "origin", "main"], check=True, capture_output=True)
    elif op == "ps":
        asked = a[-1].removeprefix("name=^").removesuffix("$")
        rc = int(scenario == "lookup" or (scenario == "restore_lookup" and "-previous-" in asked))
        out = "id" if asked in s["containers"] and not rc else ""
    elif op == "inspect" or a[:2] == ["container", "inspect"]:
        container = s["containers"].get(a[-1])
        # lookup: Docker fails just as the deploy looks for the running app.
        # restore_lookup: the new app is unhealthy, and Docker fails just as cleanup looks for the one to put back.
        unanswered = (scenario == "lookup" and a[-1] == app_name) or (scenario == "restore_lookup" and "-previous-" in a[-1])
        rc = int(container is None or (unanswered and a[0] == "container"))
        if container is not None and "-f" in a:
            out = str(container["running"]).lower()
    elif op == "exec":
        if "pg_dump" in a:
            out = "fixture archive"
            rc = int(scenario == "backup")
        elif "pg_restore" in a:
            rc = int(scenario == "invalid_backup")
        elif "valkey-cli" in a:
            out = "PONG"  # scripts/run_valkey.sh's readiness probe
        elif "curl" in a:
            # run_mcp.sh probes /healthz inside the MCP container; the app's probe is /healthcheck.
            rc = int(scenario == ("mcp_health" if any("/healthz" in x for x in a) else "candidate_health"))
    elif op == "run":
        if "--rm" in a:
            # role_apply / role_check: that step of the admin site's database login fails.
            rc = int(scenario == "migration" or (scenario.startswith("role_") and "admin-db-role" in a and a[a.index("admin-db-role") + 1 :][:1] == [scenario[5:]]))
        else:
            name = a[a.index("--name") + 1]
            if name in s["containers"]:
                rc = 1
            else:
                is_final = name == app_name
                # Simulate Docker creating a container, then failing to publish the port.
                rc = int(is_final and scenario == "final_start")
                if name.startswith("xero-sync-") and scenario == "xero_start": rc = 1
                s["containers"][name] = {"running": not rc, "image": a[-1]}
                if is_final and scenario == "signal": os.kill(os.getppid(), signal.SIGTERM)
                if is_final and scenario == "launcher_signal":
                    os.kill(int(os.environ["DEPLOY_SCRIPT_PID"]), signal.SIGTERM)
    elif op == "rename":
        if a[2] in s["containers"] or (scenario == "rename" and "-previous-" in a[2]): rc = 1
        else: s["containers"][a[2]] = s["containers"].pop(a[1])
        if scenario == "rename_signal" and "-previous-" in a[2]: os.kill(os.getppid(), signal.SIGTERM)
    elif op == "stop":
        if scenario == "stop": rc = 1
        else: s["containers"][a[1]]["running"] = False
    elif op == "start": s["containers"][a[1]]["running"] = True
    elif op == "rm": s["containers"].pop(a[-1], None)
state_path.write_text(json.dumps(s))
if out: print(out)
sys.exit(rc)
"""


NEW_IMAGE = {"prod": "sha256:tested-app", "test": "workflow-engine:test-"}


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture(params=["prod", "test"])
def deploy(tmp_path, request):
    repo = tmp_path / "checkout"
    repo.mkdir()
    (repo / "scripts").mkdir()
    for name in ("run_prod.sh", "run_test.sh", "run_mcp.sh", "run_valkey.sh", "prod_db.sh", "deploy_common.sh"):
        shutil.copy2(ROOT / "scripts" / name, repo / "scripts" / name)
    # run_mcp.sh reads the MCP server's public addresses from the app's own [mcp] section.
    (repo / "app/config").mkdir(parents=True)
    for name in ("test.ini", "prod.ini"):
        shutil.copy2(ROOT / "app/config" / name, repo / "app/config" / name)
    (repo / "tracked").write_text("original")
    (repo / "Dockerfile.multi").write_text("FROM scratch\n")
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.email", "test@example.invalid")
    git(repo, "config", "user.name", "Deploy test")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "fixture")
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "push", "origin", "main")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("docker", "curl", "python3", "sleep", "uv"):
        stub = bin_dir / name
        stub.write_text(f"#!{sys.executable}\n" + FAKE)
        stub.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    state = tmp_path / "state.json"
    kind = request.param
    app_name = f"workflow-engine-{kind}"
    env = {
        **os.environ,
        "HOME": str(home),
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "DEPLOY_STATE": str(state),
        "DEPLOY_APP": app_name,
        "GOOGLE_CLIENT_ID": "fixture-client",
        "GOOGLE_CLIENT_SECRET": "fixture-only",
        "POSTGRES_PASSWORD_TEST": "fixture-only",
        "VALKEY_PASSWORD_TEST": "fixture-only",
        "POSTHOG_PROJECT_API_KEY": "fixture-token",
        # A failing health check polls until it gives up. At the real 60 tries, each a few
        # fake-docker calls, a busy CI runner hit the 30s timeout below.
        "DEPLOY_HEALTH_ATTEMPTS": "3",
        "MCP_HEALTH_ATTEMPTS": "3",
    }
    # Exercise secret loading rather than inheriting the developer's session key.
    env.pop("FLASK_SECRET_KEY", None)

    class Deploy:
        def run(self, scenario="ok", existing=True, extra=None, valkey=True):
            containers = {f"{app_name}-db": {"running": True, "image": "postgres:16"}, **(extra or {})}
            if valkey:  # the shared rate-limit store already runs beside the app (design review S4)
                containers[f"valkey-{kind}"] = {"running": True, "image": "valkey/valkey"}
            if existing:
                containers[app_name] = {"running": True, "image": "old"}
            state.write_text(json.dumps({"calls": [], "containers": containers, "scenario": scenario}))
            script = str(repo / f"scripts/run_{kind}.sh")
            argv = ["bash", script]
            if scenario == "launcher_signal":
                # The script's parent Bash PID is the process a human/operator signals.
                # A nested deploy_app subshell would miss this signal and fail this test.
                argv = ["bash", "-c", 'export DEPLOY_SCRIPT_PID=$BASHPID; exec bash "$1"', "bash", script]
            # Failed health checks exercise the 60-attempt retry path. Under CI xdist,
            # the fixture's fake commands can take longer than 30 seconds to run it.
            self.result = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=90)
            self.state = json.loads(state.read_text())
            return self

        @property
        def calls(self):
            return self.state["calls"]

        def assert_old_serving(self):
            assert self.state["containers"][app_name] == {"running": True, "image": "old"}
            assert not any("candidate-" in name for name in self.state["containers"])

    d = Deploy()
    d.repo, d.home, d.app_name, d.kind = repo, home, app_name, kind
    return d


@pytest.mark.parametrize("dirty", ["tracked", "staged", "ahead", "behind", "fetch", "index"])
def test_checkout_guard_precedes_secrets_and_docker(deploy, dirty):
    if dirty == "tracked":
        (deploy.repo / "tracked").write_text("dirty")
    elif dirty == "staged":
        (deploy.repo / "tracked").write_text("dirty")
        git(deploy.repo, "add", "tracked")
    elif dirty in ("ahead", "behind"):
        git(deploy.repo, "commit", "--allow-empty", "-m", "new")
        if dirty == "behind":
            git(deploy.repo, "push", "origin", "main")
            git(deploy.repo, "checkout", "HEAD~1")
    elif dirty == "index":
        (deploy.repo / ".git/index").write_bytes(b"invalid Git index")
    else:
        git(deploy.repo, "remote", "set-url", "origin", "/nonexistent-deploy-test-origin")
    deploy.run()
    assert deploy.result.returncode != 0
    assert deploy.calls == []
    deploy.assert_old_serving()


def test_production_is_refused_until_the_full_suite_has_passed(deploy):
    """main deploys to test first, so its newest commit may not be fully tested. The test script doesn't ask."""
    deploy.run("untested")
    if deploy.kind == "prod":
        assert deploy.result.returncode != 0
        assert not any(call[0] == "docker" for call in deploy.calls), deploy.calls
        deploy.assert_old_serving()
    else:
        assert deploy.result.returncode == 0, deploy.result.stderr


def test_untracked_files_are_left_in_place_and_excluded_from_build(deploy):
    local_file = deploy.repo / "untracked"
    local_file.write_text("local report or secret must not enter Docker")
    deploy.run()
    assert deploy.result.returncode == 0, deploy.result.stderr
    assert local_file.read_text() == "local report or secret must not enter Docker"
    if deploy.kind == "prod":
        assert "build_context" not in deploy.state  # nothing is built, so nothing can enter
        return
    assert deploy.state["build_snapshot_clean"]
    assert not Path(deploy.state["build_context"]).exists()


@pytest.mark.parametrize(
    "scenario",
    [
        "secrets",
        "build",
        "build_signal",
        "edit_during_build",
        "commit_during_build",
        "backup",
        "invalid_backup",
        "migration",
        "candidate_health",
        "lookup",
        "rename",
    ],
)
def test_pre_cutover_failures_leave_old_app_untouched(deploy, scenario):
    deploy.run(scenario)
    assert deploy.result.returncode != 0, deploy.result.stdout
    deploy.assert_old_serving()
    assert not any(c[:2] == ["docker", "stop"] for c in deploy.calls)
    if scenario in ("backup", "invalid_backup"):
        assert not any(c[:2] == ["docker", "run"] for c in deploy.calls)
        assert not list((deploy.home / f"db-backups/{deploy.app_name}").glob("*.dump"))
    if scenario == "build_signal":
        assert "build_context" not in deploy.state or not Path(deploy.state["build_context"]).exists()


@pytest.mark.parametrize(
    "scenario",
    ["final_start", "final_health", "restore_lookup", "stop", "signal", "rename_signal", "launcher_signal"],
)
def test_cutover_failures_restore_old_container_and_fail(deploy, scenario):
    deploy.run(scenario)
    assert deploy.result.returncode != 0
    deploy.assert_old_serving()
    assert "Restoring previous app" in deploy.result.stderr


@pytest.mark.parametrize("existing", [True, False])
def test_success_backs_up_then_migrates_and_checks_candidate_before_stopping(deploy, existing):
    deploy.run(existing=existing)
    assert deploy.result.returncode == 0, deploy.result.stderr
    app = deploy.state["containers"][deploy.app_name]
    assert app["running"] and app["image"].startswith(NEW_IMAGE[deploy.kind])
    previous = {name: c for name, c in deploy.state["containers"].items() if "-previous-" in name}
    assert len(previous) == int(existing)
    if existing:
        assert list(previous.values()) == [{"running": False, "image": "old"}]
    assert not any("candidate-" in name for name in deploy.state["containers"])
    calls = deploy.calls
    dump = next(i for i, c in enumerate(calls) if "pg_dump" in c)
    verify = next(i for i, c in enumerate(calls) if "pg_restore" in c)
    migrate = next(i for i, c in enumerate(calls) if "alembic" in c)
    candidate = next(i for i, c in enumerate(calls) if c[:2] == ["docker", "exec"] and "curl" in c)
    assert dump < verify < migrate < candidate
    if existing:
        stop = next(i for i, c in enumerate(calls) if c[:2] == ["docker", "stop"])
        assert candidate < stop
    runs = [c for c in calls if c[:2] == ["docker", "run"] and "--name" in c]
    assert "-p" not in runs[0]
    assert f"127.0.0.1:{8010 if deploy.kind == 'prod' else 8001}:{8000 if deploy.kind == 'prod' else 8001}" in runs[1]
    backups = list((deploy.home / f"db-backups/{deploy.app_name}").glob("*.dump"))
    assert len(backups) == 1
    assert backups[0].stat().st_mode & 0o777 == 0o600


def test_first_deploy_failure_removes_failed_app(deploy):
    deploy.run("final_start", existing=False)
    assert deploy.result.returncode != 0
    assert set(deploy.state["containers"]) == {f"{deploy.app_name}-db", f"valkey-{deploy.kind}"}


# Only run_prod.sh deploys the MCP server, and only it runs images that CI built.
only_prod = pytest.mark.parametrize("deploy", ["prod"], indirect=True)


def _mcp_runs(deploy):
    return [c for c in deploy.calls if c[:2] == ["docker", "run"] and "workflow-engine-mcp" in " ".join(c)]


@only_prod
def test_prod_starts_the_mcp_server_after_the_app_is_healthy(deploy):
    """Public MCP 8.2d: the app is deployed and checked first; the MCP server is the last step."""
    deploy.run()
    assert deploy.result.returncode == 0, deploy.result.stderr
    mcp = deploy.state["containers"]["workflow-engine-mcp"]
    assert mcp["running"] and mcp["image"] == "sha256:tested-mcp"
    calls = deploy.calls
    app_live = next(i for i, c in enumerate(calls) if c[:2] == ["docker", "run"] and "127.0.0.1:8010:8000" in c)
    first_mcp = next(
        i for i, c in enumerate(calls) if c[:2] == ["docker", "run"] and "workflow-engine-mcp" in " ".join(c)
    )
    assert app_live < first_mcp
    assert "127.0.0.1:8031:8030" in next(c for c in _mcp_runs(deploy) if "-p" in c)


@only_prod
@pytest.mark.parametrize("scenario", ["ok", "not_here"])
def test_production_runs_the_images_ci_promoted_and_builds_nothing(deploy, scenario):
    """The migrations, the app and the MCP server all run the image that passed on test, by image ID."""
    deploy.run(scenario)
    assert deploy.result.returncode == 0, deploy.result.stderr
    calls = deploy.calls
    assert not any(c[:2] == ["docker", "build"] for c in calls)
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=deploy.repo, capture_output=True, text=True).stdout[:8]
    registry = "registry.gitlab.com/whistlebird/workflow-engine"
    wanted = [f"{registry}/app:prod-{sha}", f"{registry}/mcp:prod-{sha}"]
    assert [c[2] for c in calls if c[:2] == ["docker", "pull"]] == (wanted if scenario == "not_here" else [])
    assert "sha256:tested-app" in next(c for c in calls if "alembic" in c)


@only_prod
@pytest.mark.parametrize("name", ["app", "mcp"])
def test_an_image_from_another_commit_never_reaches_production(deploy, name):
    deploy.run(f"wrong_{name}_commit")
    assert deploy.result.returncode != 0 and "was built from" in deploy.result.stderr
    assert not any(c[:2] == ["docker", "run"] for c in deploy.calls)
    deploy.assert_old_serving()


@only_prod
def test_an_mcp_failure_fails_the_deploy_but_never_rolls_the_app_back(deploy):
    deploy.run("mcp_health")
    assert deploy.result.returncode != 0
    assert "the MCP server is not" in deploy.result.stderr
    # The new app is serving, and the old app was not restored in its place.
    app = deploy.state["containers"][deploy.app_name]
    assert app["running"] and app["image"] == NEW_IMAGE["prod"]
    assert "Restoring previous app" not in deploy.result.stderr
    assert not any(c[:2] == ["docker", "rename"] and c[-1] == deploy.app_name for c in deploy.calls)
    assert "workflow-engine-mcp" not in deploy.state["containers"]
    assert not any("-candidate-" in n for n in deploy.state["containers"])


@only_prod
def test_an_mcp_failure_keeps_the_previous_mcp_container_serving(deploy):
    deploy.run("mcp_health", extra={"workflow-engine-mcp": {"running": True, "image": "old-mcp"}})
    assert deploy.result.returncode != 0
    assert deploy.state["containers"]["workflow-engine-mcp"] == {"running": True, "image": "old-mcp"}
    assert deploy.state["containers"][deploy.app_name]["image"] == NEW_IMAGE["prod"]


def test_deploy_lock_is_shared_across_worktrees(deploy):
    lock = deploy.home / f".cache/workflow-engine/{deploy.kind}-deploy.lock"
    lock.parent.mkdir(parents=True)
    with lock.open("w") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        deploy.run()
    assert deploy.result.returncode != 0
    assert "deploy is running" in deploy.result.stderr
    assert deploy.calls == []


def test_detached_current_main_is_an_allowed_deploy_checkout(deploy):
    git(deploy.repo, "checkout", "--detach", "HEAD")
    deploy.run()
    assert deploy.result.returncode == 0, deploy.result.stderr


@pytest.fixture
def admin(tmp_path):
    """run_admin.sh (the test admin site) in a disposable repo with the same fake Docker."""
    repo = tmp_path / "checkout"
    (repo / "scripts").mkdir(parents=True)
    for name in ("run_admin.sh", "deploy_common.sh", "prod_db.sh"):
        shutil.copy2(ROOT / "scripts" / name, repo / "scripts" / name)
    (repo / "tracked").write_text("original")
    (repo / "Dockerfile.multi").write_text("FROM scratch\n")
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.email", "test@example.invalid")
    git(repo, "config", "user.name", "Deploy test")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "fixture")
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "push", "origin", "main")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("docker", "curl", "python3", "sleep"):
        stub = bin_dir / name
        stub.write_text(f"#!{sys.executable}\n" + FAKE)
        stub.chmod(0o755)
    (tmp_path / "home").mkdir()
    state = tmp_path / "state.json"
    env = {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "DEPLOY_STATE": str(state),
        "DEPLOY_APP": "workflow-engine-admin-test",
        "POSTGRES_PASSWORD_TEST": "fixture-only",
        "ADMIN_DB_PASSWORD_TEST": "own-login-secret",
    }

    def run(scenario="ok", containers=None):
        state.write_text(json.dumps({"calls": [], "containers": containers or {}, "scenario": scenario}))
        result = subprocess.run(
            ["bash", str(repo / "scripts/run_admin.sh"), "test"], env=env, capture_output=True, text=True, timeout=30
        )
        return result, json.loads(state.read_text())

    return repo, run


def test_admin_site_refuses_a_dirty_checkout_before_secrets_or_docker(admin):
    repo, run = admin
    (repo / "tracked").write_text("dirty")
    result, state = run()
    assert result.returncode != 0 and "clean tracked files" in result.stderr
    assert state["calls"] == []


def test_admin_site_builds_from_the_commit_without_untracked_files(admin):
    repo, run = admin
    (repo / "untracked").write_text("a founder's local document must not enter the admin image")
    result, state = run()
    assert result.returncode == 0, result.stderr
    assert state["build_snapshot_clean"]
    assert not Path(state["build_context"]).exists()
    assert (repo / "untracked").exists()


def test_admin_site_sets_up_and_checks_its_database_login_before_it_is_replaced(admin):
    _, run = admin
    result, state = run()
    assert result.returncode == 0, result.stderr
    calls = [c for c in state["calls"] if c[0] == "docker"]
    apply = next(i for i, c in enumerate(calls) if c[-4:-1] == ["admin-db-role", "apply", "--role"])
    check = next(i for i, c in enumerate(calls) if c[-2:] == ["admin-db-role", "check"])
    candidate, start = (i for i, c in enumerate(calls) if c[1] == "run" and "--name" in c)
    retire = next(i for i, c in enumerate(calls) if c[-4:-1] == ["admin-db-role", "retire", "--role"])
    assert apply < check < candidate < start < retire
    assert "-p" not in calls[candidate] and "127.0.0.1:8020:8020" in calls[start]
    # Only the set-up step holds both passwords; the check and the site sign in as the site's own role.
    assert "ADMIN_DB_PASSWORD" in calls[apply] and "BIZE_DB_USER" not in calls[apply]
    assert "BIZE_DB_USER" not in calls[retire]  # the owner's job
    for call in (calls[check], calls[candidate], calls[start]):
        assert "BIZE_DB_USER" in call and "ADMIN_DB_PASSWORD" not in call
    # By name, never by value: not in a command line, and not in what the deploy prints.
    assert not any("PASSWORD=" in part or "own-login-secret" in part for call in state["calls"] for part in call)
    assert "own-login-secret" not in result.stdout + result.stderr


@pytest.mark.parametrize("step", ["role_apply", "role_check"])
def test_a_failed_database_login_leaves_the_running_admin_site_alone(admin, step):
    """A wrong or missing role must never lock staff out of the site that works."""
    _, run = admin
    result, state = run(step, {"workflow-engine-admin-test": {"running": True, "image": "old"}})
    assert result.returncode != 0 and "was not replaced" in result.stderr
    assert state["containers"] == {"workflow-engine-admin-test": {"running": True, "image": "old"}}
    assert not any(c[:2] in (["docker", "stop"], ["docker", "rm"]) for c in state["calls"])


def test_admin_site_without_its_database_password_stops_before_docker(admin):
    _, run = admin
    result, state = run("secrets")
    assert result.returncode != 0
    assert not any(c[0] == "docker" for c in state["calls"])


def test_s4_valkey_is_up_before_the_app_and_the_app_gets_its_password_by_name(deploy):
    """Design review S4: the shared rate-limit store starts before migrations and the app candidate."""
    deploy.run(valkey=False)
    assert deploy.result.returncode == 0, deploy.result.stderr
    calls = deploy.calls
    valkey_name = f"valkey-{deploy.kind}"
    runs = [i for i, c in enumerate(calls) if c[:2] == ["docker", "run"]]
    valkey_run = next(i for i in runs if valkey_name in calls[i])
    assert "-p" not in calls[valkey_run] and "--publish" not in calls[valkey_run]
    assert all(i > valkey_run for i in runs if i != valkey_run), "Valkey first, then migrations and the app"
    app_runs = [
        calls[i]
        for i in runs
        if "--name" in calls[i] and calls[i][calls[i].index("--name") + 1].startswith(deploy.app_name)
    ]
    assert app_runs and all("VALKEY_PASSWORD" in c for c in app_runs)
    assert not any("VALKEY_PASSWORD=" in x for c in calls for x in c), "passed by name, never by value"


def test_the_xero_sync_worker_starts_after_the_app_from_the_same_image(deploy):
    """XERO-BG-SYNC: the worker is the app's image with its own command and container, started once the app
    is live, with the app's own environment (it reads the same database and Xero credentials)."""
    deploy.run()
    assert deploy.result.returncode == 0, deploy.result.stderr
    worker = f"xero-sync-{deploy.kind}"
    runs = [c for c in deploy.calls if c[:2] == ["docker", "run"] and worker in c]
    assert len(runs) == 1
    run = runs[0]
    assert run[-5:] == ["uv", "run", "workflow", "xero", "worker"]
    image = run[-6]
    app_image = deploy.state["containers"][deploy.app_name]["image"]
    assert image == app_image
    assert "--restart" in run and "unless-stopped" in run
    assert any("workflow xero health" in part for part in run)
    calls = deploy.calls
    app_live = max(
        i
        for i, c in enumerate(calls)
        if c[:2] == ["docker", "run"] and "--name" in c and c[c.index("--name") + 1] == deploy.app_name
    )
    assert calls.index(run) > app_live
    for argument in (
        "ADMIN_DOCUMENTS_ROOT=/data/admin_documents",
        "workflow-engine-admin-documents:/data/admin_documents",
    ):
        assert argument not in calls[app_live]
        assert (argument in run) == (deploy.kind == "prod")
    key = "XERO_WEBHOOK_KEY" if deploy.kind == "prod" else "XERO_WEBHOOK_KEY_TEST"
    assert key in calls[app_live] and key not in run
    assert "--rm" not in run and not any("alembic" in part for part in run)  # it never migrates


def test_a_failed_xero_sync_worker_start_never_fails_the_deploy(deploy):
    deploy.run("xero_start")
    assert deploy.result.returncode == 0, deploy.result.stderr
    assert "did not start" in deploy.result.stderr
    app = deploy.state["containers"][deploy.app_name]
    assert app["running"] and app["image"] != "old"
