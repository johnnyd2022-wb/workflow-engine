"""The Xero sync line in a browser (spec .agents/specs/xero_sync.md AC7, AC8).

"Sync now" only queues a sync: the button turns to "Syncing…" at once, nothing waits on Xero, and when the
Xero sync worker has run it the line says "Last synced from Xero: just now" without a reload. A failed run
shows plain words; with the kill switch off the line says so and the button can't be pressed.

Same harness as test_crm_contact_sync_ui.py: Playwright routes every request into the Flask test client, and
Xero is faked at XeroAPIClient's fetch methods. The worker runs in the test, only for this test's org.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from playwright.sync_api import expect

from app.features.crm.models.xero_sync_job import XeroSyncJob
from app.features.crm.services import xero_api_client as xero_api_client_module
from app.features.xero_sync.models.heartbeat import XeroSyncHeartbeat
from app.features.xero_sync.models.sync_request import XeroSyncRequest
from app.features.xero_sync.services.settings import XeroSyncSettings
from app.features.xero_sync.services.worker import XeroSyncWorker
from tests import test_crm as crm_fixtures
from tests.e2e import test_crm_contact_sync_ui as contact_sync_ui
from tests.test_crm_contact_sync import _connect

pytestmark = pytest.mark.e2e

db = crm_fixtures.db
org = crm_fixtures.org
user = crm_fixtures.user
client = contact_sync_ui.client
sales_page = contact_sync_ui.sales_page

INTEGRATIONS = "https://crm.test/core/integrations"
# The line polls every 4 s while a sync is queued; allow two polls.
POLL_WAIT_MS = 12_000


@pytest.fixture()
def xero(monkeypatch):
    calls = []

    def fetch(name):
        def call(self, **kwargs):
            calls.append(name)
            return []

        return call

    def unfaked(self):
        calls.append("unfaked")
        raise AssertionError("a test tried to reach the real Xero API")

    monkeypatch.setattr(xero_api_client_module.XeroAPIClient, "get_all_contacts", fetch("contacts"))
    monkeypatch.setattr(xero_api_client_module.XeroAPIClient, "get_all_invoices", fetch("invoices"))
    monkeypatch.setattr(xero_api_client_module.XeroAPIClient, "fetch_all_credit_notes", fetch("credit_notes"))
    monkeypatch.setattr(xero_api_client_module.XeroAPIClient, "_get_api_client", unfaked)
    yield calls
    assert "unfaked" not in calls


def _synced(db, org_id, minutes_ago):
    now = datetime.now(UTC)
    db.add(
        XeroSyncJob(
            org_id=org_id,
            xero_tenant_id="fake-tenant-id",
            sync_type="incremental",
            status="completed",
            started_at=now - timedelta(minutes=minutes_ago, seconds=30),
            completed_at=now - timedelta(minutes=minutes_ago),
            triggered_by="scheduled",
        )
    )
    db.commit()


def _worker_beat(db, seconds_ago=0):
    """A Xero sync worker's heartbeat. The status only reports the worker alive within 2 minutes of one."""
    db.query(XeroSyncHeartbeat).delete()
    if seconds_ago is not None:
        at = datetime.now(UTC) - timedelta(seconds=seconds_ago)
        db.add(
            XeroSyncHeartbeat(worker_id="e2e-worker", hostname="e2e", pid=1, enabled=True, started_at=at, beat_at=at)
        )
    db.commit()


def _line(page):
    return page.locator("[data-xero-sync-line]")


def test_sync_now_queues_shows_syncing_then_last_synced_without_a_reload(xero, sales_page, db, org):
    page = sales_page
    _connect(db, org.id)
    _worker_beat(db)
    _synced(db, org.id, minutes_ago=42)
    page.goto(INTEGRATIONS)
    expect(_line(page)).to_have_text("Last synced from Xero: 42 min ago")

    page.locator("[data-xero-sync-now]").click()

    expect(page.locator("[data-xero-sync-now]")).to_have_text("Syncing…")
    expect(page.locator("[data-xero-sync-now]")).to_be_disabled()
    expect(_line(page)).to_have_text("Syncing with Xero…")
    assert xero == []  # pressing it asked Xero for nothing
    db.expire_all()
    (queued,) = db.query(XeroSyncRequest).filter(XeroSyncRequest.org_id == org.id).all()
    assert (queued.kind, queued.status) == ("full", "queued")

    XeroSyncWorker(settings=XeroSyncSettings(enabled=True)).run_pending(org_ids=[org.id])

    expect(_line(page)).to_have_text("Last synced from Xero: just now", timeout=POLL_WAIT_MS)
    expect(page.locator("[data-xero-sync-now]")).to_have_text("Sync now")
    expect(page.locator("[data-xero-sync-error]")).to_be_hidden()
    assert sorted(set(xero)) == ["contacts", "credit_notes", "invoices"]


def test_an_idle_page_refreshes_when_a_background_sync_finished_between_status_reads(xero, sales_page, db, org):
    from app.features.xero_sync.services.queue import enqueue_sync

    page = sales_page
    _connect(db, org.id)
    _worker_beat(db)
    _synced(db, org.id, minutes_ago=42)
    page.goto(INTEGRATIONS)
    expect(_line(page)).to_have_text("Last synced from Xero: 42 min ago")
    page.evaluate("""
        () => {
            window.reviewSyncEvents = 0;
            window.addEventListener('xero-synced', () => window.reviewSyncEvents++);
        }
    """)

    enqueue_sync(db, org.id, "incremental", triggered_by="scheduled")
    db.commit()
    XeroSyncWorker(settings=XeroSyncSettings(enabled=True)).run_pending(org_ids=[org.id])
    assert sorted(set(xero)) == ["contacts", "credit_notes", "invoices"]
    # The Pulse hint and disabled-Pulse fallback call this same status loader from idle.
    page.evaluate("() => Alpine.$data(document.querySelector('[data-xero-sync]')).load()")
    expect(_line(page)).to_have_text("Last synced from Xero: just now")
    assert page.evaluate("window.reviewSyncEvents") == 1


