"""``workflow pulse start|stop|status|disconnect``: run Pulse, the real-time service, next to ``workflow start``.

Local only. Builds ``services/pulse`` with the Go toolchain, runs it in the background on
``[realtime] public_url``'s port, and keeps its pid and log in ``.cache/pulse/``. Pulse and
Flask must share the ticket secret: both read ``PULSE_TICKET_SECRET`` from the environment, or
the KeePassXC entry ``[realtime] keepass_secret_entry``.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote, urlsplit

import click

from app.utils.config_loader import config as app_config

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVICE_DIR = REPO_ROOT / "services" / "pulse"
STATE_DIR = REPO_ROOT / ".cache" / "pulse"
BINARY = STATE_DIR / "pulse"
PID_FILE = STATE_DIR / "pulse.pid"
LOG_FILE = STATE_DIR / "pulse.log"


def _require_local() -> None:
    if app_config.environment != "local":
        raise click.ClickException("workflow pulse runs Pulse locally only (ENVIRONMENT unset or local).")


def _go() -> str:
    found = shutil.which("go") or str(Path.home() / ".local" / "go" / "bin" / "go")
    if not Path(found).exists():
        raise click.ClickException("Go is not installed. See services/pulse/README.md (Local development).")
    return found


def _public_url() -> str:
    return (os.getenv("PULSE_PUBLIC_URL") or app_config.get("realtime", "public_url", "http://localhost:8090")).rstrip(
        "/"
    )


def _secret() -> str:
    secret = os.getenv("PULSE_TICKET_SECRET", "")
    if secret:
        return secret
    from app.core.realtime.settings import DEFAULT_KEEPASS_ENTRY, _keepass_secret

    return _keepass_secret(app_config.get("realtime", "keepass_secret_entry", DEFAULT_KEEPASS_ENTRY))


def _database_url() -> str:
    user = quote(app_config.db_user, safe="")
    password = quote(app_config.db_password or "", safe="")
    return (
        f"postgres://{user}:{password}@{app_config.db_host}:{app_config.db_port}/{quote(app_config.db_name, safe='')}"
    )


def _app_origins() -> str:
    port = app_config.get("app", "port", "8005")
    return ",".join(f"{scheme}://{host}:{port}" for scheme in ("https", "http") for host in ("localhost", "127.0.0.1"))


def _running_pid() -> int | None:
    try:
        pid = int(PID_FILE.read_text().strip())
        os.kill(pid, 0)
        return pid
    except (FileNotFoundError, ValueError, ProcessLookupError, PermissionError):
        return None


def _ready(url: str) -> bool:
    if urlsplit(url).scheme not in {"http", "https"}:
        return False  # urllib also opens file:// URLs; [realtime] public_url must be http(s)
    try:
        with urllib.request.urlopen(f"{url}/readyz", timeout=2) as resp:  # noqa: S310 -- local http URL from config
            return resp.status == 200
    except (urllib.error.URLError, OSError):
        return False


@click.group()
def pulse():
    """Run Pulse, the real-time service, locally."""


@pulse.command()
def start():
    """Build and start Pulse in the background."""
    _require_local()
    if pid := _running_pid():
        click.echo(f"Pulse is already running (pid {pid}).")
        return
    secret = _secret()
    if len(secret.encode()) < 32:
        raise click.ClickException(
            "No ticket secret. Add the KeePassXC entry workflow-engine/pulse/ticket_secret (32+ random characters), "
            "or export PULSE_TICKET_SECRET in the shell that runs both `workflow start` and `workflow pulse start`."
        )
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    click.echo("Building Pulse...")
    subprocess.run([_go(), "build", "-o", str(BINARY), "./cmd/pulse"], cwd=SERVICE_DIR, check=True)  # noqa: S603

    url = _public_url()
    port = urlsplit(url).port or 8090
    env = {
        **os.environ,
        "PULSE_ADDR": f"127.0.0.1:{port}",
        "PULSE_METRICS_ADDR": os.getenv("PULSE_METRICS_ADDR", "127.0.0.1:9090"),
        "PULSE_TICKET_SECRET": secret,
        "PULSE_DATABASE_URL": _database_url(),
        "PULSE_ALLOWED_ORIGINS": os.getenv("PULSE_ALLOWED_ORIGINS", _app_origins()),
    }
    with LOG_FILE.open("ab") as log:
        proc = subprocess.Popen(  # noqa: S603
            [str(BINARY)], cwd=SERVICE_DIR, env=env, stdout=log, stderr=log, start_new_session=True
        )
    PID_FILE.write_text(str(proc.pid))
    for _ in range(50):
        if proc.poll() is not None:
            raise click.ClickException(f"Pulse exited at start; see {LOG_FILE}")
        if _ready(url):
            click.echo(f"Pulse is up at {url} (pid {proc.pid}). Log: {LOG_FILE}")
            return
        time.sleep(0.2)
    click.echo(f"Pulse started (pid {proc.pid}) but is not ready yet: is the database up? Log: {LOG_FILE}")


@pulse.command()
def stop():
    """Stop the background Pulse."""
    pid = _running_pid()
    if not pid:
        click.echo("Pulse is not running.")
        PID_FILE.unlink(missing_ok=True)
        return
    os.kill(pid, signal.SIGTERM)
    for _ in range(60):
        if _running_pid() is None:
            break
        time.sleep(0.2)
    PID_FILE.unlink(missing_ok=True)
    click.echo(f"Pulse stopped (pid {pid}).")


@pulse.command()
def status():
    """Say whether Pulse is running and listening."""
    pid = _running_pid()
    url = _public_url()
    if not pid:
        click.echo("Pulse: not running.")
        raise SystemExit(1)
    click.echo(f"Pulse: running (pid {pid}) at {url}, {'ready' if _ready(url) else 'NOT ready (bus not listening)'}.")


@pulse.command()
@click.option("--user", "user_id", help="Only this user's streams (a user id).")
@click.option("--org", "org_id", help="Only this organisation's streams (an org id).")
def disconnect(user_id: str | None, org_id: str | None):
    """End open Pulse streams now, so they must re-ticket through Flask.

    Use it after switching real time off (``PULSE_ENABLED=0``) or revoking someone's access:
    every matching stream gets pulse.reauth, and Flask refuses the new ticket. Works against
    whichever database this environment points at, so Pulse instances there all act on it.
    """
    from uuid import UUID

    from app.core.db import db_session
    from app.core.realtime.control import disconnect_streams

    for name, value in (("--user", user_id), ("--org", org_id)):
        if value is not None:
            try:
                UUID(value)
            except ValueError:
                raise click.BadParameter(f"{value!r} is not an id", param_hint=name) from None
    try:
        payload = disconnect_streams(user_id=user_id, org_id=org_id, session=db_session)
        db_session.commit()
    finally:
        db_session.remove()
    click.echo(f"Sent pulse_control {payload}.")
