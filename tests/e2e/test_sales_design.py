"""The chosen Sales board preserves dashboard behavior and aligns its paired cards."""

import json
import re
from datetime import date, timedelta
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest
from playwright.sync_api import expect

from tests.e2e.test_workspace_overviews import _capture, _page
from tests.e2e.test_workspace_overviews import workspace_user as _workspace_user
from tests.test_crm_contact_sync import _connect

workspace_user = _workspace_user

pytestmark = pytest.mark.e2e

OVERVIEW = {
    "current_month_revenue": 12450,
    "current_month_invoice_count": 6,
    "outstanding_receivables": 3250,
    "outstanding_invoice_count": 2,
    "top_products": [],
    "top_customers": [],
    "overview_tasks": [
        {
            "id": "task-one",
            "title": "Confirm Regional Wines order",
            "status": "pending",
            "priority": "high",
            "due_date": "2026-10-14",
        },
    ],
}
MONTHLY = {"monthly_sales": [{"month": "2026-08", "total": 10000}, {"month": "2026-09", "total": 12450}]}


def _data(page):
    page.route("**/api/crm/overview", lambda route: route.fulfill(json=OVERVIEW))
    page.route("**/api/crm/analytics/monthly-sales*", lambda route: route.fulfill(json=MONTHLY))


def _ready(page):
    page.goto("/crm")
    expect(page.get_by_role("heading", name="Sales Trend", exact=True)).to_be_visible()


@pytest.mark.parametrize("xero_connected", [True, False], ids=["xero", "no-xero"])
@pytest.mark.parametrize("width", [390, 1440])
def test_analytics_product_card_uses_shared_sections_and_custom_top_filter(
    browser, app_url, workspace_user, db, width, xero_connected
):
    if xero_connected:
        _connect(db, UUID(workspace_user["org_id"]))
    context, page = _page(browser, app_url, workspace_user, width)
    customers = [
        {
            "contact_id": str(index),
            "contact_name": f"Store {index:02d}",
            "total_units": 20 - index,
            "line_revenue": (20 - index) * 40,
            "products": [{"product_name": "Gin", "units": 20 - index, "line_revenue": (20 - index) * 40}],
        }
        for index in range(14)
    ]
    product_sales = {
        "customers": customers,
        "products": [
            {
                "product_name": "Gin",
                "total_units": 20,
                "line_revenue": 800,
                "customers": [{"contact_id": "0", "contact_name": "Store 00", "units": 20, "line_revenue": 800}],
            }
        ],
        "revenue": {"without_customer": {"total": "15.15", "currency": "AUD"}},
        "unmapped_xero_items": 1,
        "unmapped_line_revenue": 15,
        "unmapped": [
            {"contact_name": "Unknown store", "description": "Unknown item", "xero_quantity": 1, "line_revenue": 15}
        ],
    }
    try:
        page.route("**/api/crm/analytics/product-sales-by-store*", lambda route: route.fulfill(json=product_sales))
        page.goto("/crm/analytics")
        page.wait_for_function(
            "() => { if (!window.Alpine || !document.querySelector('.sales-analytics')) return false; "
            "const data = Alpine.$data(document.querySelector('.sales-analytics')); "
            "return !data.loadingSales && !data.loadingBreakdown && !data.loadingChurn && "
            "!data.loadingContact && !data.loadingProductSales; }"
        )
        card = page.get_by_role("region", name="Products by customer and store")
        expect(card.locator(".sales-customer-note")).to_contain_text("A$15.15")
        expect(card.locator(".sales-customer-note")).to_contain_text("(this period)")
        rows = card.get_by_role("region", name="Top customers by units")
        expect(card.locator(".sales-analytics__product-filters")).to_be_visible()
        expect(card.locator(".sales-analytics__product-section")).to_have_count(2)
        # Without Xero the page never names it (SALES-NX-INVOICE-UI, AC11).
        groups = "1 Xero item groups need mapping" if xero_connected else "1 item groups need mapping"
        expect(card.locator(".sales-analytics__mapping-notice")).to_contain_text(groups)
        expect(card.locator("#analytics-unmapped-sales")).to_be_hidden()
        card.get_by_role("button", name="View details").click()
        expect(card.locator("#analytics-unmapped-sales")).to_contain_text("Unknown item")
        card.get_by_role("button", name="Hide details").click()
        expect(card.locator("#analytics-unmapped-sales")).to_be_hidden()
        assert card.locator("tbody a").count() == 0
        assert rows.locator("tbody tr").first.evaluate(
            "row => getComputedStyle(row).backgroundColor === getComputedStyle(row.closest('.workspace-card')).backgroundColor"
        )
        if width == 390:
            assert all(
                fits
                for fits in card.locator(
                    ".sales-analytics__product-section .sales-analytics__product-table-wrap"
                ).evaluate_all("wraps => wraps.map(wrap => wrap.scrollWidth <= wrap.clientWidth + 1)")
            )
        expect(rows.locator("tbody tr")).to_have_count(10)
        expect(rows.locator("summary").first).to_have_text("1 product")
        expect(rows.locator("summary").first).to_be_visible()
        rows.get_by_role("button", name="Top 10").click()
        dialog = page.get_by_role("dialog", name="Select Top N")
        dialog.get_by_label("Number of customers / stores to display").fill("3")
        dialog.get_by_role("button", name="Apply").click()
        expect(rows.locator("tbody tr")).to_have_count(3)
        rows.get_by_role("button", name="Top 3").click()
        dialog.get_by_role("button", name="Show all").click()
        expect(dialog).to_be_hidden()
        expect(rows.locator("tbody tr")).to_have_count(14)
        expect(rows.get_by_role("button", name="Top All")).to_be_visible()
        search = card.get_by_role("searchbox", name="Search customers / stores")
        search.fill("Store 13")
        expect(search).to_have_value("Store 13")
        assert (
            page.evaluate("Alpine.$data(document.querySelector('.sales-analytics')).productCustomerSearch")
            == "Store 13"
        )
        expect(rows.locator("tbody tr")).to_have_count(1)
        page.reload()
        expect(rows.locator("tbody tr")).to_have_count(14)
        expect(rows.get_by_role("button", name="Top All")).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
        _capture(page, "sales-analytics-product-card", width)
    finally:
        context.close()


