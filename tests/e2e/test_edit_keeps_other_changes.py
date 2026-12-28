"""Edit forms left open while somebody else saves (TASK-EDIT-SAVES-WHOLE-FORM).

Each test opens a form in the browser, changes the record behind it as a colleague would, then saves the form.
"""

import re
from datetime import date, timedelta

import pytest
from playwright.sync_api import expect

from app.core.db.models.user import UserRole
from tests.e2e.conftest import login_through_ui

pytestmark = pytest.mark.e2e

AGAIN = "Nothing was saved. Save again to use your version, or close this to keep what is there."


@pytest.fixture
def page(browser, app_url, fresh_user):
    user = fresh_user(UserRole.ADMIN)
    context = browser.new_context(base_url=app_url, ignore_https_errors=True, viewport={"width": 1280, "height": 900})
    page = context.new_page()
    login_through_ui(page, user["email"], user["password"])
    yield page
    context.close()


def _send(page, method, url, **body):
    # csrf_headers() leaves any page outside /core, which would close the form under test.
    token = page.locator('meta[name="csrf-token"]').get_attribute("content")
    answer = getattr(page.request, method)(url, headers={"X-CSRFToken": token, "Referer": page.url}, data=body)
    assert answer.ok, answer.text()
    return answer.json()


def _open_task(page, kind, title):
    """The form, and how to read what is saved: the Tasks page, the Sales tasks page, a customer's Tasks tab."""
    api = "/api/core/tasks" if kind == "system" else "/api/crm/tasks"
    extra = {}
    if kind == "customer":
        extra["contact_id"] = _send(page, "post", "/api/crm/customers", name="Harbour Bottle Store")["customer"]["id"]
    task = _send(page, "post", api, title=title, **extra)["task"]
    if kind == "system":
        page.goto("/core?tab=tasks")
        page.locator(".core-tasks__card", has_text=title).click()
        form = page.locator("form.core-tasks__dialog").first
        fields = {"title": form.get_by_label("Title"), "status": form.get_by_label("Status")}
    elif kind == "sales":
        page.goto(f"/crm/tasks?style=1&task_id={task['id']}")
        form = page.locator(".crm-task-sheet", has=page.locator("#task-title"))
        fields = {"title": form.locator("#task-title"), "status": form.locator("#task-status")}
    else:
        page.goto(f"/crm/customers/{extra['contact_id']}")
        page.locator("#cd-tab-tasks").click()
        page.locator(".crm-task-card", has_text=title).click()
        form = page.locator(".crm-task-sheet", has_text="Edit Task")
        fields = {
            "title": form.get_by_placeholder("Task title"),
            "status": form.locator("select").filter(has_text="In Progress"),
        }
    expect(fields["title"]).to_have_value(title)

    def saved():
        rows = page.request.get(api).json()["tasks"]
        return next(row for row in rows if row["id"] == task["id"])

    return form, fields, f"{api}/{task['id']}", saved


KINDS = pytest.mark.parametrize("kind", ["system", "sales", "customer"])


@KINDS
def test_fixing_a_title_does_not_reopen_a_task_somebody_finished(page, kind):
    form, fields, url, saved = _open_task(page, kind, "Ring the bottle store")
    _send(page, "put", url, status="completed")

    fields["title"].fill("Ring the bottle shop")
    form.get_by_role("button", name=re.compile("save", re.I)).click()

    expect(form).to_be_hidden()
    task = saved()
    assert (task["title"], task["status"]) == ("Ring the bottle shop", "completed")


@KINDS
def test_changing_a_status_somebody_else_changed_asks_first(page, kind):
    form, fields, url, saved = _open_task(page, kind, "Ring the bottle store")
    _send(page, "put", url, status="completed")

    fields["status"].select_option("in_progress")
    save = form.get_by_role("button", name=re.compile("save", re.I))
    save.click()

    message = form.get_by_role("alert")
    expect(message).to_contain_text("Status is now Done (it was To do).")
    expect(message).to_contain_text(AGAIN)
    assert saved()["status"] == "completed"
    save.click()
    expect(form).to_be_hidden()
    assert saved()["status"] == "in_progress"


