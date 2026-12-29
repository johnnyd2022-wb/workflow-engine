"""The Licensing page in a browser: the four answers up front, dialogs instead of browser
prompts, the log, and the page's fit at phone, laptop and wall widths."""

import re
from datetime import date, timedelta
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from app.features.compliant.models.licensing import LicensingLogEntry
from tests.test_licensing import _busy_log, _licence, flask_app, world  # noqa: F401

pytestmark = pytest.mark.e2e

HOST = "licensing.test"
PAGE = f"https://{HOST}/compliant/nz-alcohol/licensing"
READY = "[data-licensing-root][aria-busy='false']"
PHONE = {"width": 390, "height": 844}
SMALL = {"width": 1280, "height": 800}
LAPTOP = {"width": 1440, "height": 900}
WALL = {"width": 1920, "height": 1080}


def _open(browser, client, viewport=LAPTOP, query=""):
    """The page served by the test client through a route, so no live server is needed."""
    page = browser.new_page(viewport=viewport)

    def proxy(route):
        request = route.request
        parsed = urlsplit(request.url)
        if parsed.netloc != HOST:
            route.abort()
            return
        path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        response = client.open(
            path,
            method=request.method,
            data=request.post_data,
            headers={"Content-Type": request.headers.get("content-type", "application/json")},
        )
        route.fulfill(status=response.status_code, body=response.data, headers={"Content-Type": response.content_type})

    page.route("**/*", proxy)
    # A browser prompt here is a defect: dates and names are asked for in the page.
    page.native_dialogs = []
    page.on("dialog", lambda d: (page.native_dialogs.append(d.message), d.dismiss()))
    page.goto(PAGE + query)
    page.locator(READY).wait_for()
    return page


def _fact(page, label):
    return page.locator(".lic-fact", has_text=label).locator(".lic-fact__value")


def test_the_first_screen_answers_licence_managers_checks_and_log(world, browser):  # noqa: F811
    _licence(world["client"])  # expires in 70 days: the last day to file is about six weeks out
    page = _open(browser, world["client"])
    try:
        expect(_fact(page, "Licence")).to_have_text("Renewal due")
        expect(_fact(page, "Certified managers")).to_have_text("None current")
        expect(_fact(page, "Checks with proof")).to_contain_text("of 8 current")
        expect(_fact(page, "Incident and refusal log")).to_have_text("Nothing logged")
        expect(page.locator(".licensing-card .lic-status")).to_have_text("Renewal due")
    finally:
        page.close()


def test_renewal_lodged_asks_for_the_date_in_the_page_not_a_browser_prompt(world, browser):  # noqa: F811
    _licence(world["client"])
    page = _open(browser, world["client"])
    try:
        page.locator(".licensing-card").get_by_role("button", name="Renewal lodged").click()
        ask = page.locator("[data-lic-dialog='ask']")
        expect(ask).to_be_visible()
        lodged = (date.today() - timedelta(days=1)).isoformat()
        ask.locator("input").fill(lodged)
        ask.get_by_role("button", name="Save").click()
        expect(ask).to_be_hidden()
        expect(page.locator(".licensing-card .lic-status")).to_have_text(f"Renewal lodged {lodged}")
        expect(page.locator(".licensing-card").get_by_role("button", name="Renewal granted")).to_be_visible()
        assert page.native_dialogs == []
    finally:
        page.close()


def test_logging_a_refusal_from_the_header_adds_it_to_the_log(world, browser):  # noqa: F811
    page = _open(browser, world["client"])
    try:
        page.get_by_role("button", name="Log a refusal or incident").click()
        form = page.locator("[data-log-form]")
        form.locator("textarea[name='description']").fill("No ID at the cellar door; looked about 19.")
        form.get_by_role("button", name="Add to the log").click()
        expect(page.locator("[data-lic-dialog='log']")).to_be_hidden()
        expect(page.locator(".lic-row--log")).to_have_count(1)
        expect(page.locator(".lic-row--log")).to_contain_text("looked about 19")
        expect(_fact(page, "Incident and refusal log")).to_have_text("1 entry")
    finally:
        page.close()


def test_the_log_shows_the_latest_five_then_all_on_request(world, browser):  # noqa: F811
    client = world["client"]
    for n in range(7):
        client.post("/api/compliant/licensing/log", json={"kind": "id_refusal", "description": f"Refusal {n}"})
    page = _open(browser, client)
    try:
        expect(page.locator(".lic-row--log")).to_have_count(5)
        page.get_by_role("button", name="Show all 7 entries").click()
        expect(page.locator(".lic-row--log")).to_have_count(7)
    finally:
        page.close()


