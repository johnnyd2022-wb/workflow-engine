"""Sales settings, "Where sales ship from": link a Xero tracking option to a site (S2S-SITES-PER-SITE)."""

from __future__ import annotations

import os
from uuid import uuid4

import pytest
from playwright.sync_api import expect

from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.organisation import Organisation
from app.core.db.models.site import Site
from app.core.security.tenant_scope import unscoped
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.sales_channel_site import SalesChannelSite
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from tests.e2e.test_crm_contact_sync_ui import client, sales_page, xero  # noqa: F401 -- fixture re-export
from tests.factories import InventoryItemFactory, grant_multi_site
from tests.product_outputs import link_product
from tests.test_crm import db, org, user  # noqa: F401 -- fixture re-export

# ruff: noqa: F811

pytestmark = pytest.mark.e2e
SHOTS = os.environ.get("SHIP_SHOTS_DIR")
LONG = "Cellar door, tasting room and the summer pop-up at the Wairarapa farmers' market"


@pytest.fixture()
def sites(db, org):
    grant_multi_site(db, org.id)
    with unscoped():
        db.get(Organisation, org.id).multiple_sites_enabled = True
        main = db.query(Site).filter_by(org_id=org.id, is_default=True).one()
        main.name = "Distillery"
        rows = {
            name: Site(org_id=org.id, name=name, kind=kind)
            for name, kind in (("Cellar door", "retail"), ("Bond store", "storage"))
        }
        db.add_all(rows.values())
        db.commit()
    yield rows
    db.rollback()
    with unscoped():
        for model in (SalesChannelSite, XeroInvoiceLineItem, XeroInvoice, ProductMapping, InventoryItem, Site):
            db.query(model).filter(model.org_id == org.id).delete(synchronize_session=False)
        db.commit()


def _sell(db, org, *options):
    ref = f"ship-{uuid4().hex[:8]}"
    invoice = XeroInvoice(org_id=org.id, xero_invoice_id=ref, xero_tenant_id="t", invoice_type="ACCREC", status="PAID")
    db.add(invoice)
    db.flush()
    used = [{"name": "Channel", "option": name, "category_id": "c", "option_id": key} for key, name in options]
    for index, entry in enumerate(used):
        db.add(
            XeroInvoiceLineItem(
                org_id=org.id, invoice_id=invoice.id, xero_line_item_id=f"{ref}-{index}", quantity=1, tracking=[entry]
            )
        )
    db.commit()


def _open(page, width=1440, height=900, dark=False):
    page.set_viewport_size({"width": width, "height": height})
    page.goto("https://crm.test/crm/configuration")
    if dark:
        page.evaluate("localStorage.setItem('spa-theme', 'dark')")
        page.reload()
    section = page.locator("#ship-from")
    expect(section).to_have_attribute("aria-busy", "false")
    page.locator(".sales-settings[aria-busy='false']").wait_for()
    return section


def _shot(page, name):
    if SHOTS:
        page.locator("#ship-from").scroll_into_view_if_needed()
        page.evaluate("document.querySelector('#ship-from').scrollIntoView({block: 'center'})")
        page.screenshot(path=f"{SHOTS}/{name}.png")


def test_link_an_option_to_a_site_and_back(xero, sales_page, client, db, org, sites):
    _sell(db, org, ("o-door", "Cellar door"), ("o-trade", "Trade"))
    section = _open(sales_page)
    choice = section.get_by_label("Channel: Cellar door")
    expect(choice.locator("option:checked")).to_have_text("Ask when several sites have stock")
    expect(section.get_by_role("button", name="Save")).to_be_disabled()

    choice.select_option(label="Cellar door")
    section.get_by_role("button", name="Save").click()
    expect(section.get_by_role("status")).to_have_text("Saved.")
    saved = {c["option_id"]: c["site_id"] for c in client.get("/api/crm/channel-sites").get_json()["channels"]}
    assert saved == {"o-door": str(sites["Cellar door"].id), "o-trade": None}

    section = _open(sales_page)  # a fresh load shows the saved choice, not the first in the list
    choice = section.get_by_label("Channel: Cellar door")
    expect(choice.locator("option:checked")).to_have_text("Cellar door")
    choice.select_option(label="Distillery (main site)")
    section.get_by_role("button", name="Save").click()
    expect(section.get_by_role("status")).to_have_text("Saved.")
    main = next(s["id"] for s in client.get("/api/crm/channel-sites").get_json()["sites"] if s["is_default"])
    linked = {c["option_id"]: c["site_id"] for c in client.get("/api/crm/channel-sites").get_json()["channels"]}
    assert linked == {"o-door": main, "o-trade": None}, "always the main site is not the same as asking"

    choice = _open(sales_page).get_by_label("Channel: Cellar door")
    expect(choice.locator("option:checked")).to_have_text("Distillery (main site)")
    choice.select_option(label="Ask when several sites have stock")
    section.get_by_role("button", name="Save").click()
    expect(section.get_by_role("status")).to_have_text("Saved.")
    assert all(c["site_id"] is None for c in client.get("/api/crm/channel-sites").get_json()["channels"])