@pytest.mark.parametrize("width", [390, 1024, 1440, 1920])
def test_board_preserves_regions_and_header_without_overflow(browser, app_url, workspace_user, width):
    context, page = _page(browser, app_url, workspace_user, width)
    try:
        _data(page)
        _ready(page)
        expect(page.get_by_role("heading", level=1)).to_have_text("Sales")
        title = page.get_by_role("heading", level=1).bounding_box()
        tabs = page.get_by_role("navigation", name="Sales sections", exact=True).bounding_box()
        glance = page.get_by_role("region", name="At a glance", exact=True).bounding_box()
        assert title["y"] < tabs["y"] < glance["y"]
        expect(page.get_by_role("link", name="New task", exact=True).first).to_be_visible()
        expect(page.get_by_role("button", name="Add widget", exact=True)).to_be_visible()
        for name in ["Sales Trend", "Task Board", "Top Products", "Top Customers"]:
            expect(page.get_by_role("heading", name=name, exact=True)).to_be_visible()
        if width >= 1280:
            trend = page.locator('[data-widget-type="sales_trend"]').bounding_box()
            tasks = page.locator('[data-widget-type="task_board"]').bounding_box()
            assert glance["y"] + glance["height"] <= trend["y"]
            assert abs(trend["y"] - tasks["y"]) < 2
            assert trend["x"] + trend["width"] <= tasks["x"]
        page.wait_for_timeout(100)
        assert page.locator("#crmOverviewSalesChart").evaluate(
            "canvas => Math.abs(canvas.width / devicePixelRatio - canvas.parentElement.getBoundingClientRect().width) < 2"
        )
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
    finally:
        context.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("quiet", [False, True])