@pytest.mark.parametrize("viewport", [PHONE, SMALL, LAPTOP], ids=["phone", "laptop", "desktop"])
def test_the_first_entry_of_a_long_log_can_be_reached(world, db, browser, viewport):  # noqa: F811
    """LICENSING-WINE-LISTS-CAPPED: the page stopped at the newest 200, and said that was all of them."""
    _busy_log(world, db, days_ago=1)
    page = _open(browser, world["client"], viewport=viewport)
    try:
        log, rows = page.locator("#lic-log"), page.locator(".lic-row--log")
        expect(_fact(page, "Incident and refusal log")).to_have_text("206 entries")
        expect(log).to_contain_text("Showing 5 of 206 entries.")
        for shown in (55, 105, 155, 205):
            log.get_by_role("button", name="Show older entries").click()
            expect(rows).to_have_count(shown)
        log.get_by_role("button", name="Show all 206 entries").click()
        expect(rows).to_have_count(206)
        expect(rows.last).to_contain_text("The first refusal")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

        # Adding one starts again from the newest, still with the way to the rest.
        page.get_by_role("button", name="Log a refusal or incident").click()
        page.locator("[data-log-form] textarea[name='description']").fill("One more")
        page.locator("[data-log-form]").get_by_role("button", name="Add to the log").click()
        expect(rows.first).to_contain_text("One more")
        expect(log).to_contain_text("Showing 200 of 207 entries.")
        log.get_by_role("button", name="Show all 207 entries").click()
        expect(rows).to_have_count(207)
        log.get_by_role("button", name="Show the latest 5").click()
        expect(rows).to_have_count(5)
    finally:
        page.close()


def test_an_entry_dated_earlier_meanwhile_does_not_hide_the_oldest(world, db, browser):  # noqa: F811
    """Codex on !1092: the page stopped at the total it started with, so the oldest dropped off the end."""
    _busy_log(world, db, days_ago=1)
    entries = db.query(LicensingLogEntry).filter_by(org_id=world["org"].id).order_by(LicensingLogEntry.occurred_at)
    oldest = entries.first().occurred_at
    page = _open(browser, world["client"], viewport=LAPTOP)
    try:
        log, rows = page.locator("#lic-log"), page.locator(".lic-row--log")
        expect(log).to_contain_text("Showing 5 of 206 entries.")
        for n in range(50):  # as many as one page of older ones, all just after the oldest
            at = oldest + timedelta(seconds=n + 1)
            db.add(LicensingLogEntry(org_id=world["org"].id, kind="incident", description=f"Late {n}", occurred_at=at))
        db.commit()
        more = log.get_by_role("button", name=re.compile("^Show (older|all)"))
        for shown in (55, 105, 155, 205, 255):
            more.click()
            expect(rows).to_have_count(shown)
        more.click()
        expect(rows).to_have_count(256)
        expect(rows.last).to_contain_text("The first refusal")
        expect(log).to_contain_text("Showing 256 of 256 entries.")
    finally:
        page.close()


@pytest.mark.parametrize("viewport", [PHONE, LAPTOP, WALL], ids=["phone", "laptop", "wall"])
def test_the_page_fits_without_sideways_scroll(world, browser, viewport):  # noqa: F811
    client = world["client"]
    _licence(client)
    client.post("/api/compliant/licensing/log", json={"kind": "incident", "description": "A broken bottle."})
    page = _open(browser, client, viewport=viewport)
    try:
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        for region in ("#lic-licences", "#lic-managers", "#lic-checks", "#lic-log"):
            expect(page.locator(region)).to_be_visible()
        expect(page.locator("[data-style-pick]")).to_have_count(0)
    finally:
        page.close()


def test_licence_type_requires_the_corresponding_dates(world, browser):  # noqa: F811
    page = _open(browser, world["client"])
    try:
        page.get_by_role("button", name="Add a licence").click()
        form = page.locator("[data-licence-form]")
        expect(form.get_by_label("Expires")).to_have_attribute("required", "")
        form.get_by_label("Type").select_option("special")
        expect(form.get_by_label("Expires")).not_to_have_attribute("required", "")
        expect(form.get_by_label("Event starts")).to_have_attribute("required", "")
        assert form.get_by_label("Event starts").evaluate("(field) => field.validity.valueMissing")
    finally:
        page.close()
