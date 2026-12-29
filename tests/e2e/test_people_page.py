"""People and roles in a browser: a failed load leaves nothing to act on, custom roles open in a
dialog and delete only when asked twice, and the page's fit.

Requests are routed into the Flask test client (see test_crm_contact_sync_ui).
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from playwright.sync_api import expect

from app.core.db.models.org_role import OrgRole
from app.core.db.models.org_role_site import OrgRoleSite
from app.core.db.models.site import Site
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


def _pick_end_date(page, day, button):
    dialog = page.locator("[data-people-expiry-dialog]")
    dialog.get_by_label("Access ends").fill(day)
    dialog.get_by_role("button", name=button).click()


@pytest.mark.parametrize("width", [390, 1280, 1440])
def test_an_end_date_another_admin_gave_is_shown_before_it_can_be_changed(sales_page, db, org, width):  # noqa: F811
    """AUDITOR-EXPIRY-CONCURRENT-ASSIGNMENT: the second admin's later date silently replaced the first one's."""
    person = db.get(User, UserFactory(org_id=org.id, role=UserRole.MEMBER, first_name="Rua", last_name="Hill").id)
    db.commit()
    _open(sales_page, width)
    row = sales_page.locator("[data-person-id]", has_text="Rua Hill")
    expect(row.get_by_role("button", name="Change end date")).to_have_count(0)  # Staff have none
    soon, later = (datetime.now(UTC) + timedelta(days=days) for days in (2, 30))
    person.role, person.access_expires_at = UserRole.AUDITOR, soon
    db.commit()

    sales_page.get_by_label("Role for Rua Hill").select_option("auditor")
    _pick_end_date(sales_page, later.date().isoformat(), "Make auditor")
    message = sales_page.locator("[data-people-message]")
    expect(message).to_contain_text("Their role and end date are now Auditor, until")
    expect(message).to_contain_text("Nothing was saved")
    expect(row).to_contain_text("until")
    db.expire_all()
    assert person.access_expires_at == soon

    # Now it has been seen, so changing it is a choice.
    row.get_by_role("button", name="Change end date").click()
    expect(sales_page.locator("#people-expiry-date")).to_have_value(
        f"{soon.astimezone(ZoneInfo('Pacific/Auckland')):%Y-%m-%d}"
    )
    _pick_end_date(sales_page, later.date().isoformat(), "Save end date")
    expect(message).to_contain_text("Rua Hill has access until")
    assert sales_page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    db.expire_all()
    assert person.access_expires_at.astimezone(ZoneInfo("Pacific/Auckland")).date() == later.date()


def test_saving_the_same_end_date_does_not_give_back_access_that_ended_that_day(sales_page, db, org):  # noqa: F811
    """Codex on !1089: a 9 am cutoff shows only as its day, and saving that day unchanged moved it to midnight."""
    cutoff = datetime.now(UTC).replace(microsecond=0) - timedelta(seconds=1)
    person = db.get(User, UserFactory(org_id=org.id, role=UserRole.AUDITOR, first_name="Rua", last_name="Hill").id)
    person.access_expires_at = cutoff
    db.commit()
    _open(sales_page)
    sent = []
    sales_page.on("request", lambda r: sent.append(r.url) if r.method == "PATCH" else None)
    row = sales_page.locator("[data-person-id]", has_text="Rua Hill")
    row.get_by_role("button", name="Change end date").click()
    day = f"{cutoff.astimezone(ZoneInfo('Pacific/Auckland')):%Y-%m-%d}"
    expect(sales_page.locator("#people-expiry-date")).to_have_value(day)
    sales_page.locator("[data-people-expiry-dialog]").get_by_role("button", name="Save end date").click()
    expect(sales_page.locator("[data-people-message]")).to_contain_text("Rua Hill's end date is still")
    assert sent == []
    db.expire_all()
    assert person.access_expires_at == cutoff


def test_saving_an_unchanged_day_says_what_the_end_date_is_now(sales_page, db, org):  # noqa: F811
    """Codex on !1089: it said the old date still stood, after another admin had extended it."""
    # The same day in UTC and in New Zealand, and in a month every browser shortens the same way.
    soon, later = (datetime(2099, 1, day, 1, tzinfo=UTC) for day in (3, 28))
    browser = sales_page.context.new_cdp_session(sales_page)
    browser.send("Emulation.setTimezoneOverride", {"timezoneId": "Pacific/Auckland"})
    person = db.get(User, UserFactory(org_id=org.id, role=UserRole.AUDITOR, first_name="Rua", last_name="Hill").id)
    person.access_expires_at = soon
    db.commit()
    _open(sales_page)
    row = sales_page.locator("[data-person-id]", has_text="Rua Hill")
    expect(row).to_contain_text("3 Jan 2099")
    row.get_by_role("button", name="Change end date").click()
    person.access_expires_at = later
    db.commit()
    sales_page.locator("[data-people-expiry-dialog]").get_by_role("button", name="Save end date").click()
    message = sales_page.locator("[data-people-message]")
    expect(message).to_contain_text("they are Auditor and their access ends 28 Jan 2099. Nothing was saved.")
    expect(message).not_to_contain_text("still")
    expect(row).to_contain_text("28 Jan 2099")
    db.expire_all()
    assert person.access_expires_at == later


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


# --- answers that come late, and lists that moved on (review of !1075) ---------------------------

BATCHES = "See workflows, batches, steps and production history"


@pytest.fixture()
def bar(db, org):  # noqa: F811
    role = OrgRole(
        org_id=org.id, name="Bar team", base_role="sales", permissions=["inventory.view"], site_access_mode="all"
    )
    db.add(role)
    db.commit()
    return role


@pytest.fixture()
def give_site(cellar, db, org):  # noqa: F811
    def give(name):
        site = Site(org_id=org.id, name=name)
        db.add(site)
        db.flush()
        db.add(OrgRoleSite(org_id=org.id, role_id=cellar.id, site_id=site.id))
        db.commit()
        return str(site.id)

    yield give
    db.rollback()
    for model in (OrgRoleSite, OrgRole, Site):
        db.query(model).filter(model.org_id == org.id).delete(synchronize_session=False)
    db.commit()


def _hold(page, url, method):
    """Hold back the first such request. Returns what lets it go and waits for the page to have the answer."""
    held = []

    def answer(route):
        if route.request.method == method and not held:
            held.append(route)
        else:
            route.fallback()

    page.route(url, answer)

    def let_go():
        with page.expect_response(lambda response: response.request == held[0].request) as response:
            held[0].fallback()
        page.wait_for_timeout(300)
        return response.value.status

    return let_go


def test_a_site_added_meanwhile_is_not_dropped_by_the_retry(sales_page, cellar, give_site, db):  # noqa: F811
    cellar.site_access_mode = "selected"
    old = give_site("Old shed")
    dialog = _edit_cellar(sales_page)
    wanted = sorted([old, give_site("New shed")])  # another admin adds a site and gives it to the role

    dialog.get_by_label(BATCHES).check()
    dialog.get_by_role("button", name="Save role").click()
    expect(dialog.locator("[data-role-error]")).to_contain_text("Its site access is different.")
    expect(dialog.get_by_label("New shed")).to_be_checked()
    dialog.get_by_label(BATCHES).check()
    dialog.get_by_role("button", name="Save role").click()

    expect(dialog).to_be_hidden()
    db.expire_all()
    granted = db.query(OrgRoleSite.site_id).filter(OrgRoleSite.role_id == cellar.id)
    assert sorted(str(site_id) for (site_id,) in granted) == wanted


def test_a_role_made_and_given_meanwhile_shows_by_name(sales_page, db, org):  # noqa: F811
    person = db.get(User, UserFactory(org_id=org.id, role=UserRole.PRODUCTION, first_name="Rua", last_name="Hill").id)
    db.commit()
    _open(sales_page)
    select = sales_page.get_by_label("Role for Rua Hill")
    role = OrgRole(
        org_id=org.id, name="Tour guide", base_role="sales", permissions=["sales.view"], site_access_mode="all"
    )
    db.add(role)
    db.flush()
    person.role, person.custom_role_id = UserRole.SALES, role.id
    db.commit()

    select.select_option("member")

    expect(select.locator("option:checked")).to_have_text("Tour guide")
    expect(sales_page.locator("[data-people-message]")).to_contain_text("Choose again")
    select.select_option("member")
    expect(sales_page.locator("[data-people-message]")).to_contain_text("Rua Hill is now Staff")


def test_a_role_that_cannot_be_looked_up_is_never_shown_as_another(sales_page, db, org):  # noqa: F811
    person = db.get(User, UserFactory(org_id=org.id, role=UserRole.PRODUCTION, first_name="Rua", last_name="Hill").id)
    db.commit()
    _open(sales_page)
    select = sales_page.get_by_label("Role for Rua Hill")
    role = OrgRole(
        org_id=org.id, name="Tour guide", base_role="sales", permissions=["sales.view"], site_access_mode="all"
    )
    db.add(role)
    db.flush()
    person.role, person.custom_role_id = UserRole.SALES, role.id
    db.commit()
    sales_page.route("**/org/roles", lambda route: route.fulfill(status=503, json={"error": "Down"}))

    select.select_option("member")

    expect(select.locator("option:checked")).to_have_text("A newer role: reload")
    expect(select).to_be_disabled()
    expect(sales_page.locator("[data-people-message]")).to_contain_text("Reload the page before changing it.")


def test_a_late_refusal_for_one_role_leaves_the_next_one_alone(sales_page, cellar, bar, db):  # noqa: F811
    cellar.permissions = ["inventory.view", "sales.view"]
    db.commit()
    dialog = _edit_cellar(sales_page)
    cellar.permissions = ["sales.view"]
    db.commit()
    let_go = _hold(sales_page, f"**/org/roles/{cellar.id}", "PATCH")
    dialog.get_by_label(BATCHES).check()
    dialog.get_by_role("button", name="Save role").click()
    sales_page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    other = sales_page.get_by_role("dialog", name="Edit Bar team")

    def shows_the_bar_team():
        expect(other.get_by_label("Name")).to_have_value("Bar team")
        expect(other.get_by_label(STOCK)).to_be_checked()
        expect(other.get_by_label(SALES)).not_to_be_checked()
        expect(other.locator("[data-role-error]")).to_be_hidden()

    sales_page.get_by_role("button", name="Edit Bar team").click()
    assert let_go() == 409
    shows_the_bar_team()
    expect(sales_page.locator("#notification-modal")).to_contain_text("“Cellar door” was not saved")
    other.get_by_role("button", name="Cancel").click()
    sales_page.get_by_role("button", name="Edit Bar team").click()
    shows_the_bar_team()
    other.get_by_label("Name").fill("Bar crew")
    other.get_by_role("button", name="Save role").click()
    expect(other).to_be_hidden()
    db.expire_all()
    assert (bar.name, bar.permissions, cellar.permissions) == ("Bar crew", ["inventory.view"], ["sales.view"])


@pytest.mark.parametrize("action", ["save", "delete"])
def test_a_late_success_does_not_close_the_next_role(sales_page, cellar, bar, action):  # noqa: F811
    dialog = _edit_cellar(sales_page)
    let_go = _hold(sales_page, f"**/org/roles/{cellar.id}", "PATCH" if action == "save" else "DELETE")
    if action == "save":
        dialog.get_by_label("Name").fill("Cellar team")
        dialog.get_by_role("button", name="Save role").click()
    else:
        dialog.locator("[data-role-delete]").click()
        dialog.locator("[data-role-delete]").click()
    sales_page.keyboard.press("Escape")
    sales_page.get_by_role("button", name="Edit Bar team").click()
    other = sales_page.get_by_role("dialog", name="Edit Bar team")
    other.get_by_label("Name").fill("Bar crew")

    assert let_go() == 200

    expect(other).to_be_visible()
    expect(other.get_by_label("Name")).to_have_value("Bar crew")
    said = "Cellar team saved." if action == "save" else "Cellar door deleted."
    expect(sales_page.locator("[data-people-message]")).to_have_text(said)
    expect(sales_page.locator("#roles")).not_to_contain_text("Cellar door")


def test_a_late_invite_does_not_replace_the_next_one_being_typed(sales_page):  # noqa: F811
    _open(sales_page)
    dialog = sales_page.locator("[data-people-dialog]")
    let_go = _hold(sales_page, "**/org/users", "POST")
    sales_page.locator("[data-people-add]").click()
    dialog.locator("#people-email").fill("first@example.test")
    dialog.locator("[data-people-form] button[type=submit]").click()
    sales_page.keyboard.press("Escape")
    sales_page.locator("[data-people-add]").click()
    dialog.locator("#people-email").fill("second@example.test")

    assert let_go() == 201

    expect(dialog.locator("#people-email")).to_be_visible()
    expect(dialog.locator("#people-email")).to_have_value("second@example.test")
    expect(sales_page.locator("[data-people-message]")).to_contain_text("Invite created for first@example.test.")


UNTIL = (date.today() + timedelta(days=30)).isoformat()


def _late_refusal_while_inviting(page, db, org):  # noqa: F811
    """A role change is refused only after the invitation form has been opened and filled in."""
    person = db.get(User, UserFactory(org_id=org.id, role=UserRole.PRODUCTION, first_name="Rua", last_name="Hill").id)
    db.commit()
    _open(page)
    person.role = UserRole.SALES
    db.commit()
    let_go = _hold(page, f"**/org/users/{person.id}", "PATCH")
    page.get_by_label("Role for Rua Hill").select_option("member")
    page.locator("[data-people-add]").click()
    dialog = page.locator("[data-people-dialog]")
    dialog.locator("#people-email").fill("new@example.test")
    return dialog, let_go


def test_a_late_refusal_keeps_the_role_and_end_date_of_an_open_invitation(sales_page, db, org):  # noqa: F811
    dialog, let_go = _late_refusal_while_inviting(sales_page, db, org)
    role, until = dialog.locator("[data-people-role-select]"), dialog.locator("[name=access_expires_at]")
    role.select_option("auditor")
    until.fill(UNTIL)

    assert let_go() == 409
    expect(sales_page.locator("[data-people-message]")).to_contain_text("Choose again")

    expect(role).to_have_value("auditor")
    expect(until).to_be_visible()
    expect(until).to_have_value(UNTIL)
    with sales_page.expect_request(lambda r: r.method == "POST" and r.url.endswith("/org/users")) as sent:
        dialog.locator("[data-people-form] button[type=submit]").click()
    body = sent.value.post_data_json
    assert (body["role"], body["access_expires_at"]) == ("auditor", UNTIL)
    expect(dialog.locator("[data-people-invite-result]")).to_be_visible()


def test_a_role_deleted_while_inviting_is_said_not_swapped(sales_page, cellar, db, org):  # noqa: F811
    dialog, let_go = _late_refusal_while_inviting(sales_page, db, org)
    role, problem = dialog.locator("[data-people-role-select]"), dialog.locator("[data-people-form-error]")
    role.select_option(label="Cellar door")
    db.delete(cellar)
    db.commit()

    assert let_go() == 409

    expect(problem).to_have_text("“Cellar door” can’t be given any more. Choose another role.")
    expect(role.locator("option:checked")).to_have_text("Choose a role")
    sent = []
    sales_page.on("request", lambda r: sent.append(r.url) if r.method == "POST" else None)
    dialog.locator("[data-people-form] button[type=submit]").click()
    expect(problem).to_have_text("Choose a role.")
    assert sent == []
    role.select_option("sales")
    dialog.locator("[data-people-form] button[type=submit]").click()
    expect(dialog.locator("[data-people-invite-result]")).to_be_visible()


def test_a_late_role_save_keeps_the_role_of_an_open_invitation(sales_page, cellar):  # noqa: F811
    """INVITE-ROLE-RESET-ON-SAVE: the same after a save that worked."""
    edit = _edit_cellar(sales_page)
    let_go = _hold(sales_page, f"**/org/roles/{cellar.id}", "PATCH")
    edit.get_by_label("Name").fill("Cellar team")
    edit.get_by_role("button", name="Save role").click()
    sales_page.keyboard.press("Escape")
    sales_page.get_by_role("navigation", name="People and roles").get_by_role("link", name="People").click()
    sales_page.locator("[data-people-add]").click()
    dialog = sales_page.locator("[data-people-dialog]")
    dialog.locator("[data-people-role-select]").select_option("auditor")
    dialog.locator("[name=access_expires_at]").fill(UNTIL)

    assert let_go() == 200
    expect(sales_page.locator("[data-people-message]")).to_contain_text("Cellar team saved.")

    expect(dialog.locator("[data-people-role-select]")).to_have_value("auditor")
    expect(dialog.locator("[name=access_expires_at]")).to_be_visible()
    expect(dialog.locator("[name=access_expires_at]")).to_have_value(UNTIL)


@pytest.mark.parametrize("switched_on", [False, True])
def test_a_role_limited_to_some_sites_can_be_given_only_where_that_is_switched_on(
    sales_page,  # noqa: F811
    cellar,
    db,  # noqa: F811
    monkeypatch,
    switched_on,
):
    # The page said "not given to anyone yet" whatever the server allowed.
    monkeypatch.setattr("app.core.security.staff_site_roles.SELECTED_SITE_ROLES_ACTIVE", switched_on)
    cellar.site_access_mode = "selected"
    db.commit()
    hint = _edit_cellar(sales_page).locator(".pp-sites .pp-hint").last
    expect(hint).to_contain_text("No sites ticked means no access.")
    if switched_on:
        expect(hint).not_to_contain_text("not given to anyone")
    else:
        expect(hint).to_contain_text("can be prepared now but not given to anyone yet")
    option = sales_page.locator("select[name='role'] option", has_text="Cellar door")
    expect(option).to_be_attached()
    assert option.evaluate("(o) => o.disabled") is not switched_on


EVERY_SITE = "All sites"


@pytest.fixture()
def distillery_floor(cellar, give_site, db, monkeypatch):  # noqa: F811
    """A role limited to the Distillery, on a site where such roles can be given."""
    monkeypatch.setattr("app.core.security.staff_site_roles.SELECTED_SITE_ROLES_ACTIVE", True)
    give_site("Distillery")
    cellar.site_access_mode = "selected"
    cellar.permissions = ["inventory.view", "sales.view"]
    db.commit()
    return cellar


def _now_every_site(role, db):  # noqa: F811
    db.query(OrgRoleSite).filter(OrgRoleSite.role_id == role.id).delete(synchronize_session=False)
    role.site_access_mode = "all"
    db.commit()


def test_an_invitation_never_gives_a_role_that_was_widened_meanwhile(sales_page, distillery_floor, db, org):  # noqa: F811
    _open(sales_page)
    sales_page.locator("[data-people-add]").click()
    dialog = sales_page.locator("[data-people-dialog]")
    choice = dialog.locator("[data-people-role-select]")
    dialog.locator("[name=email]").fill("floor@example.com")
    choice.select_option(label="Cellar door")
    _now_every_site(distillery_floor, db)

    dialog.locator("button[type=submit]").click()
    expect(dialog.locator("[data-people-form-error]")).to_contain_text("what “Cellar door” can do since you picked it")
    expect(choice).to_have_value("")
    expect(dialog.locator("[name=email]")).to_have_value("floor@example.com")
    assert db.query(User).filter(User.org_id == org.id, User.email == "floor@example.com").count() == 0

    choice.select_option(label="Cellar door")  # a fresh choice of the role as it is now
    dialog.locator("button[type=submit]").click()
    expect(dialog.locator("[data-people-invite-result]")).to_be_visible()
    db.query(User).filter(User.org_id == org.id, User.email == "floor@example.com").update({"custom_role_id": None})
    db.commit()


def test_a_person_never_gets_a_role_that_was_widened_meanwhile(sales_page, distillery_floor, db, org):  # noqa: F811
    person = UserFactory(org_id=org.id, first_name="Ana", last_name="Tipene", role=UserRole.PRODUCTION)
    db.commit()
    person_id = person.id
    _open(sales_page)
    choice = sales_page.get_by_label("Role for Ana Tipene")
    _now_every_site(distillery_floor, db)

    choice.select_option(label="Cellar door")
    message = sales_page.locator("[data-people-message]")
    expect(message).to_contain_text("what “Cellar door” can do since you picked it")
    expect(choice).to_have_value("production")
    db.expire_all()
    assert db.get(User, person_id).custom_role_id is None

    choice.select_option(label="Cellar door")
    expect(message).to_contain_text("Ana Tipene is now Cellar door.")
    db.query(User).filter(User.id == person_id).update({"custom_role_id": None})  # the role goes after the test
    db.commit()


def test_the_editor_says_what_a_limited_role_can_really_do(sales_page, distillery_floor, db):  # noqa: F811
    dialog = _edit_cellar(sales_page)
    effect = dialog.locator("[data-site-effect]")
    expect(effect).to_contain_text("At its sites, this role can only: see stock, transfers and stocktakes.")
    expect(effect).to_contain_text("The other ticks are kept but don’t apply")

    dialog.get_by_label(STOCK).uncheck()
    expect(effect).to_contain_text("Its people could only open their own account.")
    see, record = "See workflows, batches, steps", "Start batches, complete steps"
    adjust = "Receive, edit, adjust and remove stock"
    for alone, needed in ((adjust, STOCK), (record, see), (see, record)):  # by itself it only opens their account
        dialog.get_by_label(alone).check()
        expect(effect).to_contain_text("Its people could only open their own account.")
        expect(effect).to_contain_text(f"also needs “{needed}")
        dialog.get_by_label(alone).uncheck()
    for tick in (STOCK, adjust, see, record):
        dialog.get_by_label(tick).check()
    expect(effect).to_contain_text("add, adjust and move stock, send and receive transfers, and count stock")
    expect(effect).to_contain_text("start batches and record steps, with evidence")
    for wrong in ("also needs", "suppliers", "tasks"):
        expect(effect).not_to_contain_text(wrong)
    for tick in (STOCK, adjust, see, record):
        dialog.get_by_label(tick).uncheck()
    dialog.get_by_label("Site access", exact=True).select_option(label=EVERY_SITE)
    expect(effect).to_be_hidden()
    dialog.get_by_label("Site access", exact=True).select_option(label="Selected sites")
    expect(effect).to_be_visible()

    dialog.get_by_role("button", name="Save role").click()
    expect(sales_page.locator("[data-people-message]")).to_contain_text("Everyone with it is limited to its sites.")
    db.expire_all()
    assert db.get(OrgRole, distillery_floor.id).permissions == ["sales.view"]
