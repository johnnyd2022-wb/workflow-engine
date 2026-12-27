"""Opening a saved step in the process wizard and saving it again must change only what the person
changed (WB BUG-WIZARD-UNIT-TURNS-KG). The wizard used to fill its form from the saved step and then save
whatever the form happened to show, so litres became kg, and what the form has no field for was dropped."""

import copy
import re
import uuid

import pytest
from playwright.sync_api import Page, expect

from tests.e2e.conftest import csrf_headers

pytestmark = pytest.mark.e2e

UNITS = ["kg", "g", "L", "mL", "pcs", "units", "bottles", ""]


def _typed(name: str, unit: str, **flags) -> dict:
    return {
        "name": name,
        "quantity": 5,
        "unit": unit,
        "is_variable": True,
        "requires_inventory_selection": False,
    } | flags


def _output(name: str, unit: str, **more) -> dict:
    row = {"id": str(uuid.uuid4()), "name": name, "quantity": 2.5, "unit": unit, "inventory_type": "work_in_progress"}
    return row | {"is_variable": True, "requires_execution_confirmation": True} | more


def _full_step(stock_item: str) -> dict:
    """A step using every kind of field the app saves, including ones the wizard has no control for."""
    picked = {"name": stock_item, "quantity": 0.125, "unit": "g", "is_variable": True}
    picked |= {"requires_inventory_selection": True, "expected_inventory_type": "final_product"}
    by_hand = {"mode": "set_at_execution", "enabled": True, "rule_type": "custom_output_expiry", "warning_value": 3}
    fixed = {"mode": "fixed_duration", "enabled": True, "duration_value": 36, "duration_unit": "hours"}
    fixed |= {"warning_value": 2, "warning_unit": "hours", "expiry_at": None, "rule_type": "custom_output_expiry"}
    ready = {"mode": "fixed_duration", "enabled": True, "duration_value": 12, "duration_unit": "hours"}
    ready |= {"warning_value": 1, "warning_unit": "hours", "rule_type": "custom_ready_date"}
    # Shapes older code saved, or an import can.
    bare = {"name": f"{stock_item} bare", "quantity": 3, "unit": "", "is_variable": True}
    bare |= {"requires_inventory_selection": True}
    old_expiry = {"enabled": True, "expiry_days": 30, "warning_days": 5}
    old_ready = {"enabled": True, "duration_value": 4, "duration_unit": "hours"}
    return {
        "name": "Mix",
        "description": "Stir well",
        "duration_minutes": 95,
        "wait_minutes": 1500,
        "inputs": [
            *[_typed(f"Typed in {unit or 'no unit'}", unit) for unit in UNITS],
            _typed("Fixed", "L", is_variable=False),
            _typed("Prompt without a quantity", "mL", quantity=None),
            picked,
            picked | {"name": "Fixed amount from stock", "unit": "L", "is_variable": False},
            _typed("With a note", "L", note="from the rain tank"),
            bare,
        ],
        "outputs": [
            *[_output(f"Makes {unit or 'no unit'}", unit) for unit in UNITS],
            _output("Finished", "units", inventory_type="final_product", extra_data={"custom_expiry": fixed}),
            _output("Trial", "mL", extra_data={"sample_only": True}),
            _output("Fixed output", "L", is_variable=False, requires_execution_confirmation=False),
            _output("Dated by hand", "L", extra_data={"custom_expiry": by_hand, "sample_only": True}),
            _output("Ready later", "L", extra_data={"ready_date": ready}),
            _output("Kept as raw material", "kg", inventory_type="raw_material"),
            _output("Old date rules", "L", extra_data={"custom_expiry": old_expiry, "ready_date": old_ready}),
        ],
        "execution_prompts": [
            {"label": "Batch number", "type": "text", "unit": None, "required": False, "help": "On the drum"},
            {"label": "Temperature", "type": "number", "unit": "°C", "required": True, "help": "Mid-tank"},
            {"label": "Grade", "type": "select", "unit": None, "required": False, "options": ["A", "B"]},
            {"label": "Photo of the label", "type": "evidence", "unit": None, "required": True},
            {"label": "Scale reading", "type": "evidence", "unit": None, "required": False},
        ],
    }


