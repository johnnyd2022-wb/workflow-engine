"""Compliance settings in a browser: a Save per section that saves only that section, keys set
elsewhere kept, the Licensing tab following the licence, a failed load that hides the settings,
and the page's fit.

Requests are routed into the Flask test client (see test_customs_premises_browser).
"""

from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export
from tests.test_customs_premises import clients  # noqa: F401 -- fixture re-export

pytestmark = pytest.mark.e2e

HOST = "settings.test"
READY = "[data-compliant-configuration-root][aria-busy='false']"
PROFILE = {
    "enabled": True,
    "industry_module": "nz_alcohol",
    "settings": {
        "alcohol_product_types": ["spirits"],
        "food_control_programme": "np3",
        "np3_check_review_intervals": {"allergen-management": 3},
    },
}


def _open(browser, client, width=1440, style="1"):
    page = browser.new_page(viewport={"width": width, "height": 900})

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
    page.goto(f"https://{HOST}/compliant/nz-alcohol/configuration")
    page.locator(READY).wait_for()
    return page


def _set_up(client):
    assert client.put("/api/compliant/profile", json=PROFILE).status_code == 200


def _settings(client):
    return client.get("/api/compliant/overview").get_json()["profile"]["settings"]


def test_a_section_saves_only_itself_and_keeps_what_others_set(clients, browser):  # noqa: F811
    # The page was one form with one Save, so every save sent every field on it.
    _, client, _, _ = clients
    _set_up(client)
    page = _open(browser, client)
    try:
        rules = [{"match_type": "contains", "pattern": "Gin"}]
        assert client.put("/api/compliant/nz-alcohol/abv-rules", json={"rules": rules}).status_code == 200
        page.locator("#licence input[name='liquor_licence_reference']").fill("LIQ/OFF/2026/114")
        evidence = page.locator("#evidence")
        evidence.locator("input[name='require_core_source_refs']").check()
        evidence.get_by_role("button", name="Save").click()
        expect(evidence.locator("[data-cs-saved]")).to_have_text("Saved.")
        settings = _settings(client)
        assert settings["require_core_source_refs"] is True
        assert not settings.get("liquor_licence_reference")
        # A check's own review interval, set on its page, survives.
        assert settings["np3_check_review_intervals"] == {"allergen-management": 3}
        assert settings["abv_product_rules"] == rules
        expect(page.locator("#licence input[name='liquor_licence_reference']")).to_have_value("LIQ/OFF/2026/114")
    finally:
        page.close()


def test_choosing_a_licence_shows_the_licensing_tab(clients, browser):  # noqa: F811
    _, client, _, _ = clients
    _set_up(client)
    page = _open(browser, client)
    try:
        tab = page.locator("[data-section-tab='licensing']")
        expect(tab).to_be_hidden()
        licence = page.locator("#licence")
        licence.get_by_label("Off-licence").check()
        licence.get_by_role("button", name="Save").click()
        expect(tab).to_be_visible()
        assert _settings(client)["liquor_licence_types"] == ["off"]
    finally:
        page.close()


def test_settings_that_did_not_load_cannot_be_saved_over(clients, browser):  # noqa: F811
    # The form stayed on screen after a failed load with compliance unticked, so one Save
    # switched Compliance off.
    _, client, _, _ = clients
    _set_up(client)
    page = _open(browser, client)
    try:
        page.route(
            "**/api/compliant/overview", lambda route: route.fulfill(status=503, json={"error": "Could not load."})
        )
        page.reload()
        page.locator(READY).wait_for()
        expect(page.get_by_role("alert").filter(has_text="Could not load.")).to_be_visible()
        expect(page.locator("#workspace")).to_be_hidden()
        page.unroute("**/api/compliant/overview")
        page.get_by_role("button", name="Try again").click()
        expect(page.locator("#workspace input[name='enabled']")).to_be_checked()
    finally:
        page.close()


def test_the_visit_section_follows_the_programme(clients, browser):  # noqa: F811
    _, client, _, _ = clients
    _set_up(client)
    page = _open(browser, client)
    try:
        expect(page.locator("#visit")).to_be_visible()
        food = page.locator("#food-safety")
        food.locator("#cs-programme").select_option("none")
        expect(food.locator("#cs-review-interval")).to_be_hidden()
        food.get_by_role("button", name="Save").click()
        expect(page.locator("#visit")).to_be_hidden()
        expect(page.locator("[data-section-tab='np3']")).to_be_hidden()
    finally:
        page.close()


