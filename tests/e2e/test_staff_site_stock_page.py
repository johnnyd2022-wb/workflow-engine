"""The stock page for someone limited to one site, in a browser (S2S-SITES-STAFF): signing in lands there, it shows
that site's lots only, offers nothing they can't open, and asks the server for nothing they'd be refused.

The release gate is off in the code; it is switched on here. Set STAFF_SITE_SHOTS to a directory for screenshots.
"""

from __future__ import annotations

import os

import pytest
from playwright.sync_api import expect

from app.core.db.models.org_role import OrgRole
from app.core.db.models.org_role_site import OrgRoleSite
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
    assert set(links) <= {"/core", "/core/inventory/view", "/core/settings"}, links
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    _shot(page, f"list-{size}")
    page.locator(ROWS).first.click()
    drawer = page.locator(".inv-drawer")
    expect(drawer).to_contain_text("Orris")
    expect(drawer.get_by_text("Audit history")).to_have_count(0)
    expect(drawer.get_by_role("button", name="Edit this line")).to_have_count(0)
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(400)  # the drawer slides in
    _shot(page, f"drawer-{size}")
    assert refused == [] and errors == []


def _shot(page, name):
    folder = os.environ.get("STAFF_SITE_SHOTS")
    if folder:
        page.screenshot(path=os.path.join(folder, name + ".png"))
