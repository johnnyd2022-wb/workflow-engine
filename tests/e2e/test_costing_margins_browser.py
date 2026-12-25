"""Margins report behaviour in a real browser with a controlled report response."""

from __future__ import annotations

import pytest
from playwright.sync_api import expect

from app.core.db.models.user import UserRole
from tests.e2e.conftest import login_through_ui

pytestmark = pytest.mark.e2e

PAGE = "/core/costing/margins"


@pytest.fixture
def margins_user(fresh_user, page, db):
    user = fresh_user(UserRole.ADMIN)
    from app.core.db.repositories.feature_subscription_repo import FeatureSubscriptionRepository

    FeatureSubscriptionRepository(db).grant(user["org_id"], "costing")
    db.commit()
    login_through_ui(page, user["email"], user["password"])
    return user


def _report():
    return {
        "from": "2026-01",
        "to": "2026-02",
        "currency": "AUD",
        "as_of": "2026-11-18T21:00:00+00:00",
        "valuation_basis": "live",
        "sales_date_basis": "document_date",
        "rows": [
            {
                "product": "Limoncello",
                "source_output_id": "7bc393c1-8fa2-5f47-ae5d-8ee87e2542e6",
                "month": "2026-01",
                "units": 4,
                "revenue": 100,
                "cost": 30,
                "duty_tracked": True,
                "duty": 12,
                "margin": 58,
                "margin_percent": 58,
                "average_cost_per_unit": 7.5,
                "cost_status": "estimated",
                "lines": [
                    {
                        "reference": "INV-0101",
                        "sold_on": "2026-01-14",
                        "units": "4",
                        "revenue": "100.00",
                        "unbatched_units": "1",
                        "unbatched_status": "unknown",
                        "batches": [
                            {
                                "name": "Limoncello",
                                "batch": "L-07",
                                "units": "2",
                                "unit_cost": "7.50",
                                "status": "actual",
                            },
                            {
                                "name": "Limoncello",
                                "batch": "L-08",
                                "units": "1",
                                "unit_cost": "8.00",
                                "status": "estimated",
                            },
                            {
                                "name": "Limoncello",
                                "batch": "L-09",
                                "units": "1",
                                "unit_cost": None,
                                "status": "partial",
                            },
                        ],
                    }
                ],
            },
            {
                "product": "Limoncello",
                "source_output_id": "7bc393c1-8fa2-5f47-ae5d-8ee87e2542e6",
                "month": "2026-02",
                "units": 3,
                "revenue": 80,
                "cost": 24,
                "duty_tracked": True,
                "duty": None,
                "margin": None,
                "margin_percent": None,
                "average_cost_per_unit": 8,
                "cost_status": "actual",
                "lines": [],
            },
        ],
    }


def test_margins_currency_completeness_reload_accordion_and_boosted_return(margins_user, page, app_url):
    responses = []

    def margins_response(route):
        responses.append(route.request.url)
        if "from=2026-03" in route.request.url:
            route.fulfill(status=503, json={"error": "Report unavailable"})
        else:
            route.fulfill(json=_report())

    page.route("**/api/core/costing/margins**", margins_response)
    page.goto(app_url + PAGE)
    root = page.locator("[data-margins-root][aria-busy='false']")
    root.wait_for()
    assert "from=2026-01" in page.url and "to=2026-02" in page.url, "the range shown is in the address"

    expect(page.locator("[data-margins-summary]")).to_contain_text("A$180.00")
    expect(page.locator("[data-margins-summary]")).to_contain_text("Complete for 1 of 2 months")
    # February's duty and margin are unknown: January's stand, counted as 1 of 2 months.
    note = page.locator("[data-margins-note]")
    expect(note).to_contain_text("19 Nov 2026")
    expect(note).to_contain_text("Late prices can change past margins")
    expect(note).to_contain_text("Sales and credits use their document dates")
    expect(page.locator("[data-margins-summary]")).to_contain_text("A$12.00")
    expect(page.locator("[data-margins-summary]")).to_contain_text("A$58.00")
    expect(page.locator("[data-margins-list]")).to_contain_text("Margin A$58.00 · complete for 1 of 2 months")

    product = page.get_by_role("button", name="Limoncello")
    product.focus()
    page.keyboard.press("Enter")
    expect(product).to_have_attribute("aria-expanded", "true")
    month = page.get_by_role("button", name="Jan 2026")
    month.focus()
    page.keyboard.press("Space")
    expect(month).to_have_attribute("aria-expanded", "true")
    expect(page.locator(".mg-sale-lines")).to_have_count(1)
    sale = page.locator(".mg-sale__batches")
    expect(sale).to_contain_text("Batch L-07: 2 at A$7.50 ·")
    expect(sale).to_contain_text("Batch L-08: 1 at A$8.00 (estimated)")
    expect(sale).to_contain_text("Batch L-09: 1 at cost partly known")
    expect(sale).to_contain_text("1 not matched to a batch — no cost for this product yet")

    page.evaluate("""() => {
      const link = document.createElement('a');
      link.href = '/core/inventory/view';
      link.id = '__margins_boost_probe';
      document.querySelector('#page-content').prepend(link);
      window.htmx.process(link);
      link.click();
    }""")
    page.wait_for_url("**/core/inventory/view")
    page.go_back()
    page.locator("[data-margins-root][aria-busy='false']").wait_for()
    expect(page.locator("[data-margins-summary]")).to_contain_text("A$180.00")

    page.locator("#mg-from").fill("2026-03")
    page.locator("#mg-to").fill("2026-03")
    page.evaluate("""() => {
      const realFetch = window.fetch.bind(window);
      window.fetch = (url, options) => String(url).includes('from=2026-03')
        ? new Promise((resolve) => setTimeout(() => resolve(realFetch(url, options)), 500))
        : realFetch(url, options);
    }""")
    page.get_by_role("button", name="Show").click()
    expect(page.locator("[data-margins-loading]")).to_be_visible()
    expect(page.locator("[data-margins-summary]")).to_be_hidden()
    expect(page.locator("[data-margins-list]")).to_be_empty()
    expect(page.locator("[data-margins-error]")).to_have_text("Report unavailable")
    expect(page.locator("[data-margins-loading]")).to_be_hidden()
    expect(page.locator("[data-margins-summary]")).to_be_hidden()
    expect(page.locator("[data-margins-note]")).to_be_hidden()
    expect(page.locator("[data-margins-list]")).to_be_empty()
    expect(page.locator("[data-margins-empty]")).to_be_hidden()

    assert len(responses) >= 3


