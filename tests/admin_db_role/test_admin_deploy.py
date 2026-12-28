"""``scripts/run_admin.sh`` never leaves staff without a working site, whatever stops it (WB AUDIT-ADMIN-SECRETS).

The real script runs in a disposable checkout with a fake Docker, but its three database steps are the real ones,
on this server's real logins. A "site" is a container whose login is tried for real: the old one reads every column
of ``users``, as the site did before AUDIT-ADMIN-SECRETS, and the new one must pass its own start-up check.
"""

import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from psycopg2 import sql
from sqlalchemy.engine import make_url

from app.admin_site.db_role import ROLES, RoleError, apply_role, retire_role
from app.core.db import engine
from tests.admin_db_role.conftest import one_worker_at_a_time

ROOT = Path(__file__).resolve().parents[2]
SITE = "workflow-engine-admin-test"
OLD, NEW = ROLES

FAKE = r"""import fcntl, json, os, pathlib, signal, sys
sys.path.insert(0, os.environ["REAL_ROOT"])
import psycopg2
from app.admin_site import db_role

path = pathlib.Path(os.environ["DEPLOY_STATE"])
lock = (path.parent / "state.lock").open("w")
fcntl.flock(lock, fcntl.LOCK_EX)
s = json.loads(path.read_text())
command, a = pathlib.Path(sys.argv[0]).name, sys.argv[1:]
step, rc, out = len(s["calls"]), 0, ""
s["calls"].append([command, *a])
site, containers = os.environ["DEPLOY_APP"], s["containers"]


def stop_the_deploy(when):
    if when == "before" and s["stop"] and s["stop"][:2] == [step, "fails"]:
        path.write_text(json.dumps(s))
        sys.exit(1)
    if s["stop"] and s["stop"][:2] == [step, when]:
        path.write_text(json.dumps(s))
        os.kill(int(os.environ["DEPLOY_SCRIPT_PID"]), s["stop"][2])
        if when == "before":
            sys.exit(1)


def connect(user, password):
    dsn = json.loads(os.environ["REAL_DSN"])
    return psycopg2.connect(**{**dsn, **({"user": user, "password": password} if user else {})})


def works(name):
    box = containers.get(name)
    if not box or not box["running"] or box["image"] == s["broken"]:
        return False
    try:
        conn = connect(box["login"], box["password"])
        if box["image"] == "old":
            conn.cursor().execute("SELECT * FROM users LIMIT 1")
        else:
            db_role.require_restricted_role(conn)
        return True
    except (psycopg2.Error, db_role.RoleError):
        return False


stop_the_deploy("before")
if command == "curl":
    rc = int(not works(site))
elif command == "docker":
    op, name = a[0], a[-1]
    if op == "ps":
        out = "id" if name.removeprefix("name=^").removesuffix("$") in containers else ""
    elif op == "container" or op == "inspect":
        box = containers.get(name)
        rc = int(box is None or (s["no_state"] and "BIZE_DB_USER" not in a[-2]))
        if not rc and "-f" in a:
            out = box["login"] if "BIZE_DB_USER" in a[a.index("-f") + 1] else str(box["running"]).lower()
    elif op == "exec":
        rc = int(not works(a[1]))
    elif op == "run":
        given = {a[i + 1] for i, part in enumerate(a) if part == "-e"}
        user = os.environ["BIZE_DB_USER"] if "BIZE_DB_USER" in given else None
        if "--rm" in a:
            task = a[a.index("admin-db-role") + 1]
            try:
                if s["fail"] == task:
                    raise db_role.RoleError("made to fail")
                # The owner's steps must be handed the owner's password, and the site's its own.
                expected = os.environ["ADMIN_PW"] if user else "owner-password"
                if os.environ["POSTGRES_PASSWORD"] != expected:
                    raise db_role.RoleError("handed the wrong password")
                conn = connect(user, os.environ["POSTGRES_PASSWORD"])
                if task == "apply":
                    db_role.apply_role(conn, os.environ["ADMIN_DB_PASSWORD"], name)
                elif task == "retire":
                    db_role.retire_role(conn, name)
                else:
                    db_role.require_restricted_role(conn)
            except (psycopg2.Error, db_role.RoleError) as error:
                rc, out = 1, str(error)
        else:
            name = a[a.index("--name") + 1]
            rc = int(name in containers or (name == site and any(b["running"] and n == s["port"] for n, b in containers.items())))
            if not rc:
                containers[name] = {"running": True, "image": "new", "login": user, "password": os.environ["POSTGRES_PASSWORD"]}
                if name == site:
                    s["port"] = name
    elif op == "rename":
        rc = int(a[2] in containers)
        if not rc:
            containers[a[2]] = containers.pop(a[1])
            if s["port"] == a[1]:
                s["port"] = a[2]
    elif op in ("stop", "start"):
        containers[name]["running"] = op == "start"
        if op == "start":
            s["port"] = name
    elif op == "rm":
        containers.pop(name, None)
path.write_text(json.dumps(s))
stop_the_deploy("after")
if out:
    print(out)
sys.exit(rc)
"""


