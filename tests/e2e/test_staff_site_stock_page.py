"""The stock page for someone limited to one site, in a browser (S2S-SITES-STAFF): signing in lands there, it shows
that site's lots only, offers nothing they can't open, and asks the server for nothing they'd be refused. They add a
delivery and correct a count there; a role with no sites is told so.

The release gate is off in the code; it is switched on here. Set STAFF_SITE_SHOTS to a directory for screenshots.
"""

from __future__ import annotations

import os

import pytest
from playwright.sync_api import expect

from app.core.db.models.org_role import OrgRole
from app.core.db.models.org_role_site import OrgRoleSite
from app.core.db.models.site import Site
from app.core.db.models.user import User, UserRole
from app.core.security import staff_site_policy, staff_site_roles
from tests.e2e.test_crm_contact_sync_ui import client, sales_page  # noqa: F401 -- fixture re-export
from tests.e2e.test_inventory_site_lens import _clean_stock, _two_sites  # noqa: F401 -- fixture re-export
from tests.factories import grant_multi_site
from tests.test_crm import db, org  # noqa: F401 -- fixture re-export
from tests.test_crm import user as _member  # noqa: F401 -- fixture re-export

pytestmark = pytest.mark.e2e

BASE = "https://crm.test"
ROWS = "#inv-view-tbody tr"
SIZES = {"desktop": (1440, 900), "laptop": (1280, 800), "mobile": (390, 844)}


@pytest.fixture()
def user(_member, db):  # noqa: F811
    _member.role = UserRole.ADMIN
    db.commit()
    grant_multi_site(db, _member.org_id)
    return _member


@pytest.fixture()
def limited(client, user, org, db, monkeypatch):  # noqa: F811
    """The signed-in person, now holding a role for the bond store alone."""
    bond = _two_sites(client)
    role = OrgRole(
        org_id=org.id,
        name="Bond store staff",
        base_role="member",
        permissions=["inventory.view", "inventory.adjust", "production.view"],
        site_access_mode="selected",
    )
    db.add(role)
    db.flush()
    db.add(OrgRoleSite(org_id=org.id, role_id=role.id, site_id=bond["id"]))
    db.query(User).filter(User.id == user.id).update(
        {User.role: UserRole.MEMBER, User.custom_role_id: role.id}, synchronize_session=False
    )
    db.commit()
    role_id = role.id
    for module in (staff_site_policy, staff_site_roles):
        monkeypatch.setattr(module, "SELECTED_SITE_ROLES_ACTIVE", True)
    yield bond
    db.rollback()
    db.query(User).filter(User.id == user.id).update({User.custom_role_id: None}, synchronize_session=False)
    db.query(OrgRoleSite).filter(OrgRoleSite.role_id == role_id).delete(synchronize_session=False)
    db.query(OrgRole).filter(OrgRole.id == role_id).delete(synchronize_session=False)
    db.commit()


@pytest.mark.parametrize("size", SIZES)
def test_the_page_is_their_site_and_nothing_they_cannot_open(limited, sales_page, size):  # noqa: F811
    page, refused, errors = sales_page, [], []
    page.on("response", lambda r: refused.append((r.status, r.url)) if r.status >= 400 else None)
    page.on("pageerror", lambda e: errors.append(str(e)))
    width, height = SIZES[size]
    page.set_viewport_size({"width": width, "height": height})
    page.goto(f"{BASE}/core/inventory/view")
    expect(page.locator(ROWS)).to_have_count(1)
    expect(page.locator(ROWS)).to_contain_text("Orris")
    expect(page.locator("body")).not_to_contain_text("Juniper")
    expect(page.locator("#inv-filter-process")).to_be_hidden()
    page.wait_for_load_state("networkidle")
    links = page.eval_on_selector_all("a[href^='/']", "els => els.map(e => e.getAttribute('href'))")
    assert set(links) <= {
        "/core",
        "/core/inventory/view",
        "/core/inventory/add/manual",
        "/core/record",
        "/core/site-transfers",
        "/core/stocktake",
        "/core/settings",
    }, links
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    _shot(page, f"list-{size}")
    page.locator(ROWS).first.click()
    drawer = page.locator(".inv-drawer")
    expect(drawer).to_contain_text("Orris")
    expect(drawer.get_by_text("Audit history")).to_have_count(0)
    expect(drawer.locator(".inv-drawer__foot button")).to_have_text(["Move…", "Correct the count"])
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(400)  # the drawer slides in
    _shot(page, f"drawer-{size}")
    assert refused == [] and errors == []


