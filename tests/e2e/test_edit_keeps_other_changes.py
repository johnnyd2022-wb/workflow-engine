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


def _open_task(page, kind, title, other=None):
    """The form, and how to read what is saved: the Tasks page, the Sales tasks page, a customer's Tasks tab."""
    api = "/api/core/tasks" if kind == "system" else "/api/crm/tasks"
    extra = {}
    if kind == "customer":
        extra["contact_id"] = _send(page, "post", "/api/crm/customers", name="Harbour Bottle Store")["customer"]["id"]
    task = _send(page, "post", api, title=title, **extra)["task"]
    if other:
        _send(page, "post", api, title=other, **extra)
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


CARDS = {"system": ".core-tasks__card", "sales": ".tasks-card", "customer": ".crm-task-card"}


class Held:
    """Hold back the next save the page sends, and let it go when the test says."""

    def __init__(self, page, pattern):
        self.page, self.routes = page, []
        page.route(pattern, self._hold)

    def _hold(self, route):
        if route.request.method in ("PUT", "PATCH") and not self.routes:
            self.routes.append(route)
        else:
            route.continue_()

    def wait(self):
        for _ in range(100):
            if self.routes:
                return
            self.page.wait_for_timeout(50)
        raise AssertionError("the page sent no save")

    def let_go(self):
        with self.page.expect_response(lambda answer: answer.request == self.routes[0].request) as answer:
            self.routes[0].continue_()
        answer.value.finished()
        self.page.wait_for_timeout(200)  # let the page act on the answer
        return answer.value


def _open_other(page, kind, form, fields, title):
    form.get_by_role("button", name="Cancel").click()
    expect(form).to_be_hidden()
    page.locator(CARDS[kind], has_text=title).first.click()
    expect(fields["title"]).to_have_value(title)


@KINDS
def test_a_late_refusal_for_one_task_does_not_touch_the_next_one_opened(page, kind):
    form, fields, url, _saved = _open_task(page, kind, "Ring the bottle store", other="Send the price list")
    save = form.get_by_role("button", name=re.compile("save", re.I))
    _send(page, "put", url, status="completed")
    held = Held(page, f"**{url}")
    fields["status"].select_option("in_progress")
    save.click()
    held.wait()

    _open_other(page, kind, form, fields, "Send the price list")
    assert held.let_go().status == 409

    expect(form).to_be_visible()
    expect(fields["title"]).to_have_value("Send the price list")
    expect(form.get_by_role("alert").filter(visible=True)).to_have_count(0)
    # The first task's change was not saved, and nothing else on the page would say so.
    expect(page.locator("#notification-modal").first).to_contain_text("“Ring the bottle store” was not saved")
    page.evaluate("window.closeNotification()")

    # A title fix sends the title alone: the first task's status must not have become this form's.
    fields["title"].fill("Send the new price list")
    with page.expect_request(lambda request: request.method == "PUT") as sent:
        save.click()
    assert sent.value.post_data_json == {"title": "Send the new price list", "seen": {"title": "Send the price list"}}
    expect(form).to_be_hidden()


@KINDS
def test_a_late_success_does_not_close_the_next_task_opened(page, kind):
    form, fields, url, saved = _open_task(page, kind, "Ring the bottle store", other="Send the price list")
    held = Held(page, f"**{url}")
    fields["title"].fill("Ring the bottle shop")
    form.get_by_role("button", name=re.compile("save", re.I)).click()
    held.wait()

    _open_other(page, kind, form, fields, "Send the price list")
    fields["title"].fill("Send the new price list")
    assert held.let_go().ok

    expect(form).to_be_visible()
    expect(fields["title"]).to_have_value("Send the new price list")
    assert saved()["title"] == "Ring the bottle shop"
    expect(page.get_by_text("Ring the bottle shop").first).to_be_attached()  # the list still shows what was saved