@pytest.fixture
def deploy(tmp_path, role_password):
    with one_worker_at_a_time():
        made = Deploy(tmp_path, role_password)
        try:
            yield made
        finally:
            made.owner(lambda conn: apply_role(conn, role_password))
            made.owner(lambda conn: retire_role(conn, NEW))


class Deploy:
    def __init__(self, tmp_path, password):
        self.password, self.state, self.home = password, tmp_path / "state.json", tmp_path / "home"
        self.home.mkdir()
        self.repo = repo = tmp_path / "checkout"
        (repo / "scripts").mkdir(parents=True)
        for name in ("run_admin.sh", "deploy_common.sh"):
            shutil.copy2(ROOT / "scripts" / name, repo / "scripts" / name)
        (repo / "Dockerfile.multi").write_text("FROM scratch\n")
        origin = tmp_path / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
        for args in (
            ["init", "-q", "-b", "main"],
            ["add", "."],
            ["-c", "user.email=t@example.invalid", "-c", "user.name=T", "commit", "-qm", "fixture"],
            ["remote", "add", "origin", str(origin)],
            ["push", "-q", "origin", "main"],
        ):
            subprocess.run(["git", "-C", str(repo), *args], check=True)
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        for name, text in (("docker", FAKE), ("curl", FAKE), ("sleep", "")):
            (self.bin / name).write_text(f"#!{sys.executable}\n{text}")
            (self.bin / name).chmod(0o755)
        url = make_url(engine.url)
        self.dsn = {"host": url.host, "port": url.port, "dbname": url.database, "user": url.username}
        self.dsn["password"] = url.password

    def owner(self, step):
        conn = engine.raw_connection()
        try:
            return step(conn.driver_connection)
        finally:
            conn.close()

    def old_site(self):
        """The site as it runs today: on the first login, which can read every sign-in secret."""
        self.owner(lambda conn: retire_role(conn, NEW))
        self.owner(lambda conn: apply_role(conn, self.password, OLD))

        def widen(conn):
            with conn, conn.cursor() as cur:
                cur.execute(sql.SQL("GRANT SELECT ON users, two_factor_backup_codes TO {}").format(sql.Identifier(OLD)))

        self.owner(widen)
        return {SITE: {"running": True, "image": "old", "login": OLD, "password": self.password}}

    def run(self, containers=None, *, stop=None, fail=None, broken=None, password=None, no_state=False):
        containers = self.containers if containers is None else containers
        port = SITE if SITE in containers else None
        self.write(calls=[], containers=containers, port=port, stop=stop, fail=fail, broken=broken, no_state=no_state)
        env = {
            **os.environ,
            "HOME": str(self.home),
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "REAL_ROOT": str(ROOT),
            "REAL_DSN": json.dumps(self.dsn),
            "DEPLOY_STATE": str(self.state),
            "DEPLOY_APP": SITE,
            "DEPLOY_HEALTH_ATTEMPTS": "2",
            "POSTGRES_PASSWORD_TEST": "owner-password",
            "ADMIN_DB_PASSWORD_TEST": password or self.password,
            "ADMIN_PW": password or self.password,
            "XERO_TOKEN_ENCRYPTION_KEY_TEST": "x" * 40,
            "BACKUP_CODE_ENCRYPTION_KEY_TEST": "b" * 40,
        }
        # KeePassXC, for the values that don't matter here.
        (self.bin / "python3").write_text(f"#!{sys.executable}\nprint('a-secret-from-keepass')\n")
        (self.bin / "python3").chmod(0o755)
        script = f"export DEPLOY_SCRIPT_PID=$$; exec bash {self.repo}/scripts/run_admin.sh test"
        with (self.home / "out").open("w+") as output:
            process = subprocess.Popen(
                ["bash", "-c", script], env=env, stdout=output, stderr=output, start_new_session=True
            )
            code = process.wait(timeout=60)
            # A killed script's last command may still be finishing.
            with contextlib.suppress(ProcessLookupError):
                for _ in range(200):
                    os.killpg(process.pid, 0)
                    time.sleep(0.05)
            output.seek(0)
            self.output = output.read()
        return code

    def write(self, **state):
        self.state.write_text(json.dumps(state))

    def _read(self, key):
        return json.loads(self.state.read_text())[key]

    @property
    def calls(self):
        return self._read("calls")

    @property
    def containers(self):
        return self._read("containers")

    def site_works(self):
        """Whether the one site on the port can do what staff need, asked of the real database."""
        self.write(**{**json.loads(self.state.read_text()), "stop": None})
        env = {**os.environ, "REAL_ROOT": str(ROOT), "REAL_DSN": json.dumps(self.dsn), "DEPLOY_APP": SITE}
        env["DEPLOY_STATE"] = str(self.state)
        return subprocess.run([str(self.bin / "curl")], env=env, check=False).returncode == 0

    def logins_that_read_secrets(self):
        def ask(conn):
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT rolname FROM pg_roles WHERE rolname = ANY(%s) AND ("
                    "has_column_privilege(rolname, 'public.users', 'password_hash', 'SELECT') OR "
                    "has_column_privilege(rolname, 'public.two_factor_backup_codes', 'encrypted_code', 'SELECT'))",
                    (list(ROLES),),
                )
                return [name for (name,) in cur.fetchall()]

        return self.owner(ask)

    def usable_logins(self):
        def ask(conn):
            with conn.cursor() as cur:
                cur.execute("SELECT rolname FROM pg_roles WHERE rolname = ANY(%s) AND rolcanlogin", (list(ROLES),))
                return [name for (name,) in cur.fetchall()]

        return self.owner(ask)

    def assert_finished(self, login):
        """A deploy that says it worked: one new site, on its own login, and nothing left of the old one."""
        assert list(self.containers) == [SITE], self.output
        assert self.containers[SITE]["image"] == "new" and self.containers[SITE]["login"] == login
        assert self.site_works(), self.output
        assert self.usable_logins() == [login]
        assert self.logins_that_read_secrets() == []

    def assert_old_site_untouched(self):
        assert self.containers == {SITE: {"running": True, "image": "old", "login": OLD, "password": self.password}}
        assert self.site_works(), self.output