def test_locked_trend_pairs_with_task_board_at_equal_height(browser, app_url, workspace_user, theme, quiet):
    context, page = _page(browser, app_url, workspace_user, 1440)
    try:
        _data(page)
        if quiet:
            page.unroute("**/api/crm/overview")
            page.unroute("**/api/crm/analytics/monthly-sales*")
            page.route("**/api/crm/overview", lambda route: route.fulfill(json={}))
            page.route("**/api/crm/analytics/monthly-sales*", lambda route: route.fulfill(json={"monthly_sales": []}))
        _ready(page)
        page.evaluate("theme => document.documentElement.setAttribute('data-spa-theme', theme)", theme)
        glance = page.get_by_role("region", name="At a glance", exact=True).bounding_box()
        trend = page.locator('[data-widget-type="sales_trend"]').bounding_box()
        tasks = page.locator('[data-widget-type="task_board"]').bounding_box()
        # Figures run across the top; the trend then shares a row with the day's follow-ups.
        assert glance["y"] + glance["height"] <= trend["y"]
        assert abs(glance["width"] - (tasks["x"] + tasks["width"] - trend["x"])) < 2
        assert abs(trend["y"] - tasks["y"]) < 2
        assert abs(trend["height"] - tasks["height"]) < 2
        assert trend["x"] + trend["width"] <= tasks["x"]
        assert tasks["width"] > trend["width"]
        assert tasks["y"] < 700, "follow-ups must start on the first screen"
        page.locator('[data-widget-type="sales_trend"]').get_by_role("button", name="Unlock layout", exact=True).click()
        unlocked = page.locator('[data-widget-type="sales_trend"]').bounding_box()
        # Unlocking ends the pair: the trend takes a full row and the task board drops beneath it.
        below = page.locator('[data-widget-type="task_board"]').bounding_box()
        assert unlocked["width"] > trend["width"]
        assert abs(glance["width"] - unlocked["width"]) < 2
        assert below["y"] >= unlocked["y"] + unlocked["height"]
        assert abs(below["width"] - unlocked["width"]) < 2
    finally:
        context.close()


def test_initial_load_requests_overview_once(browser, app_url, workspace_user):
    context, page = _page(browser, app_url, workspace_user, 1440)
    try:
        _data(page)
        calls = []
        page.on(
            "request", lambda request: calls.append(request.url) if request.url.endswith("/api/crm/overview") else None
        )
        _ready(page)
        page.wait_for_load_state("networkidle")
        assert len(calls) == 1, calls
    finally:
        context.close()


def test_tasks_expand_with_keyboard_and_filter_to_nothing(browser, app_url, workspace_user):
    context, page = _page(browser, app_url, workspace_user, 1440)
    try:
        _data(page)
        _ready(page)
        task = page.get_by_role("button", name="Confirm Regional Wines order", exact=True)
        task.focus()
        task.press("Enter")
        expect(task).to_have_attribute("aria-expanded", "true")
        expect(task.get_by_role("button", name="Open in Tasks", exact=True)).to_be_visible()
        task.press("Space")
        expect(task).to_have_attribute("aria-expanded", "false")
        operator = page.get_by_label("Filter tasks by operator")
        operator_id = operator.locator("option").nth(1).get_attribute("value")
        operator.select_option(operator_id)
        expect(task).to_be_hidden()
        operator.select_option("")
        expect(task).to_be_visible()
    finally:
        context.close()


def test_expanded_task_action_works_with_keyboard(browser, app_url, workspace_user):
    context, page = _page(browser, app_url, workspace_user, 1440)
    try:
        _data(page)
        _ready(page)
        task = page.get_by_role("button", name="Confirm Regional Wines order", exact=True)
        task.press("Enter")
        task.get_by_role("button", name="Open in Tasks", exact=True).press("Enter")
        expect(page).to_have_url(re.compile(r"/crm/tasks(?:\?|$)"))
    finally:
        context.close()


