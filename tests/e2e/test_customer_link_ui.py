"""Linking a biz-e customer to its Xero contact in the browser (SALES-NX-IDENTITY). Xero is scripted."""

from __future__ import annotations

import pytest
from playwright.sync_api import expect

from app.features.crm.models.xero_contact import XeroContact
from tests.e2e import test_crm_contact_sync_ui as contact_ui
from tests.sales_xero_helpers import ScriptedXero, remote_contact, sync

pytestmark = pytest.mark.e2e

db = contact_ui.db
org = contact_ui.org
user = contact_ui.user
client = contact_ui.client
sales_page = contact_ui.sales_page


@pytest.fixture
def corner_store(db, org, monkeypatch):
    fake = ScriptedXero().install(monkeypatch)
    fake.contacts.append(remote_contact("Corner Store Ltd", email_address="hello@corner.example"))
    customer = XeroContact(org_id=org.id, source="bize", name="Corner Store", email_address="hello@corner.example")
    db.add(customer)
    db.commit()
    fake.connect(db, org.id)
    sync(db, org.id)
    fake.customer_id = customer.id
    return fake


def _names(db, org):
    db.expire_all()
    return sorted(c.name for c in db.query(XeroContact).filter(XeroContact.org_id == org.id))


def test_link_from_the_customer_page_then_undo(corner_store, sales_page, db, org):
    page = sales_page
    page.goto(f"https://crm.test/crm/customers/{corner_store.customer_id}")
    page.get_by_role("button", name="Check the match").click()
    sheet = page.get_by_role("dialog", name="Find Corner Store in Xero")
    expect(sheet.get_by_text("Same email")).to_be_visible()
    expect(sheet.get_by_role("radio", name="Corner Store Ltd")).to_be_checked()
    sheet.get_by_role("button", name="Link", exact=True).click()
    expect(page.get_by_role("heading", name="Corner Store Ltd", level=1)).to_be_visible()
    assert _names(db, org) == ["Corner Store Ltd"]

    page.get_by_role("button", name="Undo the link").click()
    page.get_by_role("dialog").get_by_role("button", name="Undo the link").click()
    expect(page.get_by_role("heading", name="Corner Store", exact=True, level=1)).to_be_visible()
    assert _names(db, org) == ["Corner Store", "Corner Store Ltd"]


def test_creating_a_likely_duplicate_asks_first(corner_store, sales_page, db, org):
    page = sales_page
    page.goto(f"https://crm.test/crm/customers/{corner_store.customer_id}")
    page.get_by_role("button", name="Check the match").click()
    sheet = page.get_by_role("dialog")
    sheet.get_by_label("Search Xero contacts").fill("nobody")
    expect(sheet.get_by_text("No Xero contact matches that search.")).to_be_visible()
    expect(sheet.get_by_role("button", name="Link", exact=True)).to_be_disabled()
    sheet.get_by_role("button", name="Create in Xero").click()
    expect(sheet.get_by_role("alert")).to_contain_text("already has a contact that may be this customer")
    assert corner_store.create_contact_calls == []
    sheet.get_by_role("button", name="Create a new contact").click()
    expect(sheet).to_have_count(0)
    assert len(corner_store.create_contact_calls) == 1