def test_a_successful_deploy_moves_the_site_and_switches_the_old_login_off(deploy):
    assert deploy.run(deploy.old_site()) == 0, deploy.output
    deploy.assert_finished(NEW)
    assert deploy.password not in deploy.output and "owner-password" not in deploy.output

    # And back again: the two logins take turns.
    assert deploy.run() == 0, deploy.output
    deploy.assert_finished(OLD)


def test_the_first_deploy_of_all_needs_no_old_site(deploy):
    assert deploy.run({}) == 0, deploy.output
    deploy.assert_finished(OLD)


@pytest.mark.parametrize("fail", ["apply", "check"])
def test_a_failed_login_step_leaves_the_old_site_working(deploy, fail):
    assert deploy.run(deploy.old_site(), fail=fail) != 0
    assert "was not replaced" in deploy.output
    deploy.assert_old_site_untouched()
    assert deploy.run() == 0, deploy.output
    deploy.assert_finished(NEW)


def test_a_new_site_that_does_not_answer_leaves_the_old_one_working(deploy):
    assert deploy.run(deploy.old_site(), broken="new") != 0
    deploy.assert_old_site_untouched()


def test_a_new_password_does_not_lock_the_running_site_out(deploy):
    new = "a-new-password-" + "y" * 32
    assert deploy.run(deploy.old_site(), fail="check", password=new) != 0
    deploy.assert_old_site_untouched()
    assert deploy.run(password=new) == 0, deploy.output
    deploy.assert_finished(NEW)


def test_an_old_login_that_cannot_be_switched_off_fails_the_deploy_and_the_next_one_finishes_it(deploy):
    assert deploy.run(deploy.old_site(), fail="retire") != 0
    assert "could not be switched off" in deploy.output and deploy.site_works()
    assert deploy.logins_that_read_secrets() == [OLD]  # why it must not be reported as a success
    assert deploy.run() == 0, deploy.output
    deploy.assert_finished(OLD)


def _steps(deploy):
    assert deploy.run(deploy.old_site()) == 0, deploy.output
    return range(len(deploy.calls))


@pytest.mark.parametrize("when", ["before", "after", "fails"])
def test_stopping_the_deploy_at_any_step_leaves_a_working_site(deploy, when):
    """Ctrl-C, a closed terminal or a shutdown, at every Docker command and health check in turn. Or, for
    "fails", that one command failing."""
    finished = 0
    for step in _steps(deploy):
        code = deploy.run(deploy.old_site(), stop=[step, when, signal.SIGTERM])
        assert deploy.site_works(), (step, deploy.output)
        if code == 0:  # too late to stop (the new site was live, so it finished the job), or it didn't matter
            finished += 1
            deploy.assert_finished(NEW)
            continue
        assert deploy.run() == 0, (step, deploy.output)
        assert list(deploy.containers) == [SITE]
        deploy.assert_finished(deploy.containers[SITE]["login"])
    # Once the new site is live a signal can't stop the last steps; one that fails is reported instead.
    assert finished or when == "before"


