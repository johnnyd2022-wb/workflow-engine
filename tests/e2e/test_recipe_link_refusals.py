"""What a person sees when a change to a recipe would break a link between its steps, and that a batch still takes a
lot made before the output was renamed (WB BUG-RECIPE-STALE-OUTPUT-LINKS)."""

import re

import pytest
from playwright.sync_api import Page, expect

from tests.e2e.conftest import csrf_headers
from tests.e2e.test_execution_flow import _execution_step, _open_batch_start, _start_execution, _with_process
from tests.e2e.test_process_step_edit_round_trip import _arrived, _next
from tests.e2e.test_process_wizard_kept_inputs import _process_with_two_outputs, _steps
from tests.e2e.test_process_wizard_link_problems import (
    PROBLEM,
    _add_step,
    _as_saved_before,
    _change,
    _mix_and_blend,
    _open_inputs,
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


def test_removing_an_output_that_another_step_uses_says_which(logged_in_page: Page):
    page = logged_in_page
    pid, mix, _ = _mix_and_blend(page)
    page.goto(f"/core/flows/create/step-name?id={pid}&edit={mix['id']}")
    _arrived(page, "step-name")
    _next(page, "inputs")
    _next(page, "outputs")
    rows = page.locator("#guided-outputs-list > div")
    expect(rows).to_have_count(2)
    rows.first.get_by_role("button", name="Remove").click()
    expect(rows).to_have_count(1)
    _next(page, "evidence-and-prompts")
    page.evaluate("window.createProcessFromGuidedFlow()")
    _arrived(page, "summary")
    page.evaluate("window.savePendingStepFromFlowWizard()")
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


def test_a_lot_made_before_its_output_was_renamed_is_still_the_expected_one(logged_in_page: Page):
    page = logged_in_page
    pid, mix, blend = _mix_and_blend(page)
    base, spent = mix["outputs"]
    eid = _made(page, pid, base)
    _change(page, pid, mix["id"], outputs=[base | {"name": "Filtered base"}, spent])
    assert _steps(page, pid)["Blend"]["inputs"][0]["name"] == "Filtered base"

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


def test_a_lot_whose_link_two_outputs_share_is_never_taken_as_the_right_one(logged_in_page: Page):
    """Saved before the server refused it: Mix's two outputs have one id, so a lot of either would look right."""
    page = logged_in_page
    pid, mix, blend = _mix_and_blend(page)
    base, spent = mix["outputs"]
    _as_saved_before(mix["id"], outputs=[base, spent | {"id": base["id"]}])
    _open_inputs(page, pid, blend["id"], 1)
    share = "Strained base in Mix and Spent juniper in Mix share one link"
    expect(page.locator(PROBLEM)).to_contain_text(share)

    eid = _made(page, pid, spent | {"id": base["id"]})
    _open_batch_start(page, pid, eid)
    page.locator(".exec-picker-card", has_text="Spent juniper").click()
    page.get_by_role("button", name="Confirm input", exact=True).click()
    expect(page.locator(".execute-input-unexpected-row-warning").first).to_contain_text("Check this is the right lot.")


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
