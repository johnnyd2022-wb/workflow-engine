"""Real time end to end: a real Pulse process, the in-process app, two browsers (spec .agents/specs/pulse.md).

AC22: a ping from one browser reaches the other through Pulse within 1000 ms.
AC23: with Pulse killed, the client reports 'fallback', the page's poll runs, and nothing logs a
console error.

Pulse is built from services/pulse with the Go toolchain; without Go these skip with a reason.
The page is any signed-in page: pulse.js is in the shell, idle until Pulse.on() is called.
"""

from __future__ import annotations

import os
import secrets
import shutil
import socket
import subprocess
import time
import urllib.request
from pathlib import Path
from urllib.parse import quote

import pytest

from tests.e2e.conftest import assert_clean_page, attach_probe

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVICE_DIR = REPO_ROOT / "services" / "pulse"
PAGE = "/core/settings"


def _go() -> str | None:
    found = shutil.which("go") or str(Path.home() / ".local" / "go" / "bin" / "go")
    return found if Path(found).exists() else None


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _database_url() -> str:
    from app.utils.config_loader import config

    user, password = quote(config.db_user, safe=""), quote(config.db_password or "", safe="")
    return f"postgres://{user}:{password}@{config.db_host}:{config.db_port}/{quote(config.db_name, safe='')}?sslmode=disable"


@pytest.fixture(scope="module")
def pulse_binary(tmp_path_factory) -> Path:
    go = _go()
    if not go:
        pytest.skip("Go is not installed: cannot build Pulse for the real-time e2e tests")
    out = tmp_path_factory.mktemp("pulse") / "pulse"
    subprocess.run([go, "build", "-o", str(out), "./cmd/pulse"], cwd=SERVICE_DIR, check=True)  # noqa: S603
    return out


class PulseProcess:
    def __init__(self, binary: Path, app_url: str, secret: str):
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        env = {
            **os.environ,
            "PULSE_ADDR": f"127.0.0.1:{self.port}",
            "PULSE_METRICS_ADDR": f"127.0.0.1:{_free_port()}",
            "PULSE_TICKET_SECRET": secret,
            "PULSE_DATABASE_URL": _database_url(),
            "PULSE_ALLOWED_ORIGINS": app_url,
            "PULSE_LOG_LEVEL": "warning",
        }
        self.proc = subprocess.Popen([str(binary)], env=env)  # noqa: S603
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"{self.url}/readyz", timeout=1) as resp:  # noqa: S310
                    if resp.status == 200:
                        return
            except OSError:
                time.sleep(0.1)
        self.kill()
        pytest.fail("Pulse did not become ready (is the test database up?)")

    def kill(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=5)


@pytest.fixture()
def pulse(pulse_binary, app_url):
    """A running Pulse, with the in-process app pointed at it (settings are read per request)."""
    secret = secrets.token_hex(32)
    process = PulseProcess(pulse_binary, app_url, secret)
    saved = {k: os.environ.get(k) for k in ("PULSE_ENABLED", "PULSE_PUBLIC_URL", "PULSE_TICKET_SECRET")}
    os.environ.update({"PULSE_ENABLED": "1", "PULSE_PUBLIC_URL": process.url, "PULSE_TICKET_SECRET": secret})
    try:
        yield process
    finally:
        process.kill()
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _page(browser, storage_state_path, app_url):
    context = browser.new_context(base_url=app_url, ignore_https_errors=True, storage_state=storage_state_path)
    page = context.new_page()
    attach_probe(page)
    page.goto(PAGE)
    page.wait_for_function("() => window.Pulse && typeof window.Pulse.on === 'function'")
    return context, page


SUBSCRIBE = """async (opts) => {
  const me = await (await fetch('/auth/me', {credentials: 'same-origin'})).json();
  const user = (me.user || me).id;
  window.__pulse = {got: [], statuses: [], polls: 0, user};
  Pulse.onStatus((s) => window.__pulse.statuses.push(s));
  Pulse.on('user:' + user, 'pulse.ping', (hint) => window.__pulse.got.push({hint, at: Date.now()}),
           {fallback: () => { window.__pulse.polls += 1; }, pollMs: opts.pollMs, safetyNetMs: 60000});
  return user;
}"""