def test_an_old_container_that_cannot_be_removed_never_takes_the_working_site_down(deploy):
    """Its login is off, so putting it back would lock staff out. The retry meets another Docker failure while it
    looks at what is there and then can't finish, and staff keep a site that works through all of it."""
    assert deploy.run(deploy.old_site()) == 0, deploy.output
    removal = max(i for i, call in enumerate(deploy.calls) if call[:3] == ["docker", "rm", "-f"])
    # The steps that decide what to do with what is there. A failure after them is a failed deploy like any other.
    recovery = next(i for i, call in enumerate(deploy.calls) if "apply" in call)
    for step in range(recovery + 1):
        assert deploy.run(deploy.old_site(), stop=[removal, "fails"]) != 0
        assert "could not be removed" in deploy.output and deploy.site_works()
        assert deploy.usable_logins() == [NEW]
        assert deploy.run(stop=[step, "fails"], fail="check") != 0
        assert deploy.site_works(), (step, deploy.output)
    # And once Docker is well again, a rerun finishes.
    assert deploy.run() == 0, deploy.output
    deploy.assert_finished(deploy.containers[SITE]["login"])


def test_an_old_container_that_cannot_be_set_aside_keeps_its_login(deploy):
    """It still has the name a person or the next run would start again."""
    assert deploy.run(deploy.old_site()) == 0, deploy.output
    aside = max(i for i, call in enumerate(deploy.calls) if call[:2] == ["docker", "rename"])
    assert deploy.run(deploy.old_site(), stop=[aside, "fails"]) != 0
    assert "could not be set aside" in deploy.output and deploy.site_works()
    assert sorted(deploy.usable_logins()) == sorted(ROLES)
    assert deploy.run() == 0, deploy.output
    deploy.assert_finished(deploy.containers[SITE]["login"])


def test_a_lookup_that_fails_does_not_mean_the_new_site_is_down(deploy):
    """Killed after the swap, so both containers are there. Every state lookup in the next run fails."""
    assert deploy.run(deploy.old_site()) == 0, deploy.output
    live = max(i for i, call in enumerate(deploy.calls) if call[0] == "curl")
    deploy.run(deploy.old_site(), stop=[live, "after", signal.SIGKILL])
    both = deploy.containers
    assert set(both) == {SITE, f"{SITE}-previous"} and deploy.site_works()
    assert deploy.run(no_state=True) != 0
    assert "Docker isn't answering" in deploy.output and deploy.containers == both
    assert deploy.run() == 0, deploy.output
    deploy.assert_finished(deploy.containers[SITE]["login"])


def test_after_a_kill_at_any_step_the_next_run_brings_a_working_site_back_even_if_it_fails(deploy):
    """``kill -9`` or a power cut: nothing in the script can run then, so the next run must recover."""
    for step in _steps(deploy):
        deploy.run(deploy.old_site(), stop=[step, "after", signal.SIGKILL])
        assert deploy.run(fail="check") != 0
        assert deploy.site_works(), (step, deploy.output)
        assert deploy.run() == 0, (step, deploy.output)
        deploy.assert_finished(deploy.containers[SITE]["login"])


# ── Switching a login off ──────────────────────────────────────────────────────


def test_a_login_that_is_switched_off_can_do_nothing_and_can_be_switched_on_again(deploy):
    deploy.old_site()
    deploy.owner(lambda conn: retire_role(conn, OLD))
    deploy.owner(lambda conn: retire_role(conn, OLD))  # safe to repeat
    assert OLD not in deploy.usable_logins()

    def leftovers(conn):
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM information_schema.column_privileges WHERE grantee = %s AND table_schema = 'public'",
                (OLD,),
            )
            return cur.fetchone()[0]

    assert deploy.owner(leftovers) == 0
    deploy.owner(lambda conn: apply_role(conn, deploy.password, OLD))
    assert OLD in deploy.usable_logins() and deploy.logins_that_read_secrets() == []


def test_only_the_sites_own_logins_can_be_changed(deploy):
    for step in (lambda conn: retire_role(conn, "workflow_rw"), lambda conn: apply_role(conn, None, "workflow_rw")):
        with pytest.raises(RoleError, match="not one of the admin site's logins"):
            deploy.owner(step)
