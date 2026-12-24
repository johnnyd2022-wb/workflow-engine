"""The Customs entry names credited sales nobody has answered about, and says so again where it is recorded as
lodged (CRM-MATCH-CREDITED-SALE)."""

from datetime import timedelta

import pytest
from playwright.sync_api import expect

from app.core.db.models.organisation import Organisation
from app.core.security.tenant_scope import unscoped
from app.features.crm.models.credited_sale_answer import CreditedSaleAnswer
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.xero_credit_note import XeroCreditNote
from app.features.crm.models.xero_credit_note_line import XeroCreditNoteLine
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from tests.e2e.test_credited_sales_ui import _sale
from tests.e2e.test_crm_contact_sync_ui import client, sales_page  # noqa: F401
from tests.e2e.test_excise_per_cca_page import (  # noqa: F401
    BASE,
    GIN,
    _last_month,
    _member,
    db,
    org,
    two_ccas,
    user,
)
from tests.product_outputs import output_for
from tests.uuid_text import visible_uuids

pytestmark = pytest.mark.e2e
SIZES = pytest.mark.parametrize("size", [(390, 844), (1280, 800), (1440, 900)], ids=["phone", "laptop", "desktop"])


@pytest.fixture
def credited(two_ccas, db, org):  # noqa: F811
    """Three sales last month, credited before they took stock: one nobody has answered about, one of which 18 went
    out with no batch matched, and one of a product excise doesn't know."""
    with unscoped():
        mapping = ProductMapping(
            org_id=org.id,
            biz_e_product_name=GIN,
            biz_e_source_output_id=output_for(db, org.id, GIN),
            xero_description_pattern="House gin",
            match_type="exact",
        )
        db.add(mapping)
        db.flush()
        _sale(db, org.id, mapping, "INV-FULL", 12, 12, _last_month() + timedelta(days=6))
        part = _sale(db, org.id, mapping, "INV-PART", 24, 6, _last_month() + timedelta(days=9))
        db.add(
            CreditedSaleAnswer(
                org_id=org.id,
                xero_invoice_id=part.xero_invoice_id,
                xero_line_key="l1",
                units_sold=24,
                units_credited=6,
                units_not_sent=6,
            )
        )
        tonic = ProductMapping(
            org_id=org.id,
            biz_e_product_name="Tonic",
            biz_e_source_output_id=output_for(db, org.id, "Tonic"),
            xero_description_pattern="House tonic",
            match_type="exact",
        )
        db.add(tonic)
        db.flush()
        _sale(db, org.id, tonic, "INV-TONIC", 8, 8, _last_month() + timedelta(days=12), "House tonic")
        db.commit()
    yield
    db.rollback()
    with unscoped():
        for model in (CreditedSaleAnswer, XeroCreditNoteLine, XeroCreditNote, XeroInvoiceLineItem, ProductMapping):
            db.query(model).filter(model.org_id == org.id).delete(synchronize_session=False)
        db.commit()


@SIZES
def test_the_entry_warns_and_can_still_be_lodged(sales_page, credited, db, org, size):  # noqa: F811
    db.query(Organisation).filter_by(id=org.id).update({"multiple_sites_enabled": False})
    db.commit()
    page, errors = sales_page, []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_viewport_size({"width": size[0], "height": size[1]})
    page.goto(f"{BASE}/compliant/nz-alcohol/customs?period={_last_month().isoformat()}")
    note, by_button = page.locator("[data-excise-credited]"), page.locator("[data-excise-credited-lodge]")
    expect(note).to_contain_text("3 credited sales aren’t in these totals")
    full, part, tonic = (note.locator("li").nth(i) for i in range(3))
    expect(full).to_contain_text("INV-FULL")
    expect(full).to_contain_text("Nobody has said whether the goods went out.")
    expect(part).to_contain_text(f"{GIN} · 24 sold, 6 credited. 18 went out, but no batch is matched.")
    expect(tonic).to_contain_text("Not set up as an excise product, so no duty is shown as owed.")
    expect(note.get_by_role("link")).to_have_attribute("href", "/crm/matching")
    expect(note).not_to_contain_text("licence")
    expect(by_button).to_contain_text("2 credited sales aren’t in this entry: nobody has said")
    expect(by_button).to_contain_text("1 credited sale went out with no batch matched, so it isn’t in this entry.")
    expect(by_button.get_by_role("link")).to_have_attribute("href", "/crm/matching")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert visible_uuids(note.inner_text()) == []

    page.get_by_role("button", name="Record as lodged").click()
    expect(page.locator("[data-excise-draft]")).to_contain_text("Recorded as lodged")
    expect(note).to_contain_text("your next entry lists it as late")
    expect(by_button).to_have_count(0)
    assert errors == []


def test_each_licences_entry_shows_it_and_says_why(sales_page, credited):  # noqa: F811
    page = sales_page
    page.set_viewport_size({"width": 1280, "height": 800})
    page.goto(f"{BASE}/compliant/nz-alcohol/customs?period={_last_month().isoformat()}")
    for number in ("CCA-1", "CCA-2"):
        page.locator(".excise-cca", has_text=number).click()
        expect(page.locator(".excise-cca[aria-pressed='true']")).to_contain_text(number)
        expect(page.locator("[data-excise-credited]")).to_contain_text("Each licence’s entry shows this until then")