@KINDS
def test_a_late_refusal_does_not_touch_the_same_task_opened_again(page, kind):
    form, fields, url, saved = _open_task(page, kind, "Ring the bottle store")
    _send(page, "put", url, title="Ring the bottle shop")
    held = Held(page, f"**{url}")
    save = form.get_by_role("button", name=re.compile("save", re.I))
    fields["title"].fill("Ring the wine store")
    save.click()
    held.wait()

    _open_other(page, kind, form, fields, "Ring the bottle store")
    assert held.let_go().status == 409

    expect(form.get_by_role("alert").filter(visible=True)).to_have_count(0)
    fields["title"].fill("Ring the pub")
    save.click()
    # This opening never said the title had changed, so it still has to ask.
    expect(form.get_by_role("alert")).to_contain_text("Title is now Ring the bottle shop")
    assert saved()["title"] == "Ring the bottle shop"


def test_a_late_supplier_refusal_does_not_touch_the_next_supplier(page):
    first = _send(page, "post", "/api/core/suppliers", name="Davis Trading", phone="04 1")["supplier"]
    _send(page, "post", "/api/core/suppliers", name="Moore Wilson", phone="04 7")
    url = f"/api/core/suppliers/{first['id']}"
    form = page.locator("[data-supplier-sheet]")

    def open_form(name):
        page.locator("[data-suppliers-page]").get_by_text(name).first.click()
        page.locator("[data-supplier-edit]").first.click()
        expect(form.get_by_label("Supplier name")).to_have_value(name)

    page.goto("/core/suppliers")
    open_form("Davis Trading")
    _send(page, "put", url, phone="04 384 2210")
    held = Held(page, f"**{url}")
    form.get_by_label("Phone").fill("04 9")
    form.get_by_role("button", name="Save changes").click()
    held.wait()
    form.get_by_role("button", name="Cancel").click()
    open_form("Moore Wilson")
    assert held.let_go().status == 409

    expect(form.get_by_label("Phone")).to_have_value("04 7")
    expect(form.get_by_role("alert").filter(visible=True)).to_have_count(0)
    expect(page.locator("#notification-modal").first).to_contain_text("“Davis Trading” was not saved")


@pytest.mark.parametrize("kind", ["system", "sales"])
def test_a_refused_drag_keeps_the_lane_a_colleague_chose(page, kind):
    api = "/api/core/tasks" if kind == "system" else "/api/crm/tasks"
    task = _send(page, "post", api, title="Ring the bottle store")["task"]
    lane = _send(page, "post", f"{api}/lanes", title="Waiting on others")["lane"]
    page.on("dialog", lambda dialog: dialog.accept())
    page.goto("/core?tab=tasks" if kind == "system" else "/crm/tasks?style=1")
    lanes = page.locator(".core-tasks__lane" if kind == "system" else ".tasks-lane")
    card = page.locator(CARDS[kind], has_text=task["title"])
    expect(card).to_be_visible()
    _send(page, "put", f"{api}/{task['id']}", board_lane_id=lane["id"], status="in_progress")

    target = lanes.filter(has=page.get_by_role("heading", name="Done" if kind == "system" else "In Progress"))
    with page.expect_response(lambda answer: answer.request.method == "PUT") as answer:
        card.drag_to(target.locator(".core-tasks__lane-body, .tasks-lane__cards"))

    assert answer.value.status == 409
    row = next(row for row in page.request.get(api).json()["tasks"] if row["id"] == task["id"])
    assert (row["board_lane_id"], row["status"]) == (lane["id"], "in_progress")
    # The board shows where the card really is.
    expect(lanes.filter(has_text="Waiting on others").filter(has_text=task["title"])).to_have_count(1)


