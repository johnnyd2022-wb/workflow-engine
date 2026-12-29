"""What a person sees when a change to a recipe would break a link between its steps, and that a batch still takes a
lot made before the output was renamed (WB BUG-RECIPE-STALE-OUTPUT-LINKS)."""

import os
import re
from pathlib import Path

import pytest
from playwright.sync_api import Page, expect

from tests.e2e.conftest import csrf_headers
from tests.e2e.test_execution_flow import (
    _execution_step,
    _open_batch_start,
    _record_step_and_confirm,
    _start_execution,
    _with_process,
)
from tests.e2e.test_process_step_edit_round_trip import _arrived, _next
from tests.e2e.test_process_wizard_kept_inputs import _process_with_two_outputs, _steps
from tests.e2e.test_process_wizard_link_problems import (
    _add_step,
    _as_saved_before,
    _change,
    _mix_and_blend,
    _pick_750_ml_of_base,
    _uses,
)

pytestmark = pytest.mark.e2e

REFUSED = "Blend uses Strained base. Pick something else there first, then remove Strained base."


def test_deleting_a_step_that_another_uses_says_which(logged_in_page: Page):
    page = logged_in_page
    pid, mix, _ = _mix_and_blend(page)
    page.goto(f"/core/flows?id={pid}")
    cards = page.locator("#steps-container .step-card")
    expect(cards).to_have_count(2)
    page.on("dialog", lambda dialog: dialog.accept())
    page.evaluate("id => window.deleteStep(document.querySelector(`.step-card[data-step-id='${id}']`))", mix["id"])
    expect(page.get_by_text(REFUSED)).to_be_visible()
    expect(cards).to_have_count(2)


def _open_outputs(page: Page, pid: str, sid: str) -> None:
    page.goto(f"/core/flows/create/step-name?id={pid}&edit={sid}")
    _arrived(page, "step-name")
    _next(page, "inputs")
    _next(page, "outputs")
    expect(page.locator("#guided-outputs-list > div")).to_have_count(2)


def _save_from_outputs(page: Page) -> None:
    _next(page, "evidence-and-prompts")
    page.evaluate("window.createProcessFromGuidedFlow()")
    _arrived(page, "summary")
    page.evaluate("window.savePendingStepFromFlowWizard()")


def _shot(page: Page, name: str) -> None:
    """Set RECIPE_SHOTS to a directory for screenshots, in light and dark."""
    if shots := os.environ.get("RECIPE_SHOTS"):
        size = page.viewport_size["width"]
        for theme in ("light", "dark"):
            page.evaluate("theme => document.documentElement.setAttribute('data-spa-theme', theme)", theme)
            page.wait_for_timeout(300)
            page.screenshot(path=str(Path(shots) / f"{name}-{size}-{theme}.png"))
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_removing_an_output_that_another_step_uses_says_which(logged_in_page: Page):
    page = logged_in_page
    pid, mix, _ = _mix_and_blend(page)
    _open_outputs(page, pid, mix["id"])
    rows = page.locator("#guided-outputs-list > div")
    rows.first.get_by_role("button", name="Remove").click()
    expect(rows).to_have_count(1)
    _save_from_outputs(page)
    expect(page.get_by_text(REFUSED)).to_be_visible()
    assert "/create/summary" in page.url
    assert _steps(page, pid)["Mix"]["outputs"] == mix["outputs"]


def _made(page: Page, pid: str, output: dict) -> str:
    """A batch whose first step has made 5 L of this output."""
    eid = _start_execution(page, pid)
    first = _execution_step(_with_process(page, eid), 1)
    made = page.request.post(
        f"/api/core/executions/{eid}/steps/{first['id']}/complete",
        headers=csrf_headers(page),
        data={
            "actual_inputs": [],
            "actual_outputs": [{"id": output["id"], "name": output["name"], "quantity": 5, "unit": "L"}],
            "execution_data": {},
        },
    )
    assert made.ok, made.text()
    return eid


@pytest.mark.parametrize("typed_in_capitals", [False, True])
def test_a_lot_made_before_its_output_was_renamed_is_still_the_expected_one(logged_in_page: Page, typed_in_capitals):
    page = logged_in_page
    pid, mix, blend = _mix_and_blend(page)
    base, spent = mix["outputs"]
    eid = _made(page, pid, base)
    _change(page, pid, mix["id"], outputs=[base | {"name": "Filtered base"}, spent])
    asks = _steps(page, pid)["Blend"]["inputs"]
    assert asks[0]["name"] == "Filtered base"
    if typed_in_capitals:  # as an older recipe may have it
        _as_saved_before(blend["id"], inputs=[asks[0] | {"source_output_id": base["id"].upper()}])

    _open_batch_start(page, pid, eid)
    expect(page.get_by_text("Filtered base").first).to_be_visible()  # what the step asks for now
    page.locator(".exec-picker-card", has_text="Strained base").click()  # what the lot was called
    page.get_by_role("button", name="Confirm input", exact=True).click()
    expect(page.locator(".execute-inventory-select").first).to_have_value(re.compile(".+"))
    expect(page.locator(".execute-input-unexpected-row-warning").first).to_be_hidden()


