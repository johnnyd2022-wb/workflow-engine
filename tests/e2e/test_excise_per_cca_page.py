"""The Customs excise page with several sites (GL-P07 A5): a tab per CCA licence, each with its
own entry, lodged on its own.

Requests are routed into the Flask test client (see test_crm_contact_sync_ui).
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from playwright.sync_api import expect

from app.core.db.models.site import Site
from app.core.db.models.stock_location import StockLocation
from app.core.db.models.user import UserRole
from app.core.security.tenant_scope import unscoped
from tests.dag_traversal_helpers import clear_org_synthetic_data
from tests.e2e.test_crm_contact_sync_ui import client, sales_page  # noqa: F401 -- fixture re-export
from tests.factories import grant_multi_site
from tests.product_outputs import output_for
from tests.test_crm import db, org  # noqa: F401 -- fixture re-export
from tests.test_crm import user as _member  # noqa: F401 -- fixture re-export
from tests.test_customs_premises import coverage_data, licence_data

pytestmark = pytest.mark.e2e

BASE = "https://crm.test"
GIN = "CCA tab gin"


def _last_month() -> date:
    first = date.today().replace(day=1)
    return (first - timedelta(days=1)).replace(day=1)


@pytest.fixture()
def user(_member, db):  # noqa: F811
    _member.role = UserRole.ADMIN
    db.commit()
    grant_multi_site(db, _member.org_id)
    return _member


@pytest.fixture()
def two_ccas(org, db, client):  # noqa: F811
    from app.core.db.repositories.feature_subscription_repo import FeatureSubscriptionRepository
    from app.core.db.repositories.inventory_repo import InventoryRepository
    from app.features.compliant.models import ComplianceProfile
    from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile
    from app.features.compliant.models.customs_premises import CustomsCoverage, CustomsLicence
    from app.features.compliant.models.excise import ExciseLodgement
    from app.features.compliant.modules.nz_alcohol import premises
    from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
    from app.features.crm.models.xero_invoice import XeroInvoice

    with unscoped():
        FeatureSubscriptionRepository(db).grant(org.id, "compliant")
        db.add(
            ComplianceProfile(
                org_id=org.id,
                enabled=True,
                settings={"alcohol_product_types": ["spirits"], "excise_frequency": "monthly"},
            )
        )
        gin = output_for(db, org.id, GIN)  # the product, by identity (NAMEID-EXCISE)
        db.add(
            AlcoholProductProfile(
                org_id=org.id,
                inventory_name=GIN,
                output_id=gin,
                product_type="spirits",
                pack_volume_ml=Decimal("700"),
                excise_category="gin",
            )
        )
        db.commit()
    assert client.put("/api/core/sites/settings", json={"enabled": True}).status_code == 200
    with unscoped():
        main = db.query(Site).filter(Site.org_id == org.id, Site.is_default.is_(True)).one()
        bond = Site(id=uuid.uuid4(), org_id=org.id, name="Bond store", kind="storage", is_active=True)
        db.add(bond)
        db.flush()
        one = premises.add_licence(db, org.id, licence_data(number="CCA-1", name="Distillery"))
        two = premises.add_licence(db, org.id, licence_data(number="CCA-2", name="Bond", kind="oss"))
        premises.add_coverage(db, org.id, coverage_data(one, main))
        premises.add_coverage(db, org.id, coverage_data(two, bond))
        lot = InventoryRepository(db).create_inventory_item(
            org_id=org.id,
            name=GIN,
            quantity="100",
            unit="bottles",
            inventory_type="final_product",
            supplier_batch_number="VAT1",
            extra_data={"abv_percent": "44"},
            site_id=main.id,
            source_output_id=gin,
        )
        invoice = XeroInvoice(
            org_id=org.id,
            xero_invoice_id=f"inv-{uuid.uuid4()}",
            xero_tenant_id="e2e",
            invoice_type="ACCREC",
            status="AUTHORISED",
            invoice_number="INV-CCA-1",
            date=_last_month() + timedelta(days=4),
        )
        db.add(invoice)
        db.flush()
        db.add(
            SalesFifoAllocation(
                org_id=org.id,
                xero_invoice_id=invoice.xero_invoice_id,
                xero_line_key="l1",
                inventory_item_id=lot.id,
                product_name=GIN,
                quantity=Decimal("10"),
                unit="bottles",
            )
        )
        db.commit()
    yield one, two
    db.rollback()
    with unscoped():
        for model in (ExciseLodgement, SalesFifoAllocation, XeroInvoice, CustomsCoverage, CustomsLicence):
            db.query(model).filter(model.org_id == org.id).delete(synchronize_session=False)
        db.query(AlcoholProductProfile).filter(AlcoholProductProfile.org_id == org.id).delete(synchronize_session=False)
        db.query(ComplianceProfile).filter(ComplianceProfile.org_id == org.id).delete(synchronize_session=False)
        clear_org_synthetic_data(db, org.id)
        db.query(StockLocation).filter(StockLocation.org_id == org.id).delete(synchronize_session=False)
        db.commit()


def test_each_cca_has_its_own_entry_lodged_on_its_own(sales_page, two_ccas):  # noqa: F811
    period = _last_month().isoformat()
    sales_page.set_viewport_size({"width": 1440, "height": 900})
    sales_page.goto(f"{BASE}/compliant/nz-alcohol/customs?period={period}")
    tabs = sales_page.locator(".excise-cca")
    expect(tabs).to_have_count(2)
    expect(tabs.nth(0)).to_contain_text("CCA-1")
    expect(tabs.nth(0)).to_have_attribute("aria-pressed", "true")
    draft = sales_page.locator("[data-excise-draft]")
    expect(draft).to_contain_text("10 bottles")  # the distillery's sale
    lodge = sales_page.get_by_role("button", name="Record as lodged for CCA-1")
    lodge.click()
    expect(draft).to_contain_text("Recorded as lodged")
    expect(tabs.nth(0)).to_contain_text("Lodged")
    # The bond store's licence sold nothing: a nil return of its own, still to lodge.
    tabs.nth(1).click()
    expect(tabs.nth(1)).to_have_attribute("aria-pressed", "true")
    expect(tabs.nth(1)).to_contain_text("To lodge")
    expect(sales_page.get_by_role("button", name="Record nil return as lodged for CCA-2")).to_be_visible()


def test_a_reminder_link_opens_that_cca(sales_page, two_ccas):  # noqa: F811
    _, two = two_ccas
    sales_page.set_viewport_size({"width": 390, "height": 900})
    sales_page.goto(f"{BASE}/compliant/nz-alcohol/customs?period={_last_month().isoformat()}&cca={two.id}")
    expect(sales_page.locator(".excise-cca[aria-pressed='true']")).to_contain_text("CCA-2")
    assert sales_page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_customs_rate_enforces_decimal_storage_limit(sales_page, two_ccas):  # noqa: F811
    sales_page.goto(f"{BASE}/compliant/nz-alcohol/customs/settings")
    rate = sales_page.locator("#excise-rate-value")
    rate.evaluate("(field) => field.closest('details').open = true")
    rate.fill("100000000")
    assert rate.evaluate("(field) => field.validity.rangeOverflow")
    rate.fill("99999999.9999")
    assert rate.evaluate("(field) => field.checkValidity()")


def test_an_entry_lodged_as_one_site_says_so_under_every_licence(sales_page, two_ccas, org, db):  # noqa: F811
    """EXCISE-SITE-SWITCH-LODGED-AGAIN: turning several sites on doesn't ask for a lodged month again."""
    from app.core.db.models.organisation import Organisation
    from app.features.compliant.modules.nz_alcohol import excise

    period = _last_month()

    def several(on):
        db.query(Organisation).filter_by(id=org.id).update({"multiple_sites_enabled": on})
        db.commit()

    with unscoped():
        several(False)
        excise.lodge(db, org.id, period, "monthly", date.today(), None, None)
        db.commit()
        several(True)
    sales_page.set_viewport_size({"width": 1440, "height": 900})
    sales_page.goto(f"{BASE}/compliant/nz-alcohol/customs?period={period.isoformat()}")
    tabs, draft = sales_page.locator(".excise-cca"), sales_page.locator("[data-excise-draft]")
    expect(tabs).to_have_count(2)
    for tab in (0, 1):
        expect(tabs.nth(tab)).to_contain_text("Lodged")
        tabs.nth(tab).click()
        expect(draft).to_contain_text("It covers the whole business, because you lodged it as one site.")
    expect(sales_page.get_by_role("button", name="Record as lodged")).to_have_count(0)