def test_a_contract_line_retry_saves_the_pair_the_form_shows(page):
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
    url = f"/api/core/contract-orders/{order['id']}/lines/{order['lines'][0]['id']}"
    page.goto(f"/core/contracts/{order['id']}")
    form = page.locator(f'form[data-contract-api="{url}"][data-method="PATCH"]')
    _send(page, "patch", url, quantity="450", unit="litres")

    form.get_by_label("Quantity").fill("700")
    save = form.get_by_role("button", name="Save line")
    save.click()

    expect(page.locator(".contract-error")).to_contain_text(
        "Quantity is now 450 litres (it was 600 bottles). Your version is 700 bottles."
    )
    expect(form.get_by_label("Unit")).to_have_value("bottles")
    with page.expect_navigation():
        save.click()
    line = page.request.get(f"/api/core/contract-orders/{order['id']}").json()["order"]["lines"][0]
    assert (float(line["quantity"]), line["unit"]) == (700, "bottles")


def test_a_duty_change_never_picks_up_a_cca_the_form_does_not_show(page):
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
        customer_cca_reference="CCA-A",
        lines=[{"product_name": "Gin", "quantity": "600", "unit": "bottles", "materials_source": "producer"}],
    )["order"]
    url = f"/api/core/contract-orders/{order['id']}"
    page.goto(f"/core/contracts/{order['id']}")
    form = page.locator(f'form[data-contract-api="{url}"]')
    _send(page, "patch", url, customer_cca_reference="CCA-B")

    form.get_by_label("Duty responsibility").select_option("customer_underbond")
    save = form.get_by_role("button", name="Save order")
    save.click()

    expect(page.locator(".contract-error")).to_contain_text(
        "Duty responsibility and Customer CCA reference are now Producer as licensee, CCA-B "
        "(they were Producer as licensee, CCA-A). Your version is Underbond to customer's CCA, CCA-A."
    )
    expect(form.get_by_label("Customer CCA reference")).to_have_value("CCA-A")
    with page.expect_navigation():
        save.click()
    saved = page.request.get(url).json()["order"]
    assert (saved["duty_responsibility"], saved["customer_cca_reference"]) == ("customer_underbond", "CCA-A")


# A tab open since before seen-edits.js existed has a shell without it, and in-app links never reload the shell.
_FROM_OLD_SHELL = """(path) => {
  delete window.BizeEdits;
  window.__sameTab = true;
  const link = document.createElement('a');
  link.href = path;
  document.querySelector('#page-content').prepend(link);
  window.htmx.process(link);
  link.click();
}"""


@pytest.mark.parametrize("path", ["/crm/tasks?style=1", "/core/suppliers", "/core/contracts"])
def test_a_tab_opened_before_the_deploy_can_still_edit(page, path):
    _send(page, "post", "/api/crm/tasks", title="Ring the bottle store")
    _send(page, "post", "/api/core/suppliers", name="Davis Trading")
    _send(page, "post", "/api/core/contract-customers", name="Harbour Spirits Co.")
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto("/core")
    page.evaluate(_FROM_OLD_SHELL, path)

    if "tasks" in path:
        page.locator(".tasks-card", has_text="Ring the bottle store").click()
        form = page.locator(".crm-task-sheet", has=page.locator("#task-title"))
        field, save = form.locator("#task-title"), form.get_by_role("button", name=re.compile("save", re.I))
    elif "suppliers" in path:
        page.locator("[data-suppliers-page]").get_by_text("Davis Trading").first.click()
        page.locator("[data-supplier-edit]").first.click()
        form = page.locator("[data-supplier-sheet]")
        field, save = form.get_by_label("Supplier name"), form.get_by_role("button", name="Save changes")
    else:
        form = page.locator(".contracts-customer", has_text="Harbour Spirits Co.")
        form.locator("summary").click()
        field, save = form.get_by_label("Name"), form.get_by_role("button", name="Save customer")
    field.fill("Changed from an old tab")
    assert page.evaluate("window.__sameTab"), "the page reloaded, so this proves nothing"
    with page.expect_response(lambda answer: answer.request.method in ("PUT", "PATCH")) as answer:
        save.click()
    assert answer.value.ok
    expect(page.get_by_text("Changed from an old tab").filter(visible=True).first).to_be_visible()
    assert not errors