def test_starting_a_draft_over_clears_every_old_step(logged_in_page: Page):
    """The old steps go last first: one that another uses can't be deleted before it."""
    page = logged_in_page
    pid, _, _ = _mix_and_blend(page)
    page.goto(f"/core/flows/create/next-steps?id={pid}")
    page.wait_for_function("() => window.startNewFromEditView && window.confirmFinishProcess")
    page.evaluate("window.startNewFromEditView()")
    page.evaluate("window.confirmFinishProcess()")
    page.wait_for_load_state("networkidle")
    assert _steps(page, pid) == {}


SHARED = "Strained base can't be told apart from another output in your workflows"


def _share_an_id(page: Page) -> tuple[str, dict, dict, str]:
    """Saved before the server refused it: Mix's two outputs have one id, typed differently, and there is a lot of one."""
    pid, mix, blend = _mix_and_blend(page)
    base, spent = mix["outputs"]
    eid = _made(page, pid, base)
    _as_saved_before(mix["id"], outputs=[base, spent | {"id": base["id"].upper()}])
    return pid, mix, blend, eid


@pytest.mark.parametrize(("width", "height"), [(1440, 900), (1280, 800), (390, 844)])
def test_a_step_that_uses_an_output_nobody_can_tell_apart_is_not_recorded(logged_in_page: Page, width, height):
    page = logged_in_page
    page.set_viewport_size({"width": width, "height": height})
    pid, _mix, _blend, eid = _share_an_id(page)
    [lot] = page.request.get(f"/api/core/inventory?process_id={pid}").json()["inventory_items"]
    _open_batch_start(page, pid, eid)
    page.locator(f".exec-picker-card[data-inv-id='{lot['id']}']").click()
    page.get_by_role("button", name="Confirm input", exact=True).click()
    page.locator(".execute-quantity-input").first.fill("1")
    done = page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/complete"))
    with done as recorded, _record_step_and_confirm(page):
        said = page.get_by_text(f"{SHARED}, so Blend can't be recorded yet. Contact biz-e support").first
        expect(said).to_be_visible()
        _shot(page, "batch")
    assert recorded.value.status == 400
    items = page.request.get(f"/api/core/inventory?process_id={pid}").json()["inventory_items"]
    assert [float(item["quantity"]) for item in items] == [5]


@pytest.mark.parametrize(("width", "height"), [(1440, 900), (1280, 800), (390, 844)])
def test_an_output_nobody_can_tell_apart_is_left_for_support(logged_in_page: Page, width, height):
    page = logged_in_page
    page.set_viewport_size({"width": width, "height": height})
    pid, mix, _blend, _eid = _share_an_id(page)
    before = _steps(page, pid)["Mix"]["outputs"]
    _open_outputs(page, pid, mix["id"])
    page.locator("#guided-outputs-list > div").last.get_by_role("button", name="Remove").click()
    _save_from_outputs(page)
    said = "Spent juniper can't be told apart from another output in your workflows, so it can't be removed here."
    expect(page.get_by_text(f"{said} Contact biz-e support").first).to_be_visible()
    _shot(page, "recipe")
    assert _steps(page, pid)["Mix"]["outputs"] == before


def _start_over_and_finish(page: Page, pid: str) -> None:
    page.goto(f"/core/flows/create/next-steps?id={pid}")
    page.wait_for_function("() => window.startNewFromEditView && window.confirmFinishProcess")
    page.evaluate("window.startNewFromEditView()")
    page.evaluate("window.confirmFinishProcess()")


def test_starting_over_keeps_every_step_when_another_workflow_uses_one(logged_in_page: Page):
    page = logged_in_page
    pid, mix, _ = _mix_and_blend(page)
    before = _steps(page, pid)
    other = _process_with_two_outputs(page)
    name = page.request.get(f"/api/core/processes/{other}").json()["name"]
    user = _add_step(page, other, 2, "Taste", inputs=[_uses(mix["outputs"][0])])
    page.request.put(f"/api/core/processes/{pid}", headers=csrf_headers(page), data={"is_draft": True})

    _start_over_and_finish(page, pid)
    expect(page.get_by_text(f"Taste in {name} uses Strained base.")).to_be_visible()
    expect(page.get_by_text("The old steps are all still there.")).to_be_visible()
    assert _steps(page, pid) == before
    assert page.request.get(f"/api/core/processes/{pid}").json()["is_draft"] is True  # not finished either

    _change(page, other, user, inputs=[])
    page.evaluate("window.confirmFinishProcess()")  # and it can be tried again from the same page
    page.wait_for_load_state("networkidle")
    assert _steps(page, pid) == {}


def test_pressing_save_twice_makes_one_step(logged_in_page: Page):
    """Two would have the same output ids. The page stops the second; the server would refuse it."""
    page = logged_in_page
    pid = _process_with_two_outputs(page)
    _pick_750_ml_of_base(page, pid)
    _next(page, "outputs")
    page.locator("#guided-outputs-list > div .guided-output-name").first.fill("Blended")
    _next(page, "evidence-and-prompts")
    page.evaluate("window.createProcessFromGuidedFlow()")
    _arrived(page, "summary")
    page.evaluate("Promise.all([window.savePendingStepFromFlowWizard(), window.savePendingStepFromFlowWizard()])")
    page.wait_for_url("**/create/next-steps**")
    page.wait_for_load_state("networkidle")
    steps = page.request.get(f"/api/core/processes/{pid}").json()["steps"]
    assert [step["name"] for step in steps] == ["Mix", "Blend"]