def _create(page: Page) -> tuple[str, str, dict]:
    """A workflow with one full step: (process id, step id, the step as saved)."""
    item = f"E2E juniper {uuid.uuid4().hex[:8]}"
    headers = csrf_headers(page)
    for name in (item, f"{item} bare"):
        stock = {"name": name, "quantity": "9", "unit": "kg", "inventory_type": "raw_material"}
        assert page.request.post("/api/core/inventory", headers=headers, data=stock).ok
    made = page.request.post("/api/core/processes", headers=headers, data={"name": f"E2E Edit {uuid.uuid4().hex[:8]}"})
    assert made.ok, made.text()
    pid = made.json()["id"]
    step = page.request.post(
        f"/api/core/processes/{pid}/steps", headers=headers, data={"step_number": 1, **_full_step(item)}
    )
    assert step.ok, step.text()
    return pid, step.json()["id"], _saved(page, pid)


def _saved(page: Page, pid: str) -> dict:
    (step,) = page.request.get(f"/api/core/processes/{pid}").json()["steps"]
    return {field: step[field] for field in _full_step("")}


def _open_to_edit(page: Page, pid: str, sid: str) -> None:
    page.goto(f"/core/flows/create/step-name?id={pid}&edit={sid}")
    page.wait_for_function("Object.values(sessionStorage).some(v => v.includes('Typed in mL'))")
    page.wait_for_load_state("networkidle")


def _next(page: Page, to: str, rows: str | None = None, count: int = 0) -> None:
    page.get_by_role("button", name="Next").click()
    _arrived(page, to, rows, count)


def _arrived(page: Page, to: str, rows: str | None = None, count: int = 0) -> None:
    page.wait_for_url(f"**/create/{to}?*")
    if rows:
        expect(page.locator(f"{rows} > div")).to_have_count(count)
    page.wait_for_load_state("networkidle")
    expect(page.locator(".workflow-editor__form")).to_have_js_property("inert", False)  # the page's own ready sign


def _hold(page: Page, url) -> tuple[list, list]:
    """Requests to ``url`` wait in the first list until the second is emptied."""
    waiting, held = [], [True]
    page.route(url, lambda route: waiting.append(route) if held else route.continue_())
    return waiting, held


def _until(page: Page, met) -> None:
    for _ in range(300):
        if met():
            return
        page.wait_for_timeout(50)
    raise AssertionError("it never happened")


def _save_step(page: Page) -> None:
    page.evaluate("window.createProcessFromGuidedFlow()")
    _arrived(page, "summary")
    page.evaluate("window.savePendingStepFromFlowWizard()")
    page.wait_for_url("**/create/next-steps?*")


INPUTS, OUTPUTS, PROMPTS = "#guided-inputs-list-unified", "#guided-outputs-list", "#guided-prompts-list"


@pytest.mark.parametrize("reload_each_page", [False, True], ids=["straight through", "reloading each page"])
def test_saving_a_step_without_changing_it_changes_nothing(logged_in_page: Page, reload_each_page: bool):
    page = logged_in_page
    pid, sid, before = _create(page)
    _open_to_edit(page, pid, sid)
    for to, rows, count in [
        ("inputs", INPUTS, len(before["inputs"])),
        ("outputs", OUTPUTS, len(before["outputs"])),
        ("evidence-and-prompts", PROMPTS, 2),
    ]:
        _next(page, to, rows, count)
        if reload_each_page:
            page.reload()
            _arrived(page, to, rows, count)
    _save_step(page)

    after = _saved(page, pid)
    for field, value in before.items():
        assert after[field] == value, field


def test_what_the_person_changes_is_saved_and_nothing_else(logged_in_page: Page):
    page = logged_in_page
    pid, sid, before = _create(page)
    want = copy.deepcopy(before)
    _open_to_edit(page, pid, sid)

    _next(page, "inputs", INPUTS, len(before["inputs"]))
    litres = page.locator(f"{INPUTS} > div").nth(2)
    litres.locator(".guided-input-header, .guided-input-name-display").first.click()
    litres.locator(".guided-input-unit").select_option("mL")
    litres.locator(".guided-input-quantity").fill("750")
    litres.locator('[data-guided-input-exec][data-value="static"]').click()
    want["inputs"][2] |= {"unit": "mL", "quantity": 750, "is_variable": False}

    _next(page, "outputs", OUTPUTS, len(before["outputs"]))
    finished = page.locator(f"{OUTPUTS} > div").nth(len(UNITS))
    finished.locator(".guided-output-name-display").first.click()
    finished.locator('[data-output-type="work_in_progress"]').click()
    finished.locator(".guided-output-expiry-mode").evaluate(
        "el => { el.value = 'none'; el.dispatchEvent(new Event('change', { bubbles: true })); }"
    )
    want["outputs"][len(UNITS)] |= {"inventory_type": "work_in_progress", "extra_data": {}}

    _next(page, "evidence-and-prompts", PROMPTS, 2)
    page.locator("#guided-prompt-evidence-mode").evaluate(
        "el => { el.value = 'optional'; el.dispatchEvent(new Event('change', { bubbles: true })); }"
    )
    want["execution_prompts"][3]["required"] = False
    _save_step(page)

    after = _saved(page, pid)
    for field, value in want.items():
        assert after[field] == value, field