def test_no_options_and_a_failed_load_each_say_so(xero, sales_page, sites):
    section = _open(sales_page)
    expect(section).to_contain_text("No tracking options yet")
    expect(section.get_by_role("button", name="Save")).to_be_hidden()
    _shot(sales_page, "empty-1440")
    sales_page.route("**/api/crm/channel-sites", lambda r: r.fulfill(status=503, json={"error": "Could not load."}))
    section = _open(sales_page)
    expect(section.get_by_role("alert")).to_have_text("Could not load.")
    expect(section).not_to_contain_text("No tracking options yet", use_inner_text=True)
    _shot(sales_page, "error-1440")
    sales_page.unroute("**/api/crm/channel-sites")
    section.get_by_role("button", name="Try again").click()
    expect(section).to_contain_text("No tracking options yet")


@pytest.mark.parametrize(("width", "height"), [(390, 844), (1280, 800), (1440, 900)])
def test_it_fits_with_long_names(xero, sales_page, db, org, sites, width, height):
    _sell(db, org, ("o-door", LONG), ("o-trade", "Trade"), ("o-web", "Online"))
    for dark in (False, True):
        section = _open(sales_page, width, height, dark)
        expect(section.locator("select")).to_have_count(3)
        assert sales_page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        _shot(sales_page, f"{'dark' if dark else 'light'}-{width}")


def test_a_sync_brings_in_new_options_without_losing_a_choice(xero, sales_page, db, org, sites):
    _sell(db, org, ("o-door", "Cellar door"))
    section = _open(sales_page)
    _sell(db, org, ("o-trade", "Trade"))
    sales_page.evaluate("window.dispatchEvent(new CustomEvent('xero-synced'))")
    expect(section.locator("select")).to_have_count(2)
    section.get_by_label("Channel: Trade").select_option(label="Bond store")
    _sell(db, org, ("o-web", "Online"))
    sales_page.evaluate("window.dispatchEvent(new CustomEvent('xero-synced'))")
    sales_page.wait_for_load_state("networkidle")
    expect(section.get_by_label("Channel: Trade").locator("option:checked")).to_have_text("Bond store")


def test_with_one_site_the_section_is_not_there(xero, sales_page):
    sales_page.goto("https://crm.test/crm/configuration")
    sales_page.locator(".sales-settings[aria-busy='false']").wait_for()
    expect(sales_page.locator("#ship-from")).to_have_count(0)


@pytest.mark.parametrize(("width", "height"), [(390, 844), (1440, 900)])
def test_batch_matching_says_which_site_is_short_and_links_an_unclear_one(
    xero, sales_page, db, org, sites, width, height
):
    with unscoped():
        for site, held in ((sites["Cellar door"], "1"), (sites["Bond store"], "2")):
            InventoryItemFactory(
                org_id=org.id,
                name="Gin",
                quantity=held,
                unit="bottles",
                inventory_type="final_product",
                site_id=site.id,
            )
        db.add_all(
            [
                ProductMapping(
                    org_id=org.id,
                    biz_e_product_name="Gin",
                    biz_e_source_output_id=link_product(db, org.id, "Gin"),
                    xero_description_pattern="Gin",
                    match_type="exact",
                ),
                SalesChannelSite(
                    org_id=org.id,
                    tracking_option_id="o-door",
                    category_name="Channel",
                    option_name="Cellar door",
                    site_id=sites["Cellar door"].id,
                ),
            ]
        )
        db.commit()
    _sell(db, org, ("o-door", "Cellar door"))
    _sell(db, org, (None, "Trade"))  # synced before the ids were kept
    lines = db.query(XeroInvoiceLineItem).filter_by(org_id=org.id)
    lines.update({"description": "Gin", "quantity": 4}, synchronize_session=False)
    db.commit()
    sales_page.set_viewport_size({"width": width, "height": height})
    sales_page.goto("https://crm.test/crm/matching")
    expect(sales_page.get_by_text("Only 1 available at Cellar door.")).to_be_visible()
    expect(sales_page.get_by_text("Site needed", exact=True)).to_be_visible()
    assert sales_page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    if SHOTS:
        sales_page.screenshot(path=f"{SHOTS}/matching-{width}.png", full_page=True)
    sales_page.get_by_role("link", name="Check sites").click()
    expect(sales_page.locator("#ship-from")).to_be_in_viewport()