@pytest.mark.parametrize("size", SIZES)
def test_they_add_a_delivery_and_correct_a_count(limited, sales_page, size):  # noqa: F811
    page, refused, errors = sales_page, [], []
    page.on("response", lambda r: refused.append((r.status, r.url)) if r.status >= 400 else None)
    page.on("pageerror", lambda e: errors.append(str(e)))
    width, height = SIZES[size]
    page.set_viewport_size({"width": width, "height": height})
    page.goto(f"{BASE}/core/inventory/view")
    page.get_by_role("link", name="Add to inventory").click()
    # Their one site is already chosen, though it isn't the business's default.
    expect(page.locator("[data-site-select]")).to_have_value(str(limited["id"]))
    expect(page.locator("[data-site-select] option")).to_have_count(1)
    page.get_by_label("Item name").fill("Glass bottles 700 mL")
    page.get_by_label("Quantity").fill("12")
    page.get_by_label("Unit", exact=True).select_option("units")
    expect(page.get_by_label("Pack size")).to_have_value("700 mL")
    page.wait_for_load_state("networkidle")
    expect(page.get_by_label("Total paid")).to_have_count(0)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    _shot(page, f"add-{size}")
    page.get_by_role("button", name="Add Inventory Item").click()
    page.wait_for_url("**/core/inventory/view")
    expect(page.locator(ROWS)).to_have_count(2)

    page.locator(ROWS).filter(has_text="Glass bottles").first.click()
    page.locator(".inv-drawer").get_by_role("button", name="Correct the count").click()
    sheet = page.get_by_role("dialog", name="Correct the count: Glass bottles 700 mL")
    expect(sheet.locator("input:visible, select:visible")).to_have_count(1)
    sheet.get_by_label("Quantity (units)").fill("10")
    page.wait_for_timeout(400)  # the sheet slides up
    _shot(page, f"count-{size}")
    sheet.get_by_role("button", name="Save changes").click()
    expect(page.locator(ROWS).filter(has_text="Glass bottles")).to_contain_text("10")
    page.wait_for_load_state("networkidle")
    assert refused == [] and errors == []


def test_a_link_to_a_page_they_cannot_open_leads_to_their_stock(limited, sales_page):  # noqa: F811
    """Links inside the app load part of a page; a refused one must still go somewhere."""
    page = sales_page
    page.goto(f"{BASE}/core/inventory/add/manual")
    page.wait_for_load_state("networkidle")
    page.locator(".breadcrumbs a[href='/core']").click()
    page.wait_for_url("**/core/inventory/view")
    expect(page.locator(ROWS)).to_have_count(1)


def test_with_two_sites_and_not_the_default_they_are_asked_which(limited, sales_page, org, db):  # noqa: F811
    another = Site(org_id=org.id, name="Second store")
    db.add(another)
    db.flush()
    role = db.query(OrgRoleSite).filter(OrgRoleSite.org_id == org.id).one()
    db.add(OrgRoleSite(org_id=org.id, role_id=role.role_id, site_id=another.id))
    db.commit()
    page = sales_page
    page.goto(f"{BASE}/core/inventory/add/manual")
    picker = page.locator("[data-site-select]")
    expect(picker).to_have_value("")
    expect(picker.locator("option")).to_have_text(["Choose a site", limited["name"], "Second store"])
    page.get_by_label("Item name").fill("Orris root")
    page.get_by_label("Quantity").fill("2")
    page.get_by_role("button", name="Add Inventory Item").click()
    assert picker.evaluate("e => e.validity.valueMissing")
    picker.select_option(label="Second store")
    page.get_by_role("button", name="Add Inventory Item").click()
    page.wait_for_url("**/core/inventory/view")
    expect(page.locator(ROWS)).to_have_count(2)


@pytest.mark.parametrize("size", SIZES)
def test_a_role_with_no_sites_says_so_and_can_sign_out(limited, sales_page, client, org, db, size):  # noqa: F811
    client.environ_base["HTTP_ACCEPT"] = "text/html"  # what a browser asks a page with; the fixture doesn't pass it on
    db.query(OrgRoleSite).filter(OrgRoleSite.org_id == org.id).delete(synchronize_session=False)
    db.commit()
    page = sales_page
    width, height = SIZES[size]
    page.set_viewport_size({"width": width, "height": height})
    page.goto(f"{BASE}/core/inventory/view")
    expect(page.get_by_role("heading", name="Your role has no sites yet")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    _shot(page, f"nosites-{size}")
    with page.expect_response("**/auth/logout") as signed_out:
        page.get_by_role("button", name="Sign out").click()
    assert signed_out.value.ok


def _shot(page, name):
    folder = os.environ.get("STAFF_SITE_SHOTS")
    if folder:
        page.screenshot(path=os.path.join(folder, name + ".png"))
        page.evaluate("document.documentElement.setAttribute('data-spa-theme', 'dark')")
        page.wait_for_timeout(300)
        page.screenshot(path=os.path.join(folder, name + "-dark.png"))
        page.evaluate("document.documentElement.removeAttribute('data-spa-theme')")