@pytest.mark.parametrize("stage", ["inputs", "outputs", "evidence-and-prompts"])
def test_leaving_while_a_page_is_still_loading_loses_nothing(logged_in_page: Page, stage: str):
    """The page then holds only some of the rows. They must not replace the whole draft."""
    page = logged_in_page
    pid, sid, before = _create(page)
    _open_to_edit(page, pid, sid)
    pages = [("inputs", INPUTS, len(before["inputs"])), ("outputs", OUTPUTS, len(before["outputs"]))]
    pages += [("evidence-and-prompts", PROMPTS, 2)]
    for to, rows, count in pages:
        _next(page, to, rows, count)
        if to != stage:
            continue
        # The inputs page waits for the stock list with some rows in; the others wait for the workflow.
        waiting, held = _hold(page, re.compile(r"/api/core/inventory\?|/api/core/processes/[-0-9a-f]+$"))
        page.reload(wait_until="commit")
        _until(page, lambda: waiting)
        expect(page.locator(".workflow-editor__form")).to_have_js_property("inert", True)
        if to == "inputs":
            _until(page, lambda: page.locator(f"{rows} > div").count() >= 8)
            assert page.locator(f"{rows} > div").count() < count
        held.clear()
        page.reload()
        expect(page.locator(f"{rows} > div")).to_have_count(count)
        expect(page.locator(".workflow-editor__form")).to_have_js_property("inert", False)
    _save_step(page)

    after = _saved(page, pid)
    for field, value in before.items():
        assert after[field] == value, field


def test_a_draft_from_before_this_was_fixed_is_loaded_again(logged_in_page: Page):
    """It doesn't hold what was saved, so saving it would still drop that."""
    page = logged_in_page
    pid, sid, before = _create(page)
    _open_to_edit(page, pid, sid)
    page.evaluate(
        """key => {
            const draft = JSON.parse(sessionStorage.getItem(key));
            delete draft.savedSwitchPrompts;
            [...draft.inputs, ...draft.outputs, ...draft.prompts].forEach(row => { delete row.saved; row.unit = 'kg'; });
            window.persistSpaWizardState = () => {};
            sessionStorage.setItem(key, JSON.stringify(draft));
        }""",
        f"process-flow-spa-wizard-v1-{pid}",
    )
    page.goto(f"/core/flows/create/inputs?id={pid}&edit={sid}")
    _arrived(page, "inputs", INPUTS, len(before["inputs"]))
    _next(page, "outputs", OUTPUTS, len(before["outputs"]))
    _next(page, "evidence-and-prompts", PROMPTS, 2)
    _save_step(page)

    after = _saved(page, pid)
    for field, value in before.items():
        assert after[field] == value, field


def test_a_new_typed_input_keeps_its_unit_after_a_reload(logged_in_page: Page):
    page = logged_in_page
    pid, _sid, _before = _create(page)
    page.goto(f"/core/flows/create/step-name?id={pid}")
    page.wait_for_load_state("networkidle")
    page.locator("#guided-step-name").fill("Dilute")
    _next(page, "inputs")
    page.locator("#input-tab-new").click()
    page.locator("#add-another-new-btn").click()
    row = page.locator(f"{INPUTS} > div")
    row.locator(".guided-input-name").fill("Tap water")
    row.locator(".guided-input-unit").select_option("L")
    row.locator('[data-guided-input-exec][data-value="prompt"]').click()
    page.reload()
    expect(row.locator(".guided-input-name-display")).to_have_text("Tap water")
    expect(row.locator(".guided-input-unit")).to_have_value("L")
    expect(row.locator(".guided-input-execution-type")).to_have_value("prompt")


