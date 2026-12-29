"""An input that uses an earlier step's output keeps its link only while that link holds: the wizard says what is
wrong on the row and doesn't save the step until it is settled (WB BUG-WIZARD-PICKED-OUTPUT-NO-LINK)."""

import uuid

import pytest
from playwright.sync_api import Page, expect

from tests.e2e.conftest import csrf_headers
from tests.e2e.test_process_step_edit_round_trip import INPUTS, _arrived, _next, _save_step
from tests.e2e.test_process_wizard_kept_inputs import _add_step, _finish, _process_with_two_outputs, _steps

pytestmark = pytest.mark.e2e

ROW = f"{INPUTS} > div"
PROBLEM = f"{ROW} .guided-input-link-problem"


def _change(page: Page, pid: str, sid: str, **fields) -> None:
    changed = page.request.put(f"/api/core/processes/{pid}/steps/{sid}", headers=csrf_headers(page), data=fields)
    assert changed.ok, changed.text()


def _as_saved_before(sid: str, **fields) -> None:
    """Straight to the database: the server refuses to save a link that doesn't hold, but older recipes have some."""
    from app.core.db import SessionLocal
    from app.core.db.models.step import Step

    with SessionLocal() as db:
        assert db.query(Step).filter(Step.id == uuid.UUID(sid)).update(fields) == 1
        db.commit()


def _uses(output: dict, **more) -> dict:
    flags = {"is_variable": True, "requires_inventory_selection": True}
    return {"name": output["name"], "quantity": 1, "unit": "L", "source_output_id": output["id"], **flags, **more}


def _mix_and_blend(page: Page) -> tuple[str, dict, dict]:
    """Mix makes Strained base and Blend uses it, making Blended."""
    pid = _process_with_two_outputs(page)
    mix = _steps(page, pid)["Mix"]
    blended = {"id": str(uuid.uuid4()), "name": "Blended", "quantity": 1, "unit": "L"}
    _add_step(page, pid, 2, "Blend", inputs=[_uses(mix["outputs"][0])], outputs=[blended])
    return pid, mix, _steps(page, pid)["Blend"]


def _open_inputs(page: Page, pid: str, sid: str, rows: int) -> None:
    page.goto(f"/core/flows/create/step-name?id={pid}&edit={sid}")
    _arrived(page, "step-name")
    page.get_by_role("button", name="Next").click()
    _arrived(page, "inputs", INPUTS if rows else None, rows)


def _pick_750_ml_of_base(page: Page, pid: str) -> None:
    page.goto(f"/core/flows/create/step-name?id={pid}")
    _arrived(page, "step-name")
    page.locator("#guided-step-name").fill("Blend")
    _next(page, "inputs")
    page.locator("#input-tab-previous-output").click()
    page.locator("#guided-previous-outputs-container button", has_text="Strained base").click()
    page.locator(f"{ROW} .guided-input-quantity").fill("750")
    page.locator(f"{ROW} .guided-input-unit").select_option("mL")


def _stays_on_inputs(page: Page, said: str) -> None:
    page.get_by_role("button", name="Next").click()
    expect(page.get_by_role("status").filter(has_text="Check this input").filter(has_text=said)).to_be_visible()
    assert "/create/inputs" in page.url


@pytest.mark.parametrize(
    ("url", "cards"),
    [("/core/flows?id={}", "#steps-container"), ("/core/flows/create/next-steps?id={}", "#next-steps-steps-container")],
    ids=["workflow page", "wizard's last page"],
)
def test_a_step_cannot_be_dragged_before_the_one_it_uses(logged_in_page: Page, url: str, cards: str):
    page = logged_in_page
    pid, mix, blend = _mix_and_blend(page)
    page.goto(url.format(pid))
    shown = page.locator(f"{cards} .step-card")
    expect(shown).to_have_count(2)
    shown.nth(1).locator(".step-drag-handle").drag_to(shown.nth(0), target_position={"x": 200, "y": 4})
    expect(page.get_by_text("Keep Blend after Mix, or change what Blend uses first.")).to_be_visible()
    expect(shown.nth(0)).to_have_attribute("data-step-id", mix["id"])  # back where it was
    steps = _steps(page, pid)
    assert float(steps["Mix"]["position"]) < float(steps["Blend"]["position"])