@pytest.mark.parametrize("status", [401, 403, 503])
def test_initial_error_never_looks_like_zero_sales(browser, app_url, workspace_user, status):
    context, page = _page(browser, app_url, workspace_user, 1440)
    try:
        _data(page)
        page.unroute("**/api/crm/overview")
        page.route(
            "**/api/crm/overview", lambda route: route.fulfill(status=status, json={"error": "Sales unavailable"})
        )
        page.goto("/crm")
        expect(page.get_by_role("region", name="Sales unavailable", exact=True)).to_be_visible()
        expect(page.get_by_role("region", name="At a glance", exact=True)).to_be_hidden()
        # One message, not a banner repeating the card beneath it.
        expect(page.locator(".crm-error-banner")).to_be_hidden()
        if status == 503:
            page.unroute("**/api/crm/overview")
            page.route("**/api/crm/overview", lambda route: route.fulfill(json=OVERVIEW))
            page.get_by_role("button", name="Retry", exact=True).click()
            expect(page.get_by_role("region", name="At a glance", exact=True)).to_be_visible()
            expect(page.get_by_role("region", name="Sales unavailable", exact=True)).to_be_hidden()
        else:
            expect(page.get_by_role("button", name="Retry", exact=True)).to_be_hidden()
    finally:
        context.close()


def test_header_add_widget_and_saved_layout_survive_boosted_return(browser, app_url, workspace_user):
    context, page = _page(browser, app_url, workspace_user, 1440)
    try:
        _data(page)
        page.evaluate(
            "localStorage.setItem('crm_overview_widgets_v3', JSON.stringify([{id:'top-customers',kind:'system',size:'full',locked:false}]))"
        )
        _ready(page)
        expect(page.locator(".crm-widget-card h2").first).to_have_text("Top Customers")
        page.get_by_role("button", name="Add widget", exact=True).click()
        expect(page.get_by_role("heading", name="Add Custom Widget", exact=True)).to_be_visible()
        page.get_by_role("button", name="Cancel", exact=True).first.click()
        assert json.loads(page.evaluate("localStorage.getItem('crm_overview_widgets_v3')"))[0]["id"] == "top-customers"
        page.get_by_role("tab", name="Customers", exact=True).click()
        expect(page.get_by_role("tab", name="Customers", exact=True)).to_have_attribute("aria-selected", "true")
        page.get_by_role("tab", name="Overview", exact=True).click()
        expect(page.locator(".crm-widget-card h2").first).to_have_text("Top Customers")
    finally:
        context.close()


def test_saved_order_never_strands_the_figures_at_half_width(browser, app_url, workspace_user):
    """A rearranged layout has no trend to pair with, so the figures must take the whole row."""
    context, page = _page(browser, app_url, workspace_user, 1440)
    try:
        _data(page)
        page.evaluate(
            "localStorage.setItem('crm_overview_widgets_v3', JSON.stringify(["
            "{id:'task-board',kind:'system',size:'full',locked:true},"
            "{id:'sales-trend',kind:'system',size:'full',locked:true}]))"
        )
        _ready(page)
        glance = page.get_by_role("region", name="At a glance", exact=True).bounding_box()
        tasks = page.locator('[data-widget-type="task_board"]').bounding_box()
        trend = page.locator('[data-widget-type="sales_trend"]').bounding_box()
        assert abs(glance["width"] - tasks["width"]) < 2
        assert abs(trend["width"] - tasks["width"]) < 2
        assert glance["y"] + glance["height"] <= tasks["y"] < trend["y"]
    finally:
        context.close()