def test_every_saved_row_opens_and_is_removed_by_itself(logged_in_page: Page):
    """Rows are put back faster than the clock ticks. Here it stands still, as it does on a quick computer."""
    page = logged_in_page
    pid, sid, before = _create(page)
    page.add_init_script("{ const now = Date.now(); Date.now = () => now; }")
    _open_to_edit(page, pid, sid)
    for to, rows, count, content in [
        ("inputs", INPUTS, len(before["inputs"]), ".guided-input-content"),
        ("outputs", OUTPUTS, len(before["outputs"]), ".guided-output-content"),
        ("evidence-and-prompts", PROMPTS, 2, ".guided-prompt-content"),
    ]:
        _next(page, to, rows, count)
        if rows == PROMPTS:
            page.get_by_role("switch", name="Custom prompts").click()
            expect(page.locator(PROMPTS)).to_be_visible()
        last = page.locator(f"{rows} > div").last
        others = page.locator(f"{rows} > div:not(:last-child) {content}:visible")
        if not last.locator(content).is_visible():
            last.get_by_text("(click to expand)").click()
        expect(last.locator(content)).to_be_visible()
        expect(others).to_have_count(0)
        ids = page.locator(f"{rows} > div").evaluate_all("rows => rows.map(row => row.id)")
        assert len(set(ids)) == count
        last.get_by_role("button", name="Remove", exact=True).click()
        assert page.locator(f"{rows} > div").evaluate_all("rows => rows.map(row => row.id)") == ids[:-1]


def _type_a_new_step(page: Page) -> None:
    """From the empty Step name page to a saved step."""
    page.locator("#guided-step-name").fill("Brand new")
    for to in ("inputs", "outputs", "evidence-and-prompts"):
        _next(page, to)
    _save_step(page)


def _add_another(page: Page, pid: str) -> None:
    page.goto(f"/core/flows/create/next-steps?id={pid}")
    _arrived(page, "next-steps")
    page.get_by_role("button", name="Add another step").click()
    _arrived(page, "step-name")


@pytest.mark.parametrize("way", ["refresh", "refresh twice", "back", "in the app", "after an edit", "from the start"])
def test_a_new_step_never_replaces_a_saved_one(logged_in_page: Page, way: str):
    """WB BUG-WIZARD-NEW-STEP-REPLACES-LAST: with nothing typed yet, the wizard took the last saved step as the one
    being edited."""
    page = logged_in_page
    pid, sid, before = _create(page)
    if way == "from the start":  # and in a tab that has no draft
        page.goto(f"/core/flows/create/process-overview?id={pid}")
        _arrived(page, "process-overview")
        page.locator("[data-action=goFromProcessOverviewToStepName]").click()
        _arrived(page, "step-name")
    elif way == "after an edit":
        _open_to_edit(page, pid, sid)
        for to in ("inputs", "outputs", "evidence-and-prompts"):
            _next(page, to)
        _save_step(page)
        page.goto(f"/core/flows/create/step-name?id={pid}")
        _arrived(page, "step-name")
    else:
        _add_another(page, pid)
    if way.startswith("refresh"):
        for _ in range(2 if "twice" in way else 1):
            page.reload()
            _arrived(page, "step-name")
    elif way == "back":
        page.goto(f"/core/flows/create/next-steps?id={pid}")
        _arrived(page, "next-steps")
        page.go_back()
        _arrived(page, "step-name")
    elif way == "in the app":
        page.locator("#workflow-editor a.workspace-link").first.click()
        page.wait_for_url("**/core/processes*")
        page.go_back()
        _arrived(page, "step-name")
    expect(page.locator("#guided-step-name")).to_have_value("")
    _type_a_new_step(page)

    first, second = page.request.get(f"/api/core/processes/{pid}").json()["steps"]
    assert (first["id"], first["name"], second["name"]) == (sid, "Mix", "Brand new")
    for field, value in before.items():
        assert first[field] == value, field


def test_adding_a_step_while_one_is_open_for_editing_starts_empty(logged_in_page: Page):
    page = logged_in_page
    pid, sid, before = _create(page)
    _open_to_edit(page, pid, sid)
    for to in ("inputs", "outputs", "evidence-and-prompts"):
        _next(page, to)
    page.evaluate("window.createProcessFromGuidedFlow()")
    _arrived(page, "summary")
    page.evaluate("window.addAnotherStep()")
    _arrived(page, "step-name")
    expect(page.locator("#guided-step-name")).to_have_value("")
    _type_a_new_step(page)
    first, second = page.request.get(f"/api/core/processes/{pid}").json()["steps"]
    assert (first["id"], first["inputs"], second["name"]) == (sid, before["inputs"], "Brand new")
