"""The standalone concepts let a drinks maker trace a batch without an app or network."""

from pathlib import Path

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.e2e

CONCEPTS = Path(__file__).resolve().parents[2] / "docs" / "design-options" / "nz-drinks-landing"


@pytest.mark.parametrize("filename", ["index.html", "glass.html"])
def test_producer_links_open_the_matching_batch(browser, filename):
    context = browser.new_context(java_script_enabled=False, offline=True)
    try:
        page = context.new_page()
        page.goto((CONCEPTS / filename).as_uri())
        page.get_by_role("link", name="Explore the beer example").focus()
        page.keyboard.press("Enter")
        expect(page.get_by_role("heading", name="Southern pale ale")).to_be_visible()

        switcher = page.get_by_role("navigation", name="Choose a producer example")
        switcher.get_by_role("link", name="Wine", exact=True).click()
        wine = page.get_by_role("article", name="Hillside pinot noir")
        wine.get_by_text("Follow the sale", exact=True).click()
        expect(wine.get_by_text("A mapped Xero invoice line", exact=False)).to_contain_text("588 bottles")
        expect(page.get_by_role("heading", name="Southern pale ale")).to_be_hidden()

        page.go_back()
        expect(page.get_by_role("heading", name="Southern pale ale")).to_be_visible()
    finally:
        context.close()


@pytest.mark.parametrize("filename", ["index.html", "glass.html"])
def test_scene_tracks_a_pointer_and_respects_reduced_motion(browser, filename):
    page = browser.new_page(viewport={"width": 1440, "height": 900}, reduced_motion="no-preference")
    try:
        page.goto((CONCEPTS / filename).as_uri())
        image = page.get_by_role("img", name="Daylight crosses", exact=False)
        image.hover()
        scene = page.locator(".panorama")
        expect(scene).to_have_attribute("data-tracking", "")
        page.emulate_media(reduced_motion="reduce")
        expect(scene).not_to_have_attribute("data-tracking", "")
        expect(image).to_have_css("transform", "none")
        page.get_by_role("link", name="Explore the wine example").click()
        expect(page.get_by_role("heading", name="Hillside pinot noir")).to_be_visible()
    finally:
        page.close()


@pytest.mark.parametrize("filename", ["index.html", "glass.html"])
def test_registration_uses_existing_form_and_allows_retry(browser, filename):
    page = browser.new_page()
    requests = []

    def handle_submission(route):
        requests.append(route.request.post_data_json)
        accepted = len(requests) == 2
        route.fulfill(status=200, json={"success": str(accepted).lower()})

    page.route("https://formsubmit.co/ajax/johnny@whistlebird.co.nz", handle_submission)
    try:
        page.goto((CONCEPTS / filename).as_uri())
        page.get_by_role("link", name="Get in touch").click()
        form = page.get_by_role("form", name="Register your interest in Biz-e")
        values = {
            "Name (required)": "Test Producer",
            "Work email (required)": "producer@example.invalid",
            "Company": "Sample Drinks Ltd",
            "Role": "Producer",
            "Industry": "Wine",
            "Current tools used": "Spreadsheet",
        }
        for label, value in values.items():
            form.get_by_label(label).fill(value)

        button = form.get_by_role("button", name="Register interest")
        button.click()
        expect(form.get_by_role("status")).to_contain_text("Please try again")
        expect(form.get_by_label("Company")).to_have_value(values["Company"])

        button.click()
        expect(form.get_by_role("status")).to_contain_text("Thanks for registering")
        expect(form.get_by_label("Work email (required)")).to_have_value("")
        expected = dict(
            zip(("name", "email", "company", "role", "industry", "tools_used"), values.values(), strict=True)
        )
        expected["_subject"] = "New biz-e early access registration"
        assert requests == [expected, expected]
    finally:
        page.close()