def test_board_pairs_on_content_width_not_window_width(browser, app_url, workspace_user):
    """At 1280 a narrow container must still stack the widgets."""
    context, page = _page(browser, app_url, workspace_user, 1280)
    try:
        _data(page)
        _ready(page)
        page.locator(".sales-overview").evaluate("el => el.style.maxWidth = '1040px'")
        board = page.locator(".sales-board").bounding_box()
        assert board["width"] < 1100
        glance = page.get_by_role("region", name="At a glance", exact=True).bounding_box()
        trend = page.locator('[data-widget-type="sales_trend"]').bounding_box()
        assert trend["y"] >= glance["y"] + glance["height"]
        assert abs(glance["width"] - trend["width"]) < 2
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
    finally:
        context.close()


@pytest.mark.parametrize(
    ("offset", "label", "overdue"),
    [(-2, "2 days overdue", True), (-1, "1 day overdue", True), (0, "Due today", False), (3, "Due in 3 days", False)],
)
def test_task_due_date_reads_as_words(browser, app_url, workspace_user, offset, label, overdue):
    context, page = _page(browser, app_url, workspace_user, 1440)
    try:
        _data(page)
        due = (date.today() + timedelta(days=offset)).isoformat()
        task = {**OVERVIEW["overview_tasks"][0], "due_date": due}
        page.unroute("**/api/crm/overview")
        page.route("**/api/crm/overview", lambda route: route.fulfill(json={**OVERVIEW, "overview_tasks": [task]}))
        _ready(page)
        chip = page.locator(".sales-task .sales-task-due")
        expect(chip).to_have_text(label)
        expect(chip).to_have_attribute("title", due)
        assert ("sales-task-due--overdue" in chip.get_attribute("class")) is overdue
    finally:
        context.close()


def test_primary_action_starts_a_new_task(browser, app_url, workspace_user):
    """The primary creates something; the Tasks tab beside it is already the way to the list."""
    context, page = _page(browser, app_url, workspace_user, 1440)
    try:
        _data(page)
        _ready(page)
        expect(page.get_by_role("link", name="Open tasks", exact=True)).to_have_count(0)
        page.locator(".sales-header-actions").get_by_role("link", name="New task", exact=True).click()
        expect(page).to_have_url(re.compile(r"/crm/tasks\?new=1$"))
        expect(page.locator(".crm-task-sheet__title")).to_have_text("New task")
        expect(page.locator(".crm-task-sheet__title")).to_be_visible()
    finally:
        context.close()


def test_empty_board_offers_a_next_step_and_filtered_board_does_not(browser, app_url, workspace_user):
    context, page = _page(browser, app_url, workspace_user, 1440)
    try:
        _data(page)
        page.unroute("**/api/crm/overview")
        page.route("**/api/crm/overview", lambda route: route.fulfill(json={**OVERVIEW, "overview_tasks": []}))
        _ready(page)
        board = page.locator('[data-widget-type="task_board"]')
        expect(board.get_by_text("You’re up to date with your follow-ups.", exact=True)).to_be_visible()
        expect(board.get_by_role("link", name="New task", exact=True)).to_have_attribute("href", "/crm/tasks?new=1")
        expect(board.get_by_text("No tasks", exact=True).first).to_be_hidden()
        expect(page.get_by_label("Filter tasks by operator")).to_be_hidden()
        page.unroute("**/api/crm/overview")
        page.route("**/api/crm/overview", lambda route: route.fulfill(json=OVERVIEW))
        page.reload()
        expect(page.get_by_role("heading", name="Sales Trend", exact=True)).to_be_visible()
        operator = page.get_by_label("Filter tasks by operator")
        operator.select_option(operator.locator("option").nth(1).get_attribute("value"))
        # Filtered to nothing is not an empty board: the lanes and the filter stay so it can be undone.
        expect(board.get_by_text("You’re up to date with your follow-ups.", exact=True)).to_be_hidden()
        expect(board.get_by_text("No tasks", exact=True).first).to_be_visible()
        expect(operator).to_be_visible()
    finally:
        context.close()