def test_a_month_with_any_unknown_figure_is_left_out_of_the_range_total(margins_user, page, app_url):
    """Review r4: two products in January, one with no usable revenue: January's revenue is left out
    of the total entirely (not $100 of it), and the summary says so."""

    def row(product, revenue):
        return {
            "product": product,
            "month": "2026-01",
            "units": 1,
            "revenue": revenue,
            "cost": 10,
            "duty_tracked": False,
            "duty": None,
            "margin": None if revenue is None else 90,
            "margin_percent": None,
            "average_cost_per_unit": 10,
            "cost_status": "actual",
            "lines": [],
        }

    body = {"from": "2026-01", "to": "2026-01", "currency": "NZD", "rows": [row("Gin", 100), row("Limoncello", None)]}
    page.route("**/api/core/costing/margins**", lambda route: route.fulfill(json=body))
    page.goto(app_url + PAGE)
    page.locator("[data-margins-root][aria-busy='false']").wait_for()
    summary = page.locator("[data-margins-summary]")
    expect(summary).to_contain_text("Complete for 0 of 1 months")
    expect(summary).not_to_contain_text("$100.00")


def test_a_slow_report_never_rewrites_the_page_navigated_to(margins_user, page, app_url):
    """Review r4: the default range is written to the address only while Margins is still showing."""
    import time

    def slow(route):
        time.sleep(1.5)
        route.fulfill(json=_report())

    page.route("**/api/core/costing/margins**", slow)
    page.goto(app_url + PAGE)
    page.evaluate("""() => {
      const link = document.createElement('a');
      link.href = '/core/inventory/view';
      document.querySelector('#page-content').prepend(link);
      window.htmx.process(link);
      link.click();
    }""")
    page.wait_for_url("**/core/inventory/view")
    page.wait_for_timeout(2500)
    assert "from=" not in page.url and page.url.endswith("/core/inventory/view")


def test_a_product_named_like_a_built_in_still_reports(margins_user, page, app_url):
    """Review r5: product names are data; "constructor" must not break grouping."""
    row = {
        "product": "constructor",
        "source_output_id": "2eb72e63-84bd-5f75-860a-8b6fdf75e995",
        "month": "2026-01",
        "units": 1,
        "revenue": 10,
        "cost": 4,
        "duty_tracked": False,
        "duty": None,
        "margin": 6,
        "margin_percent": 60,
        "average_cost_per_unit": 4,
        "cost_status": "actual",
        "lines": [],
    }
    body = {
        "from": "2026-01",
        "to": "2026-01",
        "currency": "NZD",
        "rows": [row, dict(row, product="__proto__", source_output_id="247befeb-138a-4218-bfbc-b4e0ed116579")],
    }
    page.route("**/api/core/costing/margins**", lambda route: route.fulfill(json=body))
    page.goto(app_url + PAGE)
    page.locator("[data-margins-root][aria-busy='false']").wait_for()
    expect(page.get_by_role("button", name="constructor")).to_be_visible()
    expect(page.get_by_role("button", name="__proto__")).to_be_visible()


def test_a_products_revenue_says_which_months_it_covers(margins_user, page, app_url):
    """Review r7: $100 in January and unknown February: the product card says 1 of 2 months."""

    def row(month, revenue):
        return {
            "product": "Gin",
            "source_output_id": "50c0a9b0-8a44-5957-9b5e-4479c0226c00",
            "month": month,
            "units": 1,
            "revenue": revenue,
            "cost": 10,
            "duty_tracked": False,
            "duty": None,
            "margin": None if revenue is None else 90,
            "margin_percent": None,
            "average_cost_per_unit": 10,
            "cost_status": "actual",
            "lines": [],
        }

    body = {"from": "2026-01", "to": "2026-02", "currency": "NZD", "rows": [row("2026-01", 100), row("2026-02", None)]}
    page.route("**/api/core/costing/margins**", lambda route: route.fulfill(json=body))
    page.goto(app_url + PAGE)
    page.locator("[data-margins-root][aria-busy='false']").wait_for()
    expect(page.locator("[data-margins-list]")).to_contain_text("Revenue $100.00 · complete for 1 of 2 months")