def test_a_failed_run_shows_plain_words_not_the_error(xero, sales_page, db, org, monkeypatch):
    page = sales_page
    _connect(db, org.id)
    _worker_beat(db)
    _synced(db, org.id, minutes_ago=95)

    def broken(self, **kwargs):
        raise RuntimeError("SECRET relation xero_invoices detail")

    monkeypatch.setattr(xero_api_client_module.XeroAPIClient, "get_all_contacts", broken)
    monkeypatch.setattr(xero_api_client_module.XeroAPIClient, "get_all_invoices", broken)
    monkeypatch.setattr(xero_api_client_module.XeroAPIClient, "fetch_all_credit_notes", broken)
    page.goto(INTEGRATIONS)
    page.locator("[data-xero-sync-now]").click()
    expect(_line(page)).to_have_text("Syncing with Xero…")

    XeroSyncWorker(settings=XeroSyncSettings(enabled=True)).run_pending(org_ids=[org.id])

    error = page.locator("[data-xero-sync-error]")
    expect(error).to_have_text("The last Xero sync didn't finish. It will try again by itself.", timeout=POLL_WAIT_MS)
    expect(_line(page)).to_have_text("Last synced from Xero: 1 hour ago")
    assert "SECRET" not in page.content()


def test_switched_off_the_line_says_so_and_the_button_cannot_queue(xero, sales_page, db, org, monkeypatch):
    page = sales_page
    _connect(db, org.id)
    _synced(db, org.id, minutes_ago=5)
    monkeypatch.setenv("BIZE_XERO_SYNC_ENABLED", "0")

    page.goto(INTEGRATIONS)

    expect(_line(page)).to_have_text("Xero sync is switched off on this server.")
    expect(page.locator("[data-xero-sync-now]")).to_be_disabled()
    db.expire_all()
    assert db.query(XeroSyncRequest).filter(XeroSyncRequest.org_id == org.id).count() == 0


def test_with_no_worker_running_the_line_says_the_service_is_down_not_syncing(xero, sales_page, db, org):
    """Test, 2026-12-08: no xero-sync-test container, so a queued sync showed "Syncing…" for ever."""
    page = sales_page
    _connect(db, org.id)
    _synced(db, org.id, minutes_ago=42)
    _worker_beat(db, seconds_ago=None)  # no worker has ever beaten
    page.goto(INTEGRATIONS)
    expect(_line(page)).to_have_text("Xero sync service is down")
    button = page.locator("[data-xero-sync-now]")
    expect(button).to_have_text("Sync now")
    expect(button).to_be_disabled()
    down = page.locator("[data-xero-sync-down]")
    expect(down).to_be_visible()
    expect(down).to_contain_text("contact support")
    expect(page.locator("[data-xero-sync-stale]")).to_be_hidden()


def test_a_sync_queued_while_the_worker_is_down_says_so_then_runs_once_it_is_back(xero, sales_page, db, org):
    page = sales_page
    _connect(db, org.id)
    _synced(db, org.id, minutes_ago=42)
    _worker_beat(db)
    page.goto(INTEGRATIONS)
    expect(_line(page)).to_have_text("Last synced from Xero: 42 min ago")

    _worker_beat(db, seconds_ago=180)  # the worker stops: its last beat is older than 2 minutes
    page.locator("[data-xero-sync-now]").click()

    expect(_line(page)).to_have_text("Xero sync service is down", timeout=POLL_WAIT_MS)
    expect(page.locator("[data-xero-sync-now]")).to_have_text("Sync now")
    expect(page.locator("[data-xero-sync-down]")).to_be_visible()
    db.expire_all()
    (queued,) = db.query(XeroSyncRequest).filter(XeroSyncRequest.org_id == org.id).all()
    assert queued.status == "queued"  # kept for when the worker is back

    _worker_beat(db)
    page.evaluate("() => Alpine.$data(document.querySelector('[data-xero-sync]')).load()")
    expect(_line(page)).to_have_text("Syncing with Xero…")
    expect(page.locator("[data-xero-sync-down]")).to_be_hidden()
    XeroSyncWorker(settings=XeroSyncSettings(enabled=True)).run_pending(org_ids=[org.id])
    expect(_line(page)).to_have_text("Last synced from Xero: just now", timeout=POLL_WAIT_MS)


def test_switched_off_wins_over_service_down(xero, sales_page, db, org, monkeypatch):
    page = sales_page
    _connect(db, org.id)
    _worker_beat(db, seconds_ago=None)
    monkeypatch.setenv("BIZE_XERO_SYNC_ENABLED", "0")
    page.goto(INTEGRATIONS)
    expect(_line(page)).to_have_text("Xero sync is switched off on this server.")
    expect(page.locator("[data-xero-sync-down]")).to_be_hidden()


def test_the_sync_now_button_is_removable_in_the_template_alone():
    """The founder may drop the button later: it is one include, and the component never looks it up."""
    root = Path(__file__).resolve().parents[2] / "app" / "features" / "crm" / "frontend"
    partial = (root / "templates" / "crm" / "_xero_sync.html").read_text()
    script = (root / "js" / "xero-sync-status.js").read_text()

    assert partial.count('{% include "crm/_xero_sync_button.html" %}') == 1
    assert "data-xero-sync-now" not in partial  # the button's markup lives only in its include
    assert "data-xero-sync-now" not in script and "$refs" not in script