def test_row_count_only_appears_when_rows_are_held_back(browser, app_url, workspace_user):
    context, page = _page(browser, app_url, workspace_user, 1440)
    try:
        _data(page)
        customers = [
            {"contact_id": f"c{i}", "name": f"Customer {i}", "invoice_count": 1, "revenue": 100 - i} for i in range(12)
        ]
        page.unroute("**/api/crm/overview")
        page.route("**/api/crm/overview", lambda route: route.fulfill(json={**OVERVIEW, "top_customers": customers}))
        _ready(page)
        expect(page.locator('[data-widget-type="top_products"]').get_by_text("Showing", exact=False)).to_be_hidden()
        expect(page.locator('[data-widget-type="top_customers"]')).to_contain_text("Showing 10 of 12")
    finally:
        context.close()


def test_analytics_period_total_adds_decimal_string_months_ex_gst(browser, app_url, workspace_user):
    """Design review X1: monthly-sales money is a Decimal string, ex GST. The page must add the months as
    numbers ("300.00" + "200.00" once read "$NaN") and say the figure is ex GST."""
    context, page = _page(browser, app_url, workspace_user, 1440)
    months = [
        {
            "month": m,
            "total": t,
            "invoiced_inc_gst": g,
            "invoice_count": 1,
            "currency": "NZD",
            "not_converted": 0,
            "ex_gst_unknown": 0,
        }
        for m, t, g in (("2026-09", "200.00", "230.00"), ("2026-10", "300.00", "345.00"))
    ]
    try:
        page.route(
            "**/api/crm/analytics/monthly-sales*",
            lambda route: route.fulfill(json={"monthly_sales": months[::-1]}),
        )
        page.goto("/crm/analytics")
        card = page.get_by_role("region", name="Monthly sales")
        expect(card.locator(".sales-analytics__total strong")).to_have_text("$500")
        expect(card.locator(".workspace-caption").first).to_contain_text("ex GST")
    finally:
        context.close()


def test_rankings_say_they_are_ex_gst_and_count_other_currencies(browser, app_url, workspace_user):
    """DR-A3-CUSTOMER-REVENUE: top customers and products are ex GST in the base currency, so a document in
    another currency is left out of them. Both cards and the Analytics top-customers card say how many."""
    context, page = _page(browser, app_url, workspace_user, 1440)
    try:
        _data(page)
        page.unroute("**/api/crm/overview")
        page.route(
            "**/api/crm/overview",
            lambda route: route.fulfill(json={**OVERVIEW, "ranking_revenue": {"currency": "NZD", "not_converted": 2}}),
        )
        _ready(page)
        for widget in ("top_customers", "top_products"):
            card = page.locator(f'[data-widget-type="{widget}"]')
            expect(card).to_contain_text("ex GST")
            expect(card).to_contain_text("2 documents in another currency not included")

        page.route(
            "**/api/crm/analytics/customer-breakdown*",
            lambda route: route.fulfill(
                json={
                    "customers": [
                        {"contact_id": "c1", "contact_name": "Corner Store", "total": 100, "invoice_count": 1}
                    ],
                    "revenue": {"currency": "NZD", "not_converted": 1},
                }
            ),
        )
        page.goto("/crm/analytics")
        top = page.locator("section", has=page.locator("#analytics-top-title"))
        expect(top).to_contain_text("By invoice revenue, ex GST, credit notes taken off.")
        expect(top).to_contain_text("1 document in another currency not included.")
    finally:
        context.close()