def test_a_sale_no_licence_covered_is_hard_to_miss(sales_page, two_ccas, org, db):  # noqa: F811
    """EXCISE-SALE-BEFORE-LICENCE: the sale was on the 5th and the licence began on the 15th. The entry names it with its
    duty, first and again beside the button, changes no figure, and can still be lodged."""
    from app.features.compliant.models.customs_premises import CustomsCoverage, CustomsLicence

    began = _last_month().replace(day=15)
    with unscoped():
        for model in (CustomsCoverage, CustomsLicence):
            db.query(model).filter(model.org_id == org.id).update({"valid_from": began})
        db.commit()
    for size in ({"width": 1440, "height": 900}, {"width": 390, "height": 844}):
        sales_page.set_viewport_size(size)
        sales_page.goto(f"{BASE}/compliant/nz-alcohol/customs?period={_last_month().isoformat()}")
        warning = sales_page.locator("[data-excise-no-entry]")
        expect(warning).to_contain_text("1 sale is on no excise entry")
        expect(warning.locator("li")).to_contain_text(f"{GIN} · 10 bottles")
        expect(warning.locator("li")).to_contain_text("INV-CCA-1")
        expect(warning.locator("li")).to_contain_text("duty")
        expect(warning.get_by_role("link", name="Open licences and areas")).to_have_attribute(
            "href", "/compliant/nz-alcohol/premises"
        )
        expect(sales_page.locator("[data-excise-no-entry-lodge]")).to_contain_text(
            "1 sale isn’t on this entry or any other."
        )
        expect(sales_page.locator("[data-excise-draft]")).to_contain_text("Stock did leave this period")
        assert sales_page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    sales_page.get_by_role("button", name="Record nil return as lodged for CCA-1").click()
    expect(sales_page.locator("[data-excise-draft]")).to_contain_text("Recorded as lodged")
    expect(warning).to_be_visible()