def test_staff_without_compliance_get_words_not_a_customs_link(fresh_user, page, app_url, db):
    """Review r7: the browser honours data-can-fix-duty: no anchor a Staff user would be refused at."""
    from uuid import UUID, uuid4

    from app.core.db.models.org_role import OrgRole
    from app.core.db.models.user import User
    from app.core.db.repositories.feature_subscription_repo import FeatureSubscriptionRepository

    user = fresh_user(UserRole.MEMBER)
    org_id = UUID(user["org_id"])
    FeatureSubscriptionRepository(db).grant(org_id, "costing")
    FeatureSubscriptionRepository(db).grant(org_id, "crm")
    role = OrgRole(
        id=uuid4(), org_id=org_id, name="Margins only", base_role="member", permissions=["costs.view", "sales.view"]
    )
    db.add(role)
    db.flush()
    db.query(User).filter(User.id == UUID(user["user_id"])).update({"custom_role_id": role.id})
    db.commit()
    try:
        login_through_ui(page, user["email"], user["password"])
        body = _report()
        page.route("**/api/core/costing/margins**", lambda route: route.fulfill(json=body))
        page.goto(app_url + PAGE)
        page.locator("[data-margins-root][aria-busy='false']").wait_for()
        note = page.locator("[data-margins-note]")
        expect(note).to_contain_text("someone who manages compliance can set")
        expect(note.locator("a")).to_have_count(0)
    finally:
        db.rollback()
        db.query(User).filter(User.id == UUID(user["user_id"])).update({"custom_role_id": None})
        db.commit()


def test_margin_rows_without_identity_are_never_grouped_by_display_name(margins_user, page, app_url):
    body = _report()
    for row in body["rows"]:
        row.pop("source_output_id")
    page.route("**/api/core/costing/margins**", lambda route: route.fulfill(json=body))

    page.goto(f"{app_url}{PAGE}")

    expect(page.locator(".mg-product")).to_have_count(2)


def test_units_say_after_credits_only_where_a_credit_took_some_off(margins_user, page, app_url):
    """Margins count 14 sold less 2 credited as 12; every other page says 14, so this one says why."""

    def line(units, credit=False):
        return {"reference": "R", "sold_on": "2026-01-14", "units": units, "revenue": "1.00", "credit_note": credit}

    def row(product, month, units, lines):
        return {
            **_report()["rows"][0],
            "product": product,
            "source_output_id": None,
            "product_mapping_id": product,
            "month": month,
            "units": units,
            "lines": lines,
        }

    rows = [
        row("Dry Gin", "2026-01", 12, [line("14"), line("-2", credit=True)]),
        row("Dry Gin", "2026-02", 3, [line("3")]),
        row("Limoncello", "2026-01", 5, [line("5"), line("0", credit=True)]),
    ]
    page.route("**/api/core/costing/margins**", lambda route: route.fulfill(json={**_report(), "rows": rows}))
    page.goto(app_url + PAGE)
    page.locator("[data-margins-root][aria-busy='false']").wait_for()

    gin = page.get_by_role("button", name="Dry Gin")
    expect(gin).to_contain_text("15 sold after credits")
    lemon = page.get_by_role("button", name="Limoncello")
    expect(lemon).to_contain_text("5 sold")
    expect(lemon).not_to_contain_text("after credits")  # a price-only credit took no units off
    gin.click()
    months = page.locator(".mg-months > tbody > tr:not(.mg-lines)")
    expect(months.nth(0).locator("td").nth(1)).to_have_text("12 after credits")
    expect(months.nth(1).locator("td").nth(1)).to_have_text("3")


def test_a_credit_says_when_goods_came_back_destroyed(margins_user, page, app_url):
    """Their cost stays in the margin, so the credit says why it took no cost off (wb COGS-DESTROYED-RETURNS)."""
    credit = {"reference": "CN-9", "sold_on": "2026-01-20", "units": "-3", "revenue": "-120.00", "credit_note": True}
    row = {
        **_report()["rows"][0],
        "lines": [{**credit, "destroyed_units": "2"}, {**credit, "reference": "CN-10", "destroyed_units": "0"}],
    }
    page.route("**/api/core/costing/margins**", lambda route: route.fulfill(json={**_report(), "rows": [row]}))
    page.goto(app_url + PAGE)
    page.locator("[data-margins-root][aria-busy='false']").wait_for()
    page.locator(".mg-product__head").click()
    page.locator(".mg-month").click()
    sales = page.locator(".mg-sale")
    expect(sales.nth(0)).to_contain_text("2 came back destroyed, so the cost stays in")
    expect(sales.nth(1)).not_to_contain_text("destroyed")