@pytest.mark.parametrize("width", [375, 1440])
def test_revenue_without_customer_is_outside_the_rankings(browser, app_url, workspace_user, width):
    import os
    from pathlib import Path

    context, page = _page(browser, app_url, workspace_user, width)
    folder = os.environ.get("UI_SCREENSHOT_DIR")

    def capture(card, name):
        if folder:
            Path(folder).mkdir(parents=True, exist_ok=True)
            page.wait_for_load_state("networkidle")
            card.screenshot(path=str(Path(folder) / f"sales-{name}-{width}.png"))

    customers = [
        {"contact_id": "c1", "contact_name": "Harbour Wines", "total": 3450, "invoice_count": 7},
        {"contact_id": "c2", "contact_name": "Corner Store", "total": 1920, "invoice_count": 4},
    ]
    revenue = {"currency": "NZD", "without_customer": {"total": "235.40", "currency": "NZD", "invoice_count": 2}}
    try:
        page.route(
            "**/api/crm/overview",
            lambda route: route.fulfill(
                json={
                    **OVERVIEW,
                    "top_customers": customers,
                    "authorised_customer_count": 2,
                    "ranking_revenue": revenue,
                }
            ),
        )
        page.route("**/api/crm/analytics/monthly-sales*", lambda route: route.fulfill(json=MONTHLY))
        page.route(
            "**/api/crm/analytics/customer-breakdown*",
            lambda route: route.fulfill(json={"customers": customers, "revenue": revenue}),
        )
        page.route(
            "**/api/crm/analytics/rankings*",
            lambda route: route.fulfill(
                json={"rankings": customers, "revenue": {"currency": "NZD", "without_customer": {"total": "-25.30"}}}
            ),
        )
        page.add_init_script("""localStorage.setItem('crm_overview_widgets_v3', JSON.stringify([{
          id: 'recent', title: 'Recent customers', kind: 'custom', size: 'half',
          config: {entity: 'customers', periodN: 2, periodUnit: 'months'}
        }]))""")
        _ready(page)
        top = page.locator('[data-widget-type="top_customers"]')
        custom = page.locator('[data-widget-type="custom"]')
        expect(top).to_contain_text("Harbour Wines")
        expect(custom).to_contain_text("Harbour Wines")
        capture(top, "overview")
        capture(custom, "period")
        overview_text = top.inner_text()
        custom_text = custom.inner_text()
        expect(page.locator('[data-widget-type="top_products"]')).not_to_contain_text("235.40")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
        page.goto("/crm/analytics")
        breakdown = page.locator('[aria-labelledby="analytics-top-title"]')
        expect(breakdown).to_contain_text("Harbour Wines")
        capture(breakdown, "breakdown")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
        assert "$235.40" in overview_text and "no matching customer" in overview_text
        assert "(all time)" in overview_text
        assert "(this period)" in custom_text and "net credits" in custom_text
        expect(breakdown).to_contain_text("(all time)")
        assert "-$25.30" in custom_text and "$235.40" not in custom_text
        expect(breakdown).to_contain_text("$235.40")
        expect(breakdown).to_contain_text("no matching customer")
        expect(breakdown.locator("tbody tr")).to_have_count(2)
        if width == 375:
            page.route(
                "**/api/crm/analytics/customer-breakdown*",
                lambda route: route.fulfill(json={"customers": [], "revenue": revenue}),
            )
            page.reload()
            expect(breakdown).to_contain_text("No sales matched to customers yet.")
            expect(breakdown).to_contain_text("$235.40")
    finally:
        context.close()


