"""BILLING-INVOICES: an administrator reads their plan, downloads an invoice and changes the billing contact."""

import re
from datetime import timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e


@pytest.fixture
def biller(app_url, monkeypatch):
    """Biz-E's own organisation, and a way to give a customer invoices from it."""
    from app.core.db import db_session
    from app.features.billing import issue, service
    from app.features.crm.models.sales_invoice import SalesInvoiceSettings
    from tests.factories import OrganisationFactory

    session = db_session()
    issuer = OrganisationFactory()
    session.commit()
    issuer_id = issuer.id
    session.add(
        SalesInvoiceSettings(
            org_id=issuer_id,
            legal_name="Biz-E Limited",
            gst_registered=True,
            gst_number="123-456-789",
            payment_instructions="Bank account 12-3456-7890123-00\nBiz-E Limited",
            number_prefix="BZE-",
        )
    )
    session.commit()
    monkeypatch.setattr(service, "issuer_org_id", lambda: issuer_id)
    monkeypatch.setattr(issue, "issuer_org_id", lambda: issuer_id)

    billed = []

    def bill(org_id, *, months=1, name="Compliance (NZ Alcohol)"):
        org_id, today = UUID(org_id), service.nz_today()
        billed.append(org_id)
        start = (today - timedelta(days=31 * (months - 1))).replace(day=1)
        service.set_plan(
            session,
            org_id,
            plan_name=name,
            price=Decimal("250.00"),
            period="month",
            next_invoice_on=start,
            today=start,
        )
        for _ in range(months):
            issue._issue_one(session, issuer_id, org_id, service.get_billing(session, org_id).next_invoice_on)
        session.commit()

    yield bill
    from app.core.security.tenant_scope import unscoped
    from app.features.billing.models import OrgBilling, OrgBillingInvoice
    from tests.org_purge import purge_orgs

    session.rollback()
    with unscoped():  # the customers' rows point at the issuer's, and are purged after it
        for model in (OrgBillingInvoice, OrgBilling):
            session.query(model).filter(model.org_id.in_(billed)).delete(synchronize_session=False)
    session.commit()
    purge_orgs(session, [issuer_id])


def open_billing(page: Page, user):
    page.goto("/")
    page.get_by_role("button", name="Sign In").first.click()
    page.locator("#login-email").fill(user["email"])
    page.locator("#login-password").fill(user["password"])
    page.locator("#login-submit-btn").click()
    page.wait_for_url(re.compile(r"/(core/)?dashboard"), timeout=15_000)
    page.goto("/core/settings")
    page.get_by_role("link", name="Billing", exact=True).click()


@pytest.mark.parametrize("width,height", [(390, 844), (1440, 900)], ids=["phone", "desktop"])
def test_an_admin_reads_and_downloads_invoices_and_sets_the_contact(page: Page, fresh_user, biller, width, height):
    from app.core.db.models.user import UserRole

    page.set_viewport_size({"width": width, "height": height})
    user = fresh_user(UserRole.ADMIN)
    biller(user["org_id"], months=2)
    open_billing(page, user)

    billing = page.locator("[data-billing]")
    expect(billing.get_by_text("$250.00 + GST a month")).to_be_visible()
    rows = billing.get_by_role("listitem")
    expect(rows).to_have_count(2)
    expect(billing.get_by_text("Bank account 12-3456-7890123-00")).to_be_visible()
    with page.expect_download() as download:
        billing.get_by_role("link", name="Download invoice BZE-0001").click()
    assert download.value.suggested_filename == "BZE-0001.pdf"

    billing.get_by_label("Contact email").fill("not an email")
    billing.get_by_role("button", name="Save contact").click()
    expect(billing.get_by_text("Enter a valid email address")).to_be_visible()
    billing.get_by_label("Contact email").fill("accounts@example.test")
    billing.get_by_role("button", name="Save contact").click()
    expect(billing.get_by_text("Saved.")).to_be_visible()
    page.reload()
    expect(billing.get_by_label("Contact email")).to_have_value("accounts@example.test")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_a_failed_load_offers_another_try(page: Page, fresh_user, biller):
    from app.core.db.models.user import UserRole

    user = fresh_user(UserRole.ADMIN)
    page.route("**/api/core/billing", lambda route: route.fulfill(status=503, body="{}"))
    open_billing(page, user)
    billing = page.locator("[data-billing]")
    expect(billing.get_by_text("Billing couldn't be loaded.")).to_be_visible()
    page.unroute("**/api/core/billing")
    billing.get_by_role("button", name="Try again").click()
    expect(billing.get_by_text("not on a paid plan yet")).to_be_visible()


def test_a_member_has_no_billing(page: Page, fresh_user, app_url):
    user = fresh_user()
    page.goto("/")
    page.get_by_role("button", name="Sign In").first.click()
    page.locator("#login-email").fill(user["email"])
    page.locator("#login-password").fill(user["password"])
    page.locator("#login-submit-btn").click()
    page.wait_for_url(re.compile(r"/(core/)?dashboard"), timeout=15_000)
    page.goto("/core/settings")
    expect(page.get_by_role("link", name="Security and sign-in")).to_be_visible()
    expect(page.get_by_role("link", name="Billing", exact=True)).to_have_count(0)
