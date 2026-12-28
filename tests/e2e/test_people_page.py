"""People and roles in a browser: a failed load leaves nothing to act on, custom roles open in a
dialog and delete only when asked twice, and the page's fit.

Requests are routed into the Flask test client (see test_crm_contact_sync_ui).
"""

from __future__ import annotations

import pytest
from playwright.sync_api import expect

from app.core.db.models.org_role import OrgRole
from app.core.db.models.user import User, UserRole
from tests.e2e.test_crm_contact_sync_ui import client, sales_page  # noqa: F401 -- fixture re-export
from tests.factories import UserFactory
from tests.test_crm import db, org  # noqa: F401 -- fixture re-export
from tests.test_crm import user as _member  # noqa: F401 -- fixture re-export

pytestmark = pytest.mark.e2e

PAGE = "https://crm.test/core/people"
READY = "[data-people-root][aria-busy='false']"


@pytest.fixture()
def user(_member, db):  # noqa: F811
    _member.role = UserRole.ADMIN
    db.commit()
    return _member


@pytest.fixture()
def cellar(db, org):  # noqa: F811
    role = OrgRole(
        org_id=org.id, name="Cellar door", base_role="sales", permissions=["sales.view"], site_access_mode="all"
    )
    db.add(role)
    db.commit()
    return role


def _open(page, width=1440, hash_=""):
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(f"{PAGE}{hash_}")
    page.locator(READY).wait_for()


def test_people_that_did_not_load_leave_nothing_to_act_on(sales_page):  # noqa: F811
    # A failed load left an empty list and a role list stuck on "Loading…".
    sales_page.route("**/org/users", lambda route: route.fulfill(status=503, json={"error": "People could not load."}))
    _open(sales_page)
    expect(sales_page.get_by_role("alert")).to_contain_text("People could not load.")
    expect(sales_page.locator("#people")).to_be_hidden()
    expect(sales_page.locator("#roles")).to_be_hidden()
    sales_page.unroute("**/org/users")
    sales_page.get_by_role("button", name="Try again").click()
    expect(sales_page.locator("#people")).to_be_visible()
    expect(sales_page.locator("[data-people-summary]")).to_have_text("1 person can sign in")


def test_a_custom_role_is_edited_in_a_dialog(sales_page, cellar, client):  # noqa: F811
    _open(sales_page)
    sales_page.get_by_role("navigation", name="People and roles").get_by_role("link", name="Roles").click()
    roles = sales_page.locator("#roles")
    expect(roles.locator(".pp-role-row")).to_have_count(7)
    roles.get_by_role("button", name="Edit Cellar door").click()
    dialog = sales_page.get_by_role("dialog", name="Edit Cellar door")
    expect(dialog.get_by_label("See customers, invoices and revenue")).to_be_checked()
    dialog.get_by_label("See stock on hand, suppliers and traceability").check()
    dialog.get_by_role("button", name="Save role").click()
    expect(dialog).to_be_hidden()
    expect(roles).to_contain_text("2 permissions")
    saved = next(r for r in client.get("/org/roles").get_json()["custom_roles"] if r["name"] == "Cellar door")
    assert sorted(saved["permissions"]) == ["inventory.view", "sales.view"]


def _edit_cellar(page):
    _open(page, hash_="#roles")
    page.get_by_role("button", name="Edit Cellar door").click()
    return page.get_by_role("dialog", name="Edit Cellar door")


SALES, STOCK = "See customers, invoices and revenue", "See stock on hand, suppliers and traceability"


def test_renaming_a_role_on_an_old_page_leaves_a_removed_permission_removed(sales_page, cellar, db):  # noqa: F811
    cellar.permissions = ["inventory.view", "sales.view"]
    db.commit()
    dialog = _edit_cellar(sales_page)
    cellar.permissions = ["sales.view"]  # another admin, meanwhile
    db.commit()
    dialog.get_by_label("Name").fill("Cellar team")
    with sales_page.expect_request("**/org/roles/*") as sent:
        dialog.get_by_role("button", name="Save role").click()
    assert sent.value.post_data_json == {"name": "Cellar team", "seen": {"name": "Cellar door"}}
    expect(dialog).to_be_hidden()
    db.expire_all()
    assert (cellar.name, cellar.permissions) == ("Cellar team", ["sales.view"])