def test_unmatched_revenue_respects_masking_and_preview_selection(browser, app_url, workspace_user):
    context, page = _page(browser, app_url, workspace_user, 1440)
    try:
        page.route(
            "**/api/crm/traceability-config", lambda route: route.fulfill(json={"obfuscate_sales_figures": True})
        )
        page.route(
            "**/api/crm/overview",
            lambda route: route.fulfill(json={**OVERVIEW, "ranking_revenue": {"without_customer": {"total": "0.00"}}}),
        )

        def fulfill_rankings(route):
            query = parse_qs(urlsplit(route.request.url).query)
            rankings = (
                [{"description": "Gin"}] if query.get("entity") == ["products"] else [{"contact_name": "Harbour Wines"}]
            )
            route.fulfill(json={"rankings": rankings, "revenue": {"without_customer": {"total": "25.30"}}})

        page.route("**/api/crm/analytics/rankings*", fulfill_rankings)
        _ready(page)
        expect(page.locator('[data-widget-type="top_customers"] .sales-customer-note')).not_to_be_visible()
        page.get_by_role("button", name="Add widget", exact=True).click()
        preview = page.get_by_role("button", name="Preview", exact=True)
        preview.click()
        panel = page.locator(".crm-lane-sheet", has=preview)
        note = panel.locator(".sales-customer-note")
        expect(note).to_be_visible()
        expect(panel.locator("tbody")).to_contain_text("Harbour Wines")
        expect(note).to_contain_text("*****")
        expect(note).not_to_contain_text("25.30")
        panel.locator("select").first.select_option("products")
        expect(note).not_to_be_visible()
        preview.click()
        expect(panel.locator("tbody")).to_contain_text("Gin")
        expect(note).not_to_be_visible()
    finally:
        context.close()


def test_unmatched_revenue_uses_last_selected_period(browser, app_url, workspace_user):
    context, page = _page(browser, app_url, workspace_user, 1440)
    try:
        excluded = {"total": "0.00", "not_converted": 1, "ex_gst_unknown": 1}
        page.route(
            "**/api/crm/overview",
            lambda route: route.fulfill(json={**OVERVIEW, "ranking_revenue": {"without_customer": excluded}}),
        )
        pending = []
        page.route("**/api/crm/analytics/rankings*", lambda route: pending.append(route))
        _ready(page)
        expect(page.locator('[data-widget-type="top_customers"] .sales-customer-note')).to_contain_text(
            "2 documents omitted"
        )
        page.get_by_role("button", name="Add widget", exact=True).click()
        preview = page.get_by_role("button", name="Preview", exact=True)
        panel = page.locator(".crm-lane-sheet", has=preview)
        panel.get_by_placeholder("e.g. Top 5 stockists this month").fill("Recent sales")
        with page.expect_request("**/analytics/rankings*"):
            preview.click()
        panel.get_by_placeholder("Time amount").fill("2")
        with page.expect_request("**/analytics/rankings*"):
            preview.click()

        def response(amount):
            return {"rankings": [], "revenue": {"without_customer": {"total": amount}}}

        pending[1].fulfill(json=response("22.00"))
        note = panel.locator(".sales-customer-note")
        expect(note).to_contain_text("$22.00")
        pending[0].fulfill(json=response("66.00"))
        page.wait_for_load_state("networkidle")
        expect(note).to_contain_text("$22.00")
        panel.get_by_placeholder("Time amount").fill("3")
        page.route("**/api/crm/analytics/rankings*", lambda route: route.fulfill(json=response("33.00")))
        panel.get_by_role("button", name="Add Widget", exact=True).click()
        expect(page.locator('[data-widget-type="custom"] .sales-customer-note')).to_contain_text("$33.00")
    finally:
        context.close()


@pytest.mark.parametrize("trigger", [".sales-kpi", "widget"])
def test_phone_sheets_reach_the_bottom(browser, app_url, workspace_user, trigger):
    context, page = _page(browser, app_url, workspace_user, 390)
    try:
        _data(page)
        _ready(page)
        if trigger == ".sales-kpi":
            page.locator(trigger).first.click()
        else:
            page.get_by_role("button", name="Add widget", exact=True).click()
        sheet = page.get_by_role("dialog")
        expect(sheet).to_be_visible()
        page.wait_for_function(
            """() => [...document.querySelectorAll('[role=dialog]')].some(el => {
                const r = el.getBoundingClientRect()
                return r.width >= innerWidth - 2 && Math.abs(r.bottom - innerHeight) <= 1
            })""",
            timeout=3000,
        )
    finally:
        context.close()
