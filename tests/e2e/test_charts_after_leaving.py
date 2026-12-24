"""A chart never draws once its page has gone: following an in-app link keeps the old page's code running.

The customer and Sales analytics pages found their canvas by its id in the whole document. Leaving before the
figures arrived threw on the customer page, and where the next page had the same canvas it drew the old page's
figures on it.
"""

import json
from uuid import UUID, uuid4

import pytest

from app.core.db import db_session
from app.features.crm.models.xero_contact import XeroContact
from tests.e2e.conftest import assert_clean_page, attach_probe, login_through_ui
from tests.e2e.test_boosted_navigation import _BOOSTED_CLICK_JS, _boost

pytestmark = pytest.mark.e2e

_RECORD_DRAWING_JS = """() => {
  window.__drawn = [];
  const fillText = CanvasRenderingContext2D.prototype.fillText;
  CanvasRenderingContext2D.prototype.fillText = function (text, ...rest) {
    window.__drawn.push(String(text));
    return fillText.call(this, text, ...rest);
  };
}"""


@pytest.fixture
def sales_page(browser, app_url, fresh_user):
    user = fresh_user()
    db = db_session()
    customers = [
        XeroContact(org_id=UUID(user["org_id"]), xero_contact_id=f"c-{uuid4()}", name=name, is_customer=True)
        for name in ("Harbour Bar", "Hillside Store")
    ]
    db.add_all(customers)
    db.commit()
    context = browser.new_context(base_url=app_url, ignore_https_errors=True, bypass_csp=True)  # as logged_in_page
    page = context.new_page()
    attach_probe(page)
    try:
        login_through_ui(page, user["email"], user["password"])
        page.evaluate(_RECORD_DRAWING_JS)
        page.evaluate("window.__sameWindow = true")
        yield page, [str(customer.id) for customer in customers]
        assert page.evaluate("window.__sameWindow") is True, "a full load would hide the fault"
        assert_clean_page(page)
    finally:
        context.close()


def _figures(product):
    return {
        "monthly_sales": [{"month": "2026-11", "total": 120}],
        "top_products": [{"description": product, "total_revenue": 120}],
        "total_revenue": 120,
        "total_invoices": 1,
    }


def _follow(page, path) -> None:
    """An in-app link, without waiting for the page's own requests: here some are held back."""
    page.evaluate(_BOOSTED_CLICK_JS, path)
    page.wait_for_function("window.__boostSettled === true", timeout=15_000)


def _wait_until(page, ready) -> None:
    for _ in range(100):
        if ready():
            return
        page.wait_for_timeout(100)
    raise AssertionError("still waiting after 10 s")


def _drawn(page) -> list[str]:
    return page.evaluate("window.__drawn")


@pytest.mark.parametrize("next_page", ["customers", "another customer"])
def test_a_customer_page_left_before_its_figures_arrive_draws_nothing(sales_page, next_page):
    page, (first, second) = sales_page
    held = []
    page.route(f"**/api/crm/customers/{first}/analytics*", lambda route: held.append(route))
    page.route(f"**/api/crm/customers/{second}/analytics*", lambda route: route.fulfill(json=_figures("Hillside-rum")))
    _follow(page, f"/crm/customers/{first}")
    _wait_until(page, lambda: len(held) >= 2)
    _follow(page, "/crm/customers" if next_page == "customers" else f"/crm/customers/{second}")
    page.locator("#crmCustomerProductChart").wait_for(
        state="detached" if next_page == "customers" else "visible", timeout=15_000
    )
    if next_page != "customers":
        _wait_until(page, lambda: "Hillside-rum" in _drawn(page))
    for route in held:
        route.fulfill(json=_figures("Harbour-gin"))
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(500)
    assert "Harbour-gin" not in _drawn(page)


def test_a_customer_page_you_stay_on_still_draws_its_figures(sales_page):
    page, (first, _second) = sales_page
    page.route(f"**/api/crm/customers/{first}/analytics*", lambda route: route.fulfill(json=_figures("Harbour-gin")))
    _boost(page, f"/crm/customers/{first}")
    assert "Harbour-gin" in _drawn(page)


def test_sales_analytics_you_have_left_does_not_redraw(sales_page):
    """Each visit listened for the window resizing for good, and drew its own figures on the next visit's chart."""
    page, _customers = sales_page
    month = {"value": "2025-01"}
    page.route(
        "**/api/crm/analytics/monthly-sales*",
        lambda route: route.fulfill(
            content_type="application/json",
            body=json.dumps({"monthly_sales": [{"month": month["value"], "total": "120.00", "invoice_count": 1}]}),
        ),
    )
    _boost(page, "/crm/analytics")
    first_visit = set(_drawn(page))
    _boost(page, "/crm/customers")
    month["value"] = "2026-06"
    _boost(page, "/crm/analytics")
    page.evaluate("window.__drawn = []")
    page.evaluate("window.dispatchEvent(new Event('resize'))")
    once = _drawn(page)
    assert any("26" in text for text in once), once  # this visit's chart still follows the window
    assert not [text for text in once if "25" in text and text in first_visit], once

    _boost(page, "/crm/customers")
    page.evaluate("window.__drawn = []")
    page.evaluate("window.dispatchEvent(new Event('resize'))")
    assert _drawn(page) == []
