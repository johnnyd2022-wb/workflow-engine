"""The Customs entry names a sale that an old entry may have under another number, with its duty, and charges nothing
for it (EXCISE-REDATED-SALE-LOST) until somebody answers (EXCISE-OLD-ROW-ANSWER)."""

from datetime import date, timedelta

import pytest
from playwright.sync_api import expect

from app.core.db.models.organisation import Organisation
from app.features.compliant.models.excise_left_out import ExciseLeftOutRemoval
from app.features.compliant.modules.nz_alcohol import excise
from app.features.crm.models.xero_invoice import XeroInvoice
from tests.e2e.test_crm_contact_sync_ui import client, sales_page  # noqa: F401
from tests.e2e.test_excise_per_cca_page import (  # noqa: F401
    BASE,
    _last_month,
    _member,
    db,
    org,
    two_ccas,
    user,
)
from tests.test_excise_old_rows import BATCH, make_old

pytestmark = pytest.mark.e2e


@pytest.fixture
def renumbered(two_ccas, db, org):  # noqa: F811
    """The month before last is an old entry, and its sale has a new number and date. Gives that month."""
    db.query(Organisation).filter_by(id=org.id).update({"multiple_sites_enabled": False})
    before = (_last_month() - timedelta(days=1)).replace(day=1)
    sale = db.query(XeroInvoice).filter_by(org_id=org.id).one()
    sale.date = before + timedelta(days=4)
    db.commit()
    make_old(excise.lodge(db, org.id, before, "monthly", date.today(), None, None), BATCH)
    db.commit()
    sale.invoice_number, sale.date = "INV-1147", before + timedelta(days=6)
    db.commit()
    yield before
    db.rollback()
    db.query(ExciseLeftOutRemoval).filter_by(org_id=org.id).delete()
    db.commit()


@pytest.mark.parametrize("size", [(390, 844), (1280, 800)], ids=["phone", "laptop"])
def test_a_renumbered_and_redated_sale_is_named_to_check(sales_page, renumbered, size):  # noqa: F811
    page = sales_page
    page.set_viewport_size({"width": size[0], "height": size[1]})
    page.goto(f"{BASE}/compliant/nz-alcohol/customs?period={_last_month().isoformat()}")
    box = page.locator("[data-excise-to-check]")
    expect(box).to_contain_text("Check 1 sale: $")
    expect(box).to_contain_text("duty is not in these totals")
    expect(box.locator("li")).to_contain_text("INV-1147")
    expect(box.locator("li")).to_contain_text(f"Look for it on your {renumbered:%B %Y} entry.")
    expect(page.locator("[data-excise-late]")).to_have_count(0)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


@pytest.mark.parametrize(("size", "owed"), [((390, 844), True), ((1280, 800), False)], ids=["phone", "laptop"])
def test_answering_it_charges_for_it_or_leaves_it_out(sales_page, renumbered, size, owed):  # noqa: F811
    page = sales_page
    page.set_viewport_size({"width": size[0], "height": size[1]})
    page.goto(f"{BASE}/compliant/nz-alcohol/customs?period={_last_month().isoformat()}")
    box = page.locator("[data-excise-to-check]")
    box.get_by_role("button", name="I’ve checked INV-1147").click()
    sheet = page.get_by_role("dialog", name=f"Is INV-1147 on your {renumbered:%B %Y} entry?")
    expect(sheet).to_contain_text("nothing more is owed")
    sheet.get_by_role("button", name="No, charge for it" if owed else "Yes, it’s there").click()
    expect(sheet).to_have_count(0)
    expect(box).to_have_count(0)
    settled = page.locator("[data-excise-late]" if owed else "[data-excise-left-out]")
    expect(settled).to_contain_text("INV-1147")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