PING = """async () => {
  const token = document.querySelector('meta[name="csrf-token"]').content;
  const sentAt = Date.now();
  const resp = await fetch('/api/realtime/ping', {method: 'POST', credentials: 'same-origin',
                                                  headers: {'X-CSRFToken': token}});
  return {sentAt, answeredAt: Date.now(), status: resp.status, body: await resp.json()};
}"""


def test_a_ping_in_one_browser_reaches_the_other_within_a_second(pulse, browser, storage_state_path, app_url):
    """AC22."""
    sender_ctx, sender = _page(browser, storage_state_path, app_url)
    receiver_ctx, receiver = _page(browser, storage_state_path, app_url)
    try:
        user = receiver.evaluate(SUBSCRIBE, {"pollMs": 15000})
        receiver.wait_for_function("() => Pulse.status() === 'live'", timeout=5000)

        sent = sender.evaluate(PING)
        assert sent["status"] == 200 and sent["body"]["sent"] is True, sent
        receiver.wait_for_function("() => window.__pulse.got.length > 0", timeout=2000)
        got = receiver.evaluate("() => window.__pulse.got")
        assert len(got) == 1
        hint = got[0]["hint"]
        assert hint == {"topic": f"user:{user}", "kind": "pulse.ping", "ids": [], "cursor": sent["body"]["cursor"]}
        latency_from_request = got[0]["at"] - sent["sentAt"]
        latency_from_response = got[0]["at"] - sent["answeredAt"]
        print(f"pulse e2e: {latency_from_request} ms from ping request, {latency_from_response} ms from its response")
        assert latency_from_request < 1000, f"hint took {latency_from_request} ms"
        assert receiver.evaluate("() => window.__pulse.polls") == 0, "no fallback poll while live"
        assert_clean_page(receiver)
        assert_clean_page(sender)
    finally:
        sender_ctx.close()
        receiver_ctx.close()


def test_with_pulse_killed_the_page_falls_back_to_its_poll(pulse, browser, storage_state_path, app_url):
    """AC23."""
    ctx, page = _page(browser, storage_state_path, app_url)
    try:
        page.evaluate(SUBSCRIBE, {"pollMs": 300})
        page.wait_for_function("() => Pulse.status() === 'live'", timeout=5000)
        pulse.kill()
        page.wait_for_function("() => Pulse.status() === 'fallback'", timeout=5000)
        page.wait_for_function("() => window.__pulse.polls >= 2", timeout=5000)
        statuses = page.evaluate("() => window.__pulse.statuses")
        assert statuses[:3] == ["idle", "connecting", "live"] and "fallback" in statuses, statuses
        # Killing Pulse cuts the open stream and refuses the reconnects. Chromium itself logs those
        # as network lines ("Failed to load resource: net::ERR_INCOMPLETE_CHUNKED_ENCODING" for the
        # cut stream, which names no URL, and connection refused for the retries). Only those exact
        # browser network lines are expected; anything from a script still fails the page.
        browser_network = ("net::ERR_INCOMPLETE_CHUNKED_ENCODING", "net::ERR_CONNECTION_REFUSED")
        page.probe.failed_requests = [r for r in page.probe.failed_requests if pulse.url not in r]
        page.probe.console_errors = [
            e
            for e in page.probe.console_errors
            if not (e.startswith("Failed to load resource: ") and e.endswith(browser_network))
            and not (pulse.url in e and "ERR_CONNECTION_REFUSED" in e)
        ]
        assert_clean_page(page)
    finally:
        ctx.close()


def test_with_real_time_switched_off_no_stream_is_opened(browser, storage_state_path, app_url, monkeypatch):
    """AC18 in the browser: the kill switch keeps every page on its poll, with no errors."""
    monkeypatch.setenv("PULSE_ENABLED", "0")
    ctx, page = _page(browser, storage_state_path, app_url)
    try:
        page.evaluate(SUBSCRIBE, {"pollMs": 300})
        page.wait_for_function("() => Pulse.status() === 'fallback'", timeout=5000)
        page.wait_for_function("() => window.__pulse.polls >= 2", timeout=5000)
        assert_clean_page(page)
    finally:
        ctx.close()
