"""Real time end to end: a real Pulse process, the in-process app, two browsers (spec .agents/specs/pulse.md).

AC22: a ping from one browser reaches the other through Pulse within 1000 ms.
AC23: with Pulse killed, the client reports 'fallback', the page's poll runs, and nothing logs a
console error except Chromium's own network lines for the cut stream and refused reconnects.
The kill switch reaches an open stream: switched off plus a pulse_control disconnect, the page
drops to its poll and gets no new stream. So does logout (wb PULSE-LOGOUT-REVOKE): the signed-out
page's stream is cut at once, not left delivering for up to PULSE_MAX_STREAM_AGE.

Pulse is built from services/pulse with the Go toolchain (or taken from PULSE_BINARY, as CI's
pulse_e2e job does); without either these skip with a reason, unless PULSE_E2E_REQUIRED=1.
The page is any signed-in page: pulse.js is in the shell, idle until Pulse.on() is called.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote

import pytest

from tests.e2e.conftest import assert_clean_page, attach_probe, login_through_ui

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
    # CI's pulse_e2e job runs the binary pulse_go built, and sets PULSE_E2E_REQUIRED so that a
    # missing binary or toolchain fails the job instead of quietly skipping the gate.
    required = os.getenv("PULSE_E2E_REQUIRED") == "1"
    prebuilt = os.getenv("PULSE_BINARY")
    if prebuilt:
        if not Path(prebuilt).is_file():
            pytest.fail(f"PULSE_BINARY={prebuilt} does not exist")
        return Path(prebuilt)
    go = _go()
    if not go:
        if required:
            pytest.fail("PULSE_E2E_REQUIRED is set but there is no Pulse binary and no Go to build one")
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
        _drop_expected_outage_lines(page, pulse.url)
        assert_clean_page(page)
    finally:
        ctx.close()


# Killing Pulse cuts the open stream and refuses the reconnects, and Chromium logs both itself; no
# script can stop that. These exact lines are the whole allowance (AC23): the console line for a
# failed load names only the net error, so it is matched in full, and a failed request must be a GET
# of this Pulse's /sse with one of the two errors. Anything else, any script error included, fails.
OUTAGE_NET_ERRORS = ("net::ERR_INCOMPLETE_CHUNKED_ENCODING", "net::ERR_CONNECTION_REFUSED")


def _drop_expected_outage_lines(page, pulse_url: str) -> None:
    expected_console = {f"Failed to load resource: {err}" for err in OUTAGE_NET_ERRORS}
    page.probe.console_errors = [e for e in page.probe.console_errors if e not in expected_console]
    page.probe.failed_requests = [
        r
        for r in page.probe.failed_requests
        if not (r.startswith(f"GET {pulse_url}/sse?") and r.endswith(tuple(f" — {e}" for e in OUTAGE_NET_ERRORS)))
    ]


def test_the_kill_switch_reaches_an_open_stream(pulse, browser, storage_state_path, app_url, monkeypatch):
    """Review of MR !778, finding 3: switching real time off plus a pulse_control disconnect ends a
    stream that is already open. Pulse sends pulse.reauth, Flask answers {"enabled": false}, the page
    polls, and no new stream is opened."""
    from app.core.db import db_session
    from app.core.realtime.control import disconnect_streams

    ctx, page = _page(browser, storage_state_path, app_url)
    try:
        user = page.evaluate(SUBSCRIBE, {"pollMs": 300})
        page.wait_for_function("() => Pulse.status() === 'live'", timeout=5000)
        streams = []
        page.on("request", lambda req: streams.append(req.url) if "/sse?" in req.url else None)
        monkeypatch.setenv("PULSE_ENABLED", "0")
        disconnect_streams(user_id=user, session=db_session)
        db_session.commit()
        db_session.remove()
        page.wait_for_function("() => Pulse.status() === 'fallback'", timeout=5000)
        page.wait_for_function("() => window.__pulse.polls >= 2", timeout=5000)
        statuses = page.evaluate("() => window.__pulse.statuses")
        assert statuses[:3] == ["idle", "connecting", "live"] and statuses[-2:] == ["connecting", "fallback"], statuses
        assert streams == [], "no stream is opened once Flask says real time is off"
        assert_clean_page(page)
    finally:
        ctx.close()


def test_logout_cuts_an_open_stream(pulse, browser, app_url, fresh_user):
    """wb PULSE-LOGOUT-REVOKE (review of MR !811, finding 2). A stream is opened with a ticket, not the
    cookie, so before this a signed-out page's stream kept delivering hints until it reached its
    maximum age (15 minutes). Logout now cuts it: Pulse sends pulse.reauth, the re-ticket is refused
    (401, the session is revoked), the page stops, and a hint sent after logout never arrives."""
    from app.core.db import db_session
    from app.core.realtime.events import publish
    from app.core.realtime.topics import user_topic

    user = fresh_user()  # its own sign-in: logout revokes the session, and storage_state is shared
    ctx = browser.new_context(base_url=app_url, ignore_https_errors=True)
    page = ctx.new_page()
    try:
        attach_probe(page)
        login_through_ui(page, user["email"], user["password"])
        page.goto(PAGE)
        page.wait_for_function("() => window.Pulse && typeof window.Pulse.on === 'function'")
        user_id = page.evaluate(SUBSCRIBE, {"pollMs": 60000})
        page.wait_for_function("() => Pulse.status() === 'live'", timeout=5000)
        tickets = []
        page.on("response", lambda r: tickets.append(r.status) if r.url.endswith("/api/realtime/ticket") else None)

        # Signing out in another tab: same browser, same cookie, this page's stream still open.
        assert page.request.post("/auth/logout").status == 200

        page.wait_for_function("() => Pulse.status() === 'fallback'", timeout=5000)
        assert tickets == [401], f"the cut stream asks for one fresh ticket and is refused: {tickets}"
        publish(user_topic(user_id), "pulse.ping", cursor="after-logout", session=db_session)
        db_session.commit()
        db_session.remove()
        page.wait_for_timeout(1500)
        assert page.evaluate("() => window.__pulse.got") == [], "a hint reached the signed-out page"
        statuses = page.evaluate("() => window.__pulse.statuses")
        assert statuses[:3] == ["idle", "connecting", "live"] and statuses[-2:] == ["connecting", "fallback"], statuses
    finally:
        ctx.close()


MINT_TICKET = """async () => {
  const token = document.querySelector('meta[name="csrf-token"]').content;
  const resp = await fetch('/api/realtime/ticket', {method: 'POST', credentials: 'same-origin',
                                                    headers: {'X-CSRFToken': token, Accept: 'application/json'}});
  return resp.json();
}"""


def _open_sse(pulse, ticket: str, origin: str) -> tuple[int, str]:
    """Open /sse with a ticket, as a browser would; the status, and the refusal code if refused."""
    req = urllib.request.Request(f"{pulse.url}/sse?ticket={quote(ticket)}", headers={"Origin": origin})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310
            return resp.status, ""
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read() or b"{}").get("error", "")


def test_a_ticket_minted_before_logout_opens_no_stream_after_it(pulse, browser, app_url, fresh_user):
    """Review of MR !817, finding 1. A ticket lives 60 seconds and isn't tied to the session, so one
    minted just before logout and not yet spent (a reconnect in flight, or a copy) used to open a fresh
    stream after the cut, which then ran its full 15 minutes. Pulse now refuses it: ticket_cut_off."""
    user = fresh_user()
    ctx = browser.new_context(base_url=app_url, ignore_https_errors=True)
    page = ctx.new_page()
    try:
        login_through_ui(page, user["email"], user["password"])
        page.goto(PAGE)
        minted = page.evaluate(MINT_TICKET)
        assert minted["enabled"] is True, minted

        assert page.request.post("/auth/logout").status == 200

        assert _open_sse(pulse, minted["ticket"], app_url) == (401, "ticket_cut_off")
    finally:
        ctx.close()


def test_logout_on_one_device_leaves_the_other_streaming(pulse, browser, app_url, fresh_user):
    """Review of MR !817, the trade-off. Pulse can't tell one session's stream from another's, so logout
    cuts the person's other devices too. Each must re-ticket on its own still-valid session and go
    live again, stay signed in, and keep getting hints."""
    from app.core.db import db_session
    from app.core.realtime.events import publish
    from app.core.realtime.topics import user_topic

    user = fresh_user()
    leaving_ctx = browser.new_context(base_url=app_url, ignore_https_errors=True)
    staying_ctx = browser.new_context(base_url=app_url, ignore_https_errors=True)
    leaving, staying = leaving_ctx.new_page(), staying_ctx.new_page()
    try:
        attach_probe(staying)
        login_through_ui(leaving, user["email"], user["password"])
        login_through_ui(staying, user["email"], user["password"])
        staying.goto(PAGE)
        staying.wait_for_function("() => window.Pulse && typeof window.Pulse.on === 'function'")
        user_id = staying.evaluate(SUBSCRIBE, {"pollMs": 60000})
        staying.wait_for_function("() => Pulse.status() === 'live'", timeout=5000)

        assert leaving.request.post("/auth/logout").status == 200

        # Cut (pulse.reauth -> 'connecting'), then live again on a fresh ticket. A ticket minted in the
        # same second as the cut is refused once (ticket_cut_off); the client backs off and gets in.
        staying.wait_for_function(
            "() => { const s = window.__pulse.statuses; return s.length > 3 && s[s.length - 1] === 'live'; }",
            timeout=10000,
        )
        publish(user_topic(user_id), "pulse.ping", cursor="after-other-logout", session=db_session)
        db_session.commit()
        db_session.remove()
        staying.wait_for_function("() => window.__pulse.got.length === 1", timeout=3000)
        assert staying.request.get("/auth/csrf-token").status == 200, "the other device was signed out"
        statuses = staying.evaluate("() => window.__pulse.statuses")
        assert statuses[:4] == ["idle", "connecting", "live", "connecting"], statuses
        assert_clean_page(staying)
    finally:
        leaving_ctx.close()
        staying_ctx.close()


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
