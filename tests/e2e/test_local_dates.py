"""Dates on a New Zealand morning, when it is still yesterday in UTC (BUG-TASKS-TODAY-A-DAY-LATE).

Each page read "today", or a date it worked out, through ``toISOString()``: the day before. The clock here is
8:30 am on 1 January 2027 in Auckland, so a date taken in UTC lands in the wrong day, month and year.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from uuid import UUID, uuid4

import pytest
from playwright.sync_api import expect

from app.core.db.models.organisation import Organisation
from app.core.db.models.user import UserRole
from tests.e2e.conftest import attach_probe, login_through_ui
from tests.e2e.source_to_sale.conftest import BATCH, PRODUCT, alcohol_scenario  # noqa: F401 -- fixture re-export
from tests.e2e.test_costing_purchases_browser import _org_with_purchases
from tests.factories import grant_multi_site

pytestmark = pytest.mark.e2e

MORNING = datetime(2026, 12, 31, 19, 30, tzinfo=UTC)
YESTERDAY, TODAY = "2026-12-31", "2027-01-01"


def _new_zealand_morning(page):
    page.context.new_cdp_session(page).send("Emulation.setTimezoneOverride", {"timezoneId": "Pacific/Auckland"})
    page.clock.set_fixed_time(MORNING)


@pytest.fixture
def morning(browser, app_url, fresh_user, db):
    """A signed-in Admin on that morning, with the NZ alcohol module on."""
    from app.core.db.repositories.feature_subscription_repo import FeatureSubscriptionRepository
    from app.features.compliant.models import ComplianceProfile

    user = fresh_user(UserRole.ADMIN)
    org_id = UUID(user["org_id"])
    FeatureSubscriptionRepository(db).grant(org_id, "compliant")
    settings = {"alcohol_product_types": ["spirits"], "food_control_programme": "np3"}
    db.add(ComplianceProfile(org_id=org_id, enabled=True, settings=settings))
    db.commit()
    context = browser.new_context(base_url=app_url, ignore_https_errors=True)
    page = context.new_page()
    attach_probe(page)
    login_through_ui(page, user["email"], user["password"])
    _new_zealand_morning(page)
    try:
        yield {"page": page, "org_id": org_id}
    finally:
        context.close()


def test_the_task_board_knows_today_and_saves_the_day_you_pick(morning, db):
    from app.core.db.models.core_task import CoreTask

    page, org_id = morning["page"], morning["org_id"]
    db.add(CoreTask(org_id=org_id, title="Clean the still", due_date=date.fromisoformat(YESTERDAY)))
    db.add(CoreTask(org_id=org_id, title="Order bottles", due_date=date.fromisoformat(TODAY)))
    db.commit()
    page.goto("/core/tasks")
    card = page.locator(".core-tasks__card")
    expect(card.filter(has_text="Clean the still")).to_contain_text(f"Overdue · {YESTERDAY}")
    expect(card.filter(has_text="Order bottles")).to_contain_text("Due today")

    day = page.locator(".core-tasks__cal-day.today")
    expect(day.locator(".dom")).to_have_text("1")
    day.press("Enter")  # by keyboard: a mouse click never selects a day (BUG-TASKS-CALENDAR-MOUSE-CLICK)
    expect(card).to_have_count(1)
    expect(card).to_contain_text("Order bottles")
    page.get_by_role("button", name="New task").click()
    page.get_by_label("Title").fill("Label the January run")
    with page.expect_response(lambda r: r.url.endswith("/api/core/tasks") and r.request.method == "POST"):
        page.get_by_role("button", name="Save task").click()
    db.expire_all()
    assert (
        db.query(CoreTask).filter_by(org_id=org_id, title="Label the January run").one().due_date.isoformat() == TODAY
    )


def test_the_go_live_date_starts_as_today(morning):
    page = morning["page"]
    page.goto("/core/go-live")
    expect(page.locator("[data-gl-date]")).to_have_value(TODAY)


def test_a_yearly_customs_check_is_next_due_a_year_from_today(morning, db):
    from app.features.compliant.models.compliance_record import ComplianceRecord

    page, org_id = morning["page"], morning["org_id"]
    page.goto("/compliant/nz-alcohol/customs/records/reconciliation")
    page.locator("[data-customs-record-check-root][aria-busy='false']").wait_for()
    form = page.locator(".customs-rec-form")
    expect(form.locator("#rec-reconciliation-start")).to_have_value("2026-12-01")
    form.locator("#rec-reconciliation-lal").fill("1.5")
    form.locator("[name=evidence_reference]").fill("Customs entry 1042")
    form.locator("summary", has_text="More details").click()
    form.locator("[name=review_interval_months]").select_option("12")
    with page.expect_response("**/api/compliant/records") as saved:
        form.get_by_role("button", name="Save evidence").click()
    assert saved.value.status == 201, saved.value.text()
    db.expire_all()
    assert db.query(ComplianceRecord).filter_by(org_id=org_id).one().due_date.isoformat() == "2028-01-01"


def test_a_food_safety_review_due_yesterday_is_overdue(morning):
    page = morning["page"]

    def due_yesterday(route):
        reply = route.fetch()
        body = reply.json()
        body["check"].update(review_due_date=YESTERDAY, open_remediation=None)
        route.fulfill(response=reply, json=body)

    page.route("**/api/compliant/np3-audit/checks/staff-competency", due_yesterday)
    page.goto("/compliant/nz-alcohol/np3-audit/check/staff-competency")
    page.locator("[data-np3-check-root][aria-busy='false']").wait_for()
    expect(page.locator("[data-np3-check-state]")).to_have_text("Review overdue")


def test_the_licensed_area_review_opens_on_this_month(morning, db):
    page, org_id = morning["page"], morning["org_id"]
    grant_multi_site(db, org_id)
    db.get(Organisation, org_id).multiple_sites_enabled = True
    db.commit()
    page.goto("/compliant/nz-alcohol/customs/stock")
    form = page.locator("[data-cca-period-form]")
    expect(form.locator("[name=start]")).to_have_value(TODAY)
    expect(form.locator("[name=end]")).to_have_value("2027-02-01")


def test_a_stock_difference_can_be_dated_today(alcohol_scenario):  # noqa: F811
    page = alcohol_scenario["page"]
    _new_zealand_morning(page)
    page.goto("/core/stocktake")
    page.get_by_role("button", name="Customs is here").click()
    line = page.locator(".st-line", has_text=BATCH)
    line.get_by_role("spinbutton", name=f"Counted {PRODUCT} {BATCH}").fill("43")
    line.get_by_role("button", name="Save", exact=True).click()
    expect(line.get_by_label("Date it happened")).to_have_attribute("max", TODAY)


def test_earlier_purchases_run_from_the_first_of_the_month_to_today(morning, db):
    page, org_id = morning["page"], morning["org_id"]
    _org_with_purchases(db, org_id, ["40"])
    page.goto("/core/costing/purchases")
    page.locator("[data-purchases-root][aria-busy='false']").wait_for()
    page.locator("[data-history-open]").click()
    dialog = page.locator("[data-history-dialog]")
    expect(dialog.locator("[name=from]")).to_have_value("2026-10-01")
    expect(dialog.locator("[name=to]")).to_have_value(TODAY)
    expect(dialog.locator("[name=to]")).to_have_attribute("max", TODAY)


def test_a_customers_figures_and_invoice_dates_are_local(morning, db):
    from app.features.crm.models.xero_contact import XeroContact

    page, org_id = morning["page"], morning["org_id"]
    customer = XeroContact(org_id=org_id, xero_contact_id=uuid4().hex, name="Harbour Bar", is_customer=True)
    db.add(customer)
    db.commit()
    page.goto(f"/crm/customers/{customer.id}")
    expect(page.locator(".customer-page")).to_contain_text(re.compile(r"1 Aug 2026 to 0?1 Jan 2027"))

    # The Xero invoice form's own dates: what it falls back on when the server suggests none.
    dates = page.evaluate(
        """() => {
          const p = Alpine.$data(document.querySelector('.customer-page'));
          const due = (type, day) => { p.customer = { payment_terms: { sales: { type, day } } }; return p.suggestDueDateFromPaymentTerms('2026-12-23'); };
          p.resetInvoiceForm();
          return [p.invoiceForm.invoice_date, p.suggestFallbackDueDate('2026-12-23'),
                  due('DAYSAFTERBILLDATE', 7), due('OFFOLLOWINGMONTH', 20), due('', 28)];
        }"""
    )
    assert dates == [TODAY, "2027-01-22", "2026-12-30", "2027-01-20", "2026-12-28"]


def test_the_sales_chart_range_ends_on_the_last_day_of_the_month(morning):
    page = morning["page"]
    page.goto("/crm")
    page.locator(".sales-overview").wait_for()
    ends = page.evaluate(
        "['2026-12', '2027-02'].map(m => Alpine.$data(document.querySelector('.sales-overview')).endOfMonthIso(m))"
    )
    assert ends == ["2026-12-31", "2027-02-28"]