def test_a_second_save_does_not_restore_a_removed_permission(sales_page, cellar, db):  # noqa: F811
    cellar.permissions = ["inventory.view", "sales.view"]
    db.commit()
    dialog = _edit_cellar(sales_page)
    cellar.permissions = ["sales.view"]
    db.commit()
    dialog.get_by_label("See workflows, batches, steps and production history").check()
    dialog.get_by_role("button", name="Save role").click()
    alert = dialog.locator("[data-role-error]")
    expect(alert).to_contain_text(f"Removed: “{STOCK}”")
    # The boxes show what the role has now, so the person starts from there.
    expect(dialog.get_by_label(STOCK)).not_to_be_checked()
    expect(dialog.get_by_label(SALES)).to_be_checked()
    expect(dialog.get_by_label("See workflows, batches, steps and production history")).not_to_be_checked()
    dialog.get_by_role("button", name="Save role").click()
    expect(dialog).to_be_hidden()
    db.expire_all()
    assert cellar.permissions == ["sales.view"]

    # Ticked again, on purpose, it saves.
    sales_page.get_by_role("button", name="Edit Cellar door").click()
    dialog.get_by_label(STOCK).check()
    dialog.get_by_role("button", name="Save role").click()
    expect(dialog).to_be_hidden()
    db.expire_all()
    assert sorted(cellar.permissions) == ["inventory.view", "sales.view"]


def test_a_role_somebody_else_gave_meanwhile_shows_before_it_is_changed(sales_page, cellar, db, org):  # noqa: F811
    person = db.get(User, UserFactory(org_id=org.id, role=UserRole.PRODUCTION, first_name="Rua", last_name="Hill").id)
    db.commit()
    _open(sales_page)
    select = sales_page.get_by_label("Role for Rua Hill")
    person.role = UserRole.MEMBER
    db.commit()
    select.select_option("sales")
    expect(sales_page.locator("[data-people-message]")).to_contain_text("Their role is now")
    expect(select).to_have_value("member")
    select.select_option("sales")
    expect(sales_page.locator("[data-people-message]")).to_contain_text("Rua Hill is now")
    db.expire_all()
    assert person.role == UserRole.SALES


def test_deleting_a_role_asks_twice_in_place(sales_page, cellar, client):  # noqa: F811
    # It used window.confirm, which some browsers block.
    _open(sales_page)
    sales_page.get_by_role("navigation", name="People and roles").get_by_role("link", name="Roles").click()
    sales_page.get_by_role("button", name="Edit Cellar door").click()
    delete = sales_page.get_by_role("dialog").locator("[data-role-delete]")
    delete.click()
    expect(delete).to_have_text("Delete Cellar door?")
    assert any(r["name"] == "Cellar door" for r in client.get("/org/roles").get_json()["custom_roles"])
    delete.click()
    expect(sales_page.locator("#roles")).not_to_contain_text("Cellar door")


def test_people_and_roles_show_one_at_a_time(sales_page):  # noqa: F811
    _open(sales_page)
    expect(sales_page.locator("#roles")).to_be_hidden()
    sales_page.get_by_role("navigation", name="People and roles").get_by_role("link", name="Roles").click()
    expect(sales_page.locator("#roles")).to_be_visible()
    expect(sales_page.locator("#people")).to_be_hidden()


@pytest.mark.parametrize("width", [390, 1440, 1920], ids=["phone", "laptop", "wall"])
def test_the_page_fits_without_sideways_scroll(sales_page, cellar, width):  # noqa: F811
    _open(sales_page, width=width)
    assert sales_page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    expect(sales_page.locator("#people .pp-person")).to_have_count(1)
