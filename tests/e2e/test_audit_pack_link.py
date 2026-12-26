"""AUDIT-CONNECT in a real browser: check a copy, share it, open it as the auditor, cancel it."""

import re

import pytest
from playwright.sync_api import expect

from app.core.db.models.user import UserRole
from tests.e2e.conftest import csrf_headers, login_through_ui, org_features

PAGE = "/compliant/nz-alcohol/food-safety"


@pytest.fixture
def producer(browser, app_url, fresh_user):
    user = fresh_user(UserRole.ADMIN)
    with org_features(user["org_id"], "compliant"):
        context = browser.new_context(
            base_url=app_url, ignore_https_errors=True, viewport={"width": 1280, "height": 800}
        )
        page = context.new_page()
        login_through_ui(page, user["email"], user["password"])
        answer = page.request.put(
            "/api/compliant/profile",
            data={"enabled": True, "settings": {"food_control_programme": "np3"}},
            headers=csrf_headers(page),
        )
        assert answer.ok, answer.text()
        yield page
        context.close()


def _make_link(page, days="30"):
    page.goto(PAGE)
    page.get_by_role("button", name="Share with auditor").click()
    sheet = page.get_by_role("dialog", name="Share with your auditor")
    sheet.get_by_role("button", name="Make a copy to check").click()
    tick = sheet.get_by_role("checkbox", name=re.compile("I've checked the pack"))
    expect(tick).to_be_disabled(timeout=30_000)
    create = sheet.get_by_role("button", name="Create the link")
    expect(create).to_be_disabled()

    with page.context.expect_page() as opened:
        sheet.get_by_role("link", name="See the auditor's page").click()
    preview = opened.value
    expect(preview.get_by_text("Nothing is shared yet")).to_be_visible()
    expect(preview.get_by_role("link", name="Open the pack")).to_be_visible()
    seen = preview.get_by_role("heading", level=1).inner_text()
    preview.close()

    href = sheet.get_by_role("link", name="Open the pack").get_attribute("href")
    with page.context.expect_event("response", lambda r: r.url.endswith(href)) as pdf:
        sheet.get_by_role("link", name="Open the pack").click()
    assert pdf.value.status == 200
    sheet.get_by_label("The link works for").select_option(days)
    tick.check()
    create.click()
    url = sheet.get_by_label("Private link")
    expect(url).to_have_value(re.compile(r"/audit-pack#[\w-]{43}$"))
    return sheet, url.input_value(), seen


def test_check_share_open_and_cancel(producer, browser):
    sheet, url, seen = _make_link(producer)
    token = url.split("#")[1]

    auditor_context = browser.new_context(ignore_https_errors=True)
    auditor = auditor_context.new_page()
    addresses, referrers = [], []
    auditor_context.on(
        "request", lambda r: (addresses.append(r.url.split("#")[0]), referrers.append(r.headers.get("referer")))
    )
    auditor.goto(url)
    expect(auditor.get_by_role("heading", level=1)).to_have_text(seen)  # what the producer was shown
    with auditor.expect_download() as saved:
        auditor.get_by_role("button", name="Download").click()
    assert saved.value.suggested_filename == "food-safety-evidence-pack.pdf"
    assert not [a for a in addresses if token in a]
    assert not any(referrers)
    assert {a.split("/", 3)[3].split("/")[0] for a in addresses} == {"audit-pack"}  # no analytics, nothing else
    assert auditor_context.cookies() == []

    producer.keyboard.press("Escape")
    producer.get_by_role("button", name="Share with auditor").click()
    assert token not in producer.content()
    expect(sheet.get_by_text("Opened once")).to_be_visible()
    sheet.get_by_role("button", name=re.compile("^Cancel link")).click()
    expect(sheet.get_by_text("Cancelled", exact=True)).to_be_visible()

    auditor.reload()
    expect(auditor.get_by_role("heading", name="This link doesn't work")).to_be_visible()
    expect(auditor.get_by_role("button", name="Open the pack")).to_have_count(0)
    auditor_context.close()


@pytest.mark.parametrize("size", [(390, 844), (1280, 800), (1440, 900)])
def test_the_sheet_rests_on_the_bottom_edge(producer, size):
    producer.set_viewport_size({"width": size[0], "height": size[1]})
    producer.goto(PAGE)
    producer.get_by_role("button", name="Share with auditor").click()
    box = producer.get_by_role("dialog", name="Share with your auditor").bounding_box()
    assert abs(box["y"] + box["height"] - size[1]) <= 1
    assert box["x"] >= 0 and box["x"] + box["width"] <= size[0]
