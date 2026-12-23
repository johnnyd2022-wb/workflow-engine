"""Moving to another Xero organisation, in the browser (SALES-NX-CONNECT). Xero is scripted."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from playwright.sync_api import expect

from app.features.crm.models.xero_pending_connection import XeroPendingConnection
from app.features.crm.sales_calendar import sales_today
from app.features.crm.services.xero_oauth_service import XeroOAuthService
from tests.e2e import test_crm_contact_sync_ui as contact_ui
from tests.sales_xero_helpers import FULL_SCOPES, ScriptedXero, remote_contact, remote_invoice, remote_line, sync

pytestmark = pytest.mark.e2e

db = contact_ui.db
org = contact_ui.org
user = contact_ui.user
client = contact_ui.client
sales_page = contact_ui.sales_page

SITE = "https://crm.test"
PICKER = "/crm/xero/select-tenant"


def _books(name, *sales):
    """A Xero organisation with one customer and sales of (quantity, days ago, number)."""
    fake = ScriptedXero(name=name)
    bar = remote_contact("Harbour Bar")
    fake.contacts.append(bar)
    for quantity, days, number in sales:
        fake.invoices.append(
            remote_invoice(
                bar,
                [remote_line("WG700", quantity)],
                invoice_number=number,
                date=sales_today() - timedelta(days=days),
            )
        )
    return fake


@pytest.fixture
def move(db, org, client, sales_page, monkeypatch):
    """Connected to First Books, and back from Xero having picked Second Books, which has a copy of its sale."""
    org_id = org.id
    first = _books("First Books", (3, 10, "INV-1")).install(monkeypatch).connect(db, org_id)
    sync(db, org_id)
    second = _books("Second Books", (3, 10, "INV-1"), (1, 2, "INV-2"))
    tokens = {"access_token": "new", "refresh_token": "new", "expires_in": 3600, "scope": FULL_SCOPES}
    monkeypatch.setattr(XeroOAuthService, "exchange_code", Mock(return_value=tokens))
    chosen = {"id": "", "tenantId": second.tenant_id, "tenantName": second.name, "tenantType": "ORGANISATION"}
    monkeypatch.setattr(XeroOAuthService, "get_connections", Mock(return_value=[chosen]))
    with client.session_transaction() as session:
        session["_xero_oauth_state"] = "state"
    # The browser follows a redirect past the in-process proxy, so these two are followed here.
    assert client.get("/crm/xero/callback?state=state&code=c").location == PICKER

    def confirm(route):
        if route.request.method != "POST":
            return route.fallback()
        answer = client.post(PICKER, data=route.request.post_data, content_type="application/x-www-form-urlencoded")
        body = f"<script>location.replace({answer.location!r})</script>" if answer.location else answer.data
        return route.fulfill(status=200, body=body, content_type="text/html; charset=utf-8")

    sales_page.route(f"**{PICKER}", confirm)
    yield SimpleNamespace(org_id=org_id, first=first, second=second, back=f"{SITE}{PICKER}")
    db.rollback()
    db.query(XeroPendingConnection).filter_by(org_id=org_id).delete()
    db.commit()


def test_moving_is_reviewed_and_the_date_can_be_changed(move, sales_page, db, monkeypatch):
    page = sales_page
    page.goto(move.back)
    expect(page.get_by_role("heading", name="Move to another Xero organisation?")).to_be_visible()
    expect(page.locator(".xs-page")).to_contain_text("1 sale and 1 customer from First Books stay in Biz-E")
    start = page.get_by_label("Count sales from Second Books dated from")
    expect(start).to_have_value((sales_today() - timedelta(days=9)).isoformat())

    # Backing out leaves First Books connected.
    page.get_by_role("link", name="Cancel").click()
    expect(page.locator("[data-integration='xero']")).to_contain_text("First Books")

    page.goto(move.back)
    page.get_by_role("button", name="Move to this organisation").click()
    page.wait_for_url("**/crm/customers?xero_connected=1")
    move.second.install(monkeypatch)
    sync(db, move.org_id)

    page.goto(f"{SITE}/crm")
    outstanding = page.locator(".sales-kpi", has_text="Outstanding").locator(".crm-kpi-value")
    notice = page.locator(".so-held")
    expect(outstanding).to_have_text("$46.00")
    expect(notice).to_contain_text("1 sale ($34.50) from Second Books is dated before")

    notice.get_by_role("link", name="Change the date").click()
    page.get_by_role("button", name="Change", exact=True).click()
    sheet = page.get_by_role("dialog", name="Count sales from which date?")
    sheet.locator("input[type=date]").fill((sales_today() - timedelta(days=30)).isoformat())
    sheet.get_by_role("button", name="Save").click()
    expect(sheet).to_be_hidden()
    expect(page.get_by_role("status").filter(has_text="Sales now count from")).to_be_visible()
    page.goto(f"{SITE}/crm")
    expect(outstanding).to_have_text("$80.50")
    expect(notice).to_have_count(0)
