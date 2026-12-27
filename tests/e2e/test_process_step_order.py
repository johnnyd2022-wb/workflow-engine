"""A recipe with ten or more steps keeps its order on every page that shows or changes it (WB
BUG-WIZARD-STEP-ORDER-AS-TEXT). Positions are thousands: read as text, step 10 (10000) comes before step 2."""

import uuid

import pytest
from playwright.sync_api import Page, expect

from tests.e2e.conftest import csrf_headers
from tests.e2e.test_process_step_edit_round_trip import _arrived, _next
from tests.e2e.test_process_wizard_flow import _create_process_with_step

pytestmark = pytest.mark.e2e


def _twelve_steps(page: Page) -> tuple[str, dict[str, str]]:
    """Steps "Mix" (the first), then "Stage 2" to "Stage 12"."""
    pid, first = _create_process_with_step(page, f"E2E Order {uuid.uuid4().hex[:8]}")
    ids = {"Mix": first}
    for number in range(2, 13):
        output = {"id": str(uuid.uuid4()), "name": f"Made {number}", "quantity": 1, "unit": "L"}
        made = page.request.post(
            f"/api/core/processes/{pid}/steps",
            headers=csrf_headers(page),
            data={"step_number": number, "name": f"Stage {number}", "outputs": [output]},
        )
        assert made.ok, made.text()
        ids[f"Stage {number}"] = made.json()["id"]
    return pid, ids


def _saved_order(page: Page, pid: str) -> list[tuple[str, float]]:
    steps = page.request.get(f"/api/core/processes/{pid}").json()["steps"]
    return sorted(((step["name"], float(step["position"])) for step in steps), key=lambda step: step[1])


def _review(page: Page, pid: str, sid: str) -> None:
    """Open a saved step in the wizard and go through to its summary."""
    page.goto(f"/core/flows/create/step-name?id={pid}&edit={sid}")
    _arrived(page, "step-name")
    for slug in ("inputs", "outputs", "evidence-and-prompts"):
        _next(page, slug)
    page.evaluate("window.createProcessFromGuidedFlow()")
    _arrived(page, "summary")


@pytest.mark.parametrize(
    ("url", "cards"),
    [("/core/flows?id={}", "#steps-container"), ("/core/flows/create/next-steps?id={}", "#next-steps-steps-container")],
    ids=["workflow page", "wizard's last page"],
)
def test_twelve_steps_stay_in_order_through_a_drag_and_an_edit(logged_in_page: Page, url: str, cards: str):
    page = logged_in_page
    page.set_viewport_size({"width": 1440, "height": 2400})  # every step on screen, to drag past them
    pid, ids = _twelve_steps(page)
    before = ["Mix", *(f"Stage {number}" for number in range(2, 13))]
    title = page.locator("#flow-compliance-panel")

    _review(page, pid, ids["Stage 10"])
    expect(title).to_contain_text("Step 10 — Stage 10")
    page.evaluate("window.savePendingStepFromFlowWizard()")
    page.wait_for_url("**/create/next-steps?*")
    assert _saved_order(page, pid) == [(name, 1000 * place) for place, name in enumerate(before, 1)]

    page.goto(url.format(pid))
    shown = page.locator(f"{cards} .step-card")
    ordered = [ids[name] for name in before]
    expect(shown).to_have_count(12)
    assert shown.evaluate_all("cards => cards.map(card => card.dataset.stepId)") == ordered
    with page.expect_response("**/steps/reorder") as reorder:
        shown.nth(11).locator(".step-drag-handle").drag_to(shown.nth(1), target_position={"x": 200, "y": 4})
    assert reorder.value.ok
    after = ["Mix", "Stage 12", *(f"Stage {number}" for number in range(2, 12))]
    places = [(name, 1000 * place) for place, name in enumerate(after, 1)]
    assert _saved_order(page, pid) == places

    page.reload()
    expect(shown).to_have_count(12)
    assert shown.evaluate_all("cards => cards.map(card => card.dataset.stepId)") == [ids[name] for name in after]
    _review(page, pid, ids["Stage 9"])
    expect(title).to_contain_text("Step 10 — Stage 9")
    page.evaluate("window.savePendingStepFromFlowWizard()")
    page.wait_for_url("**/create/next-steps?*")
    assert _saved_order(page, pid) == places

    page.goto(f"/core/flows/create/summary?id={pid}")  # with nothing being edited, the last step
    expect(title).to_contain_text("Step 12 — Stage 11")

    # A batch takes the steps in the same order.
    assert page.request.put(f"/api/core/processes/{pid}", headers=csrf_headers(page), data={"is_draft": False}).ok
    batch = page.request.post("/api/core/executions", headers=csrf_headers(page), data={"process_id": pid})
    assert batch.ok, batch.text()
    execution = page.request.get(f"/api/core/executions/{batch.json()['id']}/with-process").json()["execution"]
    recorded = sorted(execution["execution_steps"], key=lambda step: step["step_number"])
    assert [step["step_id"] for step in recorded] == [ids[name] for name in after]
