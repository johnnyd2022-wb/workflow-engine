"""A sale in both Xero and Biz-E, in the browser (SALES-NX-OVERLAP). Xero is scripted."""

from __future__ import annotations

import uuid

import pytest
from playwright.sync_api import expect

from app.core.db.models.user import UserRole
from app.features.crm.models.xero_contact import XeroContact
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.sales_calendar import sales_today
from tests.e2e import test_crm_contact_sync_ui as contact_ui
from tests.sales_xero_helpers import ScriptedXero, remote_contact, remote_invoice, remote_line, sync

pytestmark = pytest.mark.e2e

db = contact_ui.db
org = contact_ui.org
staff = contact_ui.user
client = contact_ui.client
sales_page = contact_ui.sales_page


@pytest.fixture
def user(db, staff):
    staff.role = UserRole.SALES  # may approve invoices, so may decide
    db.commit()
    return staff


NOTICE = "1 Xero sale ($34.50) may already be in Biz-E, so it isn’t counted yet."


@pytest.fixture
def both(db, org, monkeypatch):
    """Corner Store's $34.50 sale, issued in Biz-E and then synced from Xero under another number."""
    fake = ScriptedXero().install(monkeypatch)
    remote = remote_contact("Corner Store", email_address="hello@corner.example")
    fake.contacts.append(remote)
    fake.invoices.append(remote_invoice(remote, [remote_line("WG700", 3)], invoice_number="INV-7"))
    customer = XeroContact(org_id=org.id, source="bize", name="Corner Store", email_address="hello@corner.example")
    db.add(customer)
    db.flush()
    sale = {"sub_total": 30, "total_tax": 4.5, "total": 34.5, "amount_due": 34.5, "amount_paid": 0}
    db.add(
        XeroInvoice(
            org_id=org.id,
            contact_id=customer.id,
            xero_invoice_id=str(uuid.uuid4()),
            source="bize",
            invoice_type="ACCREC",
            invoice_number="BZ-0001",
            status="AUTHORISED",
            date=sales_today(),
            currency_code="NZD",
            **sale,
        )
    )
    db.commit()
    fake.connect(db, org.id)
    sync(db, org.id)
    return fake


def test_the_total_says_what_it_leaves_out_and_a_decision_can_be_undone(both, sales_page):
    page = sales_page
    page.goto("https://crm.test/crm")
    outstanding = page.locator(".sales-kpi", has_text="Outstanding").locator(".crm-kpi-value")
    expect(page.locator(".so-held")).to_contain_text(NOTICE)
    expect(outstanding).to_have_text("$34.50")

    page.locator(".so-held").get_by_role("link", name="Review").click()
    pair = page.locator("[data-pair]")
    expect(pair).to_contain_text("BZ-0001")
    expect(pair).to_contain_text("INV-7")
    pair.get_by_role("button", name="Two sales").click()
    expect(page.locator("[data-status]")).to_contain_text("Counted as two sales.")
    expect(page.get_by_role("heading", name="Nothing to decide")).to_be_visible()
    page.goto("https://crm.test/crm")
    expect(outstanding).to_have_text("$69.00")
    expect(page.locator(".so-held")).to_have_count(0)

    page.goto("https://crm.test/crm/same-sales")
    page.get_by_role("button", name="Decided").click()
    page.locator("[data-pair]").get_by_role("button", name="Undo").click()
    expect(page.locator("[data-status]")).to_contain_text("Decision undone.")
    page.get_by_role("button", name="To decide").click()
    page.locator("[data-pair]").get_by_role("button", name="Same sale").click()
    expect(page.locator("[data-status]")).to_contain_text("Kept as one sale.")
    page.goto("https://crm.test/crm")
    expect(outstanding).to_have_text("$34.50")


def test_two_invoices_nothing_suspected_are_linked_by_hand(both, sales_page, db, org):
    remote = both.contacts[0]
    both.invoices[:] = [remote_invoice(remote, [remote_line("WG700", 2)], invoice_number="INV-8")]
    sync(db, org.id)
    page = sales_page
    page.goto("https://crm.test/crm/same-sales")
    expect(page.get_by_role("heading", name="Nothing to decide")).to_be_visible()
    page.get_by_role("button", name="Link two invoices").click()
    sheet = page.get_by_role("dialog", name="Link two invoices")
    confirm = sheet.get_by_role("button", name="Link as one sale")
    sheet.get_by_role("radio", name="BZ-0001").check()
    expect(confirm).to_be_disabled()
    sheet.get_by_role("radio", name="INV-8").check()
    confirm.click()
    expect(sheet).to_have_count(0)
    expect(page.locator("[data-status]")).to_contain_text("Kept as one sale.")


def test_a_matched_sale_that_changes_says_what_changed(both, sales_page, db, org):
    page = sales_page
    page.goto("https://crm.test/crm/same-sales")
    page.locator("[data-pair]").get_by_role("button", name="Same sale").click()
    expect(page.locator("[data-status]")).to_contain_text("Kept as one sale.")

    bigger = remote_invoice(both.contacts[0], [remote_line("WG700", 13)], invoice_number="INV-7")
    bigger.invoice_id = both.invoices[0].invoice_id
    both.invoices[:] = [bigger]
    sync(db, org.id)
    page.goto("https://crm.test/crm")
    expect(page.locator(".so-held")).to_contain_text("INV-7 in Xero went from $34.50 to $149.50 after it was matched.")
    expect(page.locator(".sales-kpi", has_text="Outstanding").locator(".crm-kpi-value")).to_have_text("$34.50")
    page.locator(".so-held").get_by_role("link", name="Review").click()
    pair = page.locator("[data-pair]")
    expect(pair).to_contain_text("You said this was one sale. Since then the Xero total went from $34.50 to $149.50.")
    pair.get_by_role("button", name="Same sale").click()
    expect(page.get_by_role("heading", name="Nothing to decide")).to_be_visible()