def test_each_licence_left_to_lodge_opens_from_the_whole_business_entry(sales_page, two_ccas, org, db):  # noqa: F811
    """Codex on !1058: back at one site, CCA-2 and CCA-3 still had last month to lodge. Only one had a button, and it did
    nothing once this month's entry, for the whole business, had been opened."""
    from app.core.db.models.organisation import Organisation
    from app.features.compliant.models import ComplianceProfile
    from app.features.compliant.modules.nz_alcohol import excise, premises

    last, this = _last_month(), date.today().replace(day=1)
    with unscoped():
        far = Site(id=uuid.uuid4(), org_id=org.id, name="Far store", kind="storage", is_active=True)
        db.add(far)
        db.flush()
        three = premises.add_licence(db, org.id, licence_data(number="CCA-3", name="Far store", kind="oss"))
        premises.add_coverage(db, org.id, coverage_data(three, far))
        excise.lodge(db, org.id, last, "monthly", date.today(), None, None, licence_id=two_ccas[0].id)
        settings = {"excise_frequency": "monthly", "excise_tracking_from": last.isoformat()}
        db.query(ComplianceProfile).filter_by(org_id=org.id).update({"settings": settings})
        db.query(Organisation).filter_by(id=org.id).update({"multiple_sites_enabled": False})
        db.commit()
    for width, height in ((1440, 900), (390, 844)):
        sales_page.set_viewport_size({"width": width, "height": height})
        sales_page.goto(f"{BASE}/compliant/nz-alcohol/customs?period={this.isoformat()}")
        pressed = sales_page.locator(".excise-cca[aria-pressed='true']")
        for number in ("CCA-2", "CCA-2", "CCA-3", "CCA-2"):  # the same one twice, then another
            button = sales_page.locator(".excise-cca", has_text=number)
            expect(button).to_be_visible()
            expect(pressed).to_have_count(0)
            button.click()
            expect(pressed).to_contain_text(number)
            expect(sales_page.get_by_role("button", name=f"Record nil return as lodged for {number}")).to_be_visible()
            # Back to this month: one entry, for the whole business.
            sales_page.locator(f".excise-period[data-period='{this.isoformat()}']").click()