def test_steps_already_in_the_wrong_order_cannot_be_linked_in_a_circle(logged_in_page: Page):
    page = logged_in_page
    pid, mix, blend = _mix_and_blend(page)
    _as_saved_before(mix["id"], position=3000)
    # Mix now comes second, but Blend waits for it, so what Blend makes isn't offered.
    _open_inputs(page, pid, mix["id"], 0)
    page.locator("#input-tab-previous-output").click()
    expect(page.locator("#guided-previous-outputs-container")).to_contain_text("No previous step outputs available")

    _open_inputs(page, pid, blend["id"], 1)
    expect(page.locator(PROBLEM)).to_contain_text("Mix makes Strained base, but it now comes after this step.")
    _stays_on_inputs(page, "Move Mix back before it or remove this input.")
    _change(page, pid, mix["id"], position=1000)
    page.reload()
    _arrived(page, "inputs", INPUTS, 1)
    expect(page.locator(PROBLEM)).to_have_count(0)
    _finish(page)
    assert _steps(page, pid)["Blend"]["inputs"] == blend["inputs"]


def test_a_circle_that_was_already_saved_can_be_opened_and_undone(logged_in_page: Page):
    page = logged_in_page
    pid, mix, blend = _mix_and_blend(page)
    _as_saved_before(mix["id"], position=3000, inputs=[_uses(blend["outputs"][0])])
    _open_inputs(page, pid, mix["id"], 1)
    expect(page.locator(PROBLEM)).to_contain_text("Blend makes Blended, but it needs what this step makes first.")
    _stays_on_inputs(page, "Remove this input.")
    page.locator(ROW).get_by_role("button", name="Remove").click()
    _finish(page)
    steps = _steps(page, pid)
    assert (steps["Mix"]["inputs"], steps["Blend"]["inputs"]) == ([], blend["inputs"])


def test_an_output_removed_while_a_step_is_drafted_has_to_be_replaced(logged_in_page: Page):
    page = logged_in_page
    pid = _process_with_two_outputs(page)
    mix = _steps(page, pid)["Mix"]
    _pick_750_ml_of_base(page, pid)
    _change(page, pid, mix["id"], outputs=mix["outputs"][1:])
    page.reload()
    _arrived(page, "inputs", INPUTS, 1)
    expect(page.locator(PROBLEM)).to_contain_text("No step makes Strained base any more.")
    _stays_on_inputs(page, "No step makes Strained base any more.")
    page.get_by_label("Use instead").select_option(label="Step 1: Spent juniper")
    expect(page.locator(PROBLEM)).to_have_count(0)
    expect(page.locator(f"{ROW} .guided-input-quantity")).to_have_value("750")  # what was typed is kept
    _next(page, "outputs")
    page.locator("#guided-outputs-list > div .guided-output-name").first.fill("Blended")
    _next(page, "evidence-and-prompts")
    _save_step(page)
    (saved,) = _steps(page, pid)["Blend"]["inputs"]
    assert (saved["source_output_id"], saved["name"]) == (mix["outputs"][1]["id"], "Spent juniper")
    assert (saved["quantity"], saved["unit"]) == (750, "mL")


def test_an_output_removed_just_before_saving_stops_the_save(logged_in_page: Page):
    page = logged_in_page
    pid = _process_with_two_outputs(page)
    mix = _steps(page, pid)["Mix"]
    _pick_750_ml_of_base(page, pid)
    _next(page, "outputs")
    page.locator("#guided-outputs-list > div .guided-output-name").first.fill("Blended")
    _next(page, "evidence-and-prompts")
    page.evaluate("window.createProcessFromGuidedFlow()")
    _arrived(page, "summary")
    _change(page, pid, mix["id"], outputs=mix["outputs"][1:])
    page.evaluate("window.savePendingStepFromFlowWizard()")
    expect(page.get_by_text("Go back to Inputs to change it.")).to_be_visible()
    assert list(_steps(page, pid)) == ["Mix"]
    page.goto(f"/core/flows/create/inputs?id={pid}")  # nothing typed is lost
    _arrived(page, "inputs", INPUTS, 1)
    expect(page.locator(f"{ROW} .guided-input-quantity")).to_have_value("750")
    expect(page.locator(PROBLEM)).to_be_visible()


def test_a_saved_link_to_another_workflow_is_pointed_out_and_kept(logged_in_page: Page):
    page = logged_in_page
    other = _steps(page, _process_with_two_outputs(page))["Mix"]["outputs"][0]
    pid = _process_with_two_outputs(page)
    linked = _uses(other, note="from the other workflow")
    sid = _add_step(page, pid, 2, "Blend", inputs=[linked])
    _open_inputs(page, pid, sid, 1)
    expect(page.locator(PROBLEM)).to_contain_text("If another workflow makes it, leave it as it is.")
    _finish(page)
    assert _steps(page, pid)["Blend"]["inputs"] == [linked]