def test_ticking_a_product_for_abv_ticks_that_output_not_its_namesakes(clients, browser, db):  # noqa: F811
    # A tick saved an exact-name rule, so ticking one workflow's "Gin" also required ABV on
    # every other workflow's "Gin" (NAMEID-STARTER-PACK). A tick is that output, by its id.
    from uuid import uuid4

    from app.core.db.repositories.process_repo import ProcessRepository
    from tests.dag_traversal_helpers import clear_org_synthetic_data

    org, client, _, _ = clients
    _set_up(client)
    repo = ProcessRepository(db)
    output_ids = {}
    for workflow in ("Gin still", "Gin trial"):
        process = repo.create_process(org_id=org.id, name=workflow)
        output_ids[workflow] = str(uuid4())
        repo.add_step(
            process_id=process.id,
            org_id=org.id,
            step_number=1,
            position=1000,
            name="Bottle",
            outputs=[{"id": output_ids[workflow], "name": "Gin", "quantity": 1, "unit": "units"}],
        )
    db.commit()
    page = _open(browser, client)
    try:
        abv = page.locator("#abv")
        still = abv.locator("label.cs-abv").filter(has_text="Gin still").get_by_role("checkbox")
        trial = abv.locator("label.cs-abv").filter(has_text="Gin trial").get_by_role("checkbox")
        still.check()
        expect(trial).not_to_be_checked()
        abv.get_by_role("button", name="Save").click()
        expect(abv.locator("[data-cs-saved]")).to_have_text("Saved.")
        rules = _settings(client)["abv_product_rules"]
        assert rules == [{"match_type": "output", "output_id": output_ids["Gin still"]}]
        expect(still).to_be_checked()
        expect(trial).not_to_be_checked()
        still.uncheck()
        abv.get_by_role("button", name="Save").click()
        expect(abv.locator("[data-cs-saved]")).to_have_text("Saved.")
        assert _settings(client)["abv_product_rules"] == []
    finally:
        page.close()
        clear_org_synthetic_data(db, org.id)
        db.commit()


def test_legacy_abv_rule_is_shared_and_an_output_without_id_cannot_be_ticked(clients, browser, db):  # noqa: F811
    from uuid import uuid4

    from app.core.db.repositories.process_repo import ProcessRepository
    from tests.dag_traversal_helpers import clear_org_synthetic_data
    from tests.uuid_text import visible_uuids

    org, client, _, _ = clients
    _set_up(client)
    repo = ProcessRepository(db)
    for workflow, output in (
        ("Gin still", {"id": str(uuid4()), "name": "Gin"}),
        ("Gin trial", {"id": str(uuid4()), "name": "Gin"}),
        ("Gin archive", {"name": "Gin"}),
    ):
        process = repo.create_process(org_id=org.id, name=workflow)
        repo.add_step(
            process_id=process.id, org_id=org.id, step_number=1, position=1000, name="Bottle", outputs=[output]
        )
    legacy = {"match_type": "exact", "pattern": "Gin"}
    url = "/api/compliant/nz-alcohol/abv-rules"
    assert client.put(url, json={"rules": [legacy]}).status_code == 200

    page = _open(browser, client)
    try:
        abv = page.locator("#abv")
        still = abv.locator("label.cs-abv").filter(has_text="Gin still").get_by_role("checkbox")
        trial = abv.locator("label.cs-abv").filter(has_text="Gin trial").get_by_role("checkbox")
        archive = abv.locator("label.cs-abv").filter(has_text="Gin archive").get_by_role("checkbox")
        for box in (still, trial, archive):
            expect(box).to_be_checked()
            expect(box).to_be_disabled()
        abv.get_by_role("button", name="Remove rule: Name is exactly “Gin”").click()
        expect(archive).not_to_be_checked()
        expect(archive).to_be_disabled()
        still.check()
        expect(trial).not_to_be_checked()
        abv.get_by_role("button", name="Save").click()
        expect(abv.locator("[data-cs-saved]")).to_have_text("Saved.")
        assert [rule["match_type"] for rule in _settings(client)["abv_product_rules"]] == ["output"]
        assert visible_uuids(abv.inner_html()) == []
    finally:
        page.close()
        clear_org_synthetic_data(db, org.id)
        db.commit()


@pytest.mark.parametrize("width", [390, 1440, 1920], ids=["phone", "laptop", "wall"])
def test_the_page_fits_without_sideways_scroll(clients, browser, width):  # noqa: F811
    _, client, _, _ = clients
    _set_up(client)
    page = _open(browser, client, width=width)
    try:
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        for section in ("#workspace", "#products", "#food-safety", "#visit", "#licence", "#trade-waste", "#abv"):
            expect(page.locator(section)).to_be_visible()
    finally:
        page.close()