def test_ticking_a_task_somebody_cancelled_shows_that_instead(page):
    task = _send(page, "post", "/api/crm/tasks", title="Send the price list")["task"]
    page.goto("/crm/tasks?style=2")
    tick = page.get_by_role("button", name="Mark done: Send the price list")
    expect(tick).to_be_visible()
    _send(page, "put", f"/api/crm/tasks/{task['id']}", status="cancelled")
    said = []
    page.on("dialog", lambda dialog: (said.append(dialog.message), dialog.accept()))

    with page.expect_event("dialog"):
        tick.click()

    expect(tick).to_have_count(0)
    assert "Status is now Cancelled (it was To do)." in said[0]
    assert page.request.get(f"/api/crm/tasks/{task['id']}").json()["task"]["status"] == "cancelled"


def test_a_supplier_edit_keeps_a_phone_number_somebody_corrected(page):
    supplier = _send(page, "post", "/api/core/suppliers", name="Davis Trading", phone="04 1")["supplier"]
    url = f"/api/core/suppliers/{supplier['id']}"

    def saved():
        return page.request.get("/api/core/suppliers").json()["suppliers"][0]

    def open_form():
        page.goto("/core/suppliers")
        page.locator("[data-suppliers-page]").get_by_text("Davis Trading").first.click()
        page.locator("[data-supplier-edit]").first.click()
        return page.locator("[data-supplier-sheet]")

    form = open_form()
    _send(page, "put", url, phone="04 384 2210")
    form.get_by_label("Notes").fill("Closed Mondays")
    form.get_by_role("button", name="Save changes").click()
    expect(form).to_have_count(0)
    assert (saved()["phone"], saved()["notes"]) == ("04 384 2210", "Closed Mondays")

    form = open_form()
    _send(page, "put", url, phone="04 555 0100")
    form.get_by_label("Phone").fill("04 9")
    form.get_by_role("button", name="Save changes").click()
    expect(form.get_by_role("alert")).to_contain_text("Phone is now 04 555 0100 (it was 04 384 2210).")
    form.get_by_role("button", name="Save changes").click()
    expect(form).to_have_count(0)
    assert saved()["phone"] == "04 9"


def test_a_contract_order_edit_keeps_its_new_status_and_customer(page):
    customer = _send(page, "post", "/api/core/contract-customers", name="Harbour Spirits Co.")["customer"]
    order = _send(
        page,
        "post",
        "/api/core/contract-orders",
        customer_id=customer["id"],
        reference="HS-1",
        due_date=(date.today() + timedelta(days=30)).isoformat(),
        status="draft",
        duty_responsibility="producer_licensee",
        lines=[{"product_name": "Gin", "quantity": "600", "unit": "bottles", "materials_source": "producer"}],
    )["order"]
    url = f"/api/core/contract-orders/{order['id']}"
    page.goto(f"/core/contracts/{order['id']}")
    form = page.locator(f'form[data-contract-api="{url}"]')
    _send(page, "patch", url, status="confirmed")

    form.get_by_label("Order reference").fill("HS-1A")
    with page.expect_navigation():
        form.get_by_role("button", name="Save order").click()
    saved = page.request.get(url).json()["order"]
    assert (saved["reference"], saved["status"]) == ("HS-1A", "confirmed")

    _send(page, "patch", url, reference="HS-1B")
    form.get_by_label("Order reference").fill("HS-1C")
    form.get_by_role("button", name="Save order").click()
    expect(page.locator(".contract-error")).to_contain_text("Order reference is now HS-1B (it was HS-1A).")
    with page.expect_navigation():
        form.get_by_role("button", name="Save order").click()
    assert page.request.get(url).json()["order"]["reference"] == "HS-1C"

    # A customer switched off for new orders isn't switched on again by a rename from an open page.
    page.goto("/core/contracts")
    row = page.locator(".contracts-customer", has_text="Harbour Spirits Co.")
    row.locator("summary").click()
    _send(page, "patch", f"/api/core/contract-customers/{customer['id']}", is_active=False)
    row.get_by_label("Name").fill("Harbour Spirits Ltd")
    with page.expect_navigation():
        row.get_by_role("button", name="Save customer").click()
    expect(page.locator(".contracts-customer")).to_contain_text("Not taking new orders")
    expect(page.locator(".contracts-customer strong").first).to_have_text("Harbour Spirits Ltd")
