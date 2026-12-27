"""An input stays on the wizard's inputs step when the page is left and comes back, even when what it was
picked from can't be listed at that moment (WB BUG-WIZARD-LOSES-EARLIER-OUTPUT)."""

import uuid
from datetime import UTC, datetime

import pytest
from playwright.sync_api import Page, expect

from tests.e2e.conftest import csrf_headers
from tests.e2e.test_process_step_edit_round_trip import INPUTS, _arrived, _next, _save_step
from tests.e2e.test_process_wizard_flow import _assert_no_full_load, _create_process_with_step, _follow_link_in_page

pytestmark = pytest.mark.e2e


def _process_with_two_outputs(page: Page, second: str = "Spent juniper") -> str:
    pid, sid = _create_process_with_step(page, f"E2E Kept {uuid.uuid4().hex[:8]}")
    made = page.request.put(
        f"/api/core/processes/{pid}/steps/{sid}",
        headers=csrf_headers(page),
        data={
            "outputs": [
                {"id": str(uuid.uuid4()), "name": "Strained base", "quantity": 5, "unit": "L"},
                {"id": str(uuid.uuid4()), "name": second, "quantity": 0.4, "unit": "kg"},
            ]
        },
    )
    assert made.ok, made.text()
    return pid


def _add_both_earlier_outputs(page: Page, pid: str) -> None:
    page.goto(f"/core/flows/create/step-name?id={pid}")
    page.wait_for_load_state("networkidle")
    page.locator("#guided-step-name").fill("Blend")
    _next(page, "inputs")
    page.locator("#input-tab-previous-output").click()
    for name in ("Strained base", "Spent juniper"):
        page.locator("#guided-previous-outputs-container button", has_text=name).click()
    base = page.locator(f"{INPUTS} > div").first
    base.locator(".guided-input-name-display").click()
    base.locator(".guided-input-quantity").fill("3")


def _expect_both(page: Page) -> None:
    rows = page.locator(f"{INPUTS} > div")
    expect(rows).to_have_count(2)
    for row, (name, quantity, unit) in enumerate([("Strained base", "3", "L"), ("Spent juniper", "0.4", "kg")]):
        expect(rows.nth(row).locator(".guided-input-name-display")).to_have_text(name)
        expect(rows.nth(row).locator(".guided-input-quantity")).to_have_value(quantity)
        expect(rows.nth(row).locator(".guided-input-unit")).to_have_value(unit)
    # Both are taken, so neither is offered again.
    page.locator("#input-tab-previous-output").click()
    expect(page.locator("#guided-previous-outputs-container")).to_contain_text("All available outputs have been added")


@pytest.mark.parametrize("way", ["reload", "browser back", "in-page visit"])
def test_an_input_from_an_earlier_step_is_kept_and_saved(logged_in_page: Page, way: str):
    page = logged_in_page
    pid = _process_with_two_outputs(page)
    _add_both_earlier_outputs(page, pid)
    if way == "reload":
        page.clock.set_fixed_time(datetime.now(UTC))  # both rows come back in the same millisecond
        page.reload()
    elif way == "browser back":
        _next(page, "outputs")
        page.go_back()
        page.wait_for_url("**/create/inputs?*")
    else:
        page.goto("/core/flows")
        page.wait_for_load_state("networkidle")
        _follow_link_in_page(page, f"/core/flows/create/inputs?id={pid}")
        page.wait_for_url("**/create/inputs?*")
        _assert_no_full_load(page)
    _expect_both(page)

    # Removing one leaves the other, and offers it again.
    page.locator(f"{INPUTS} > div").nth(1).get_by_role("button", name="Remove").click()
    expect(page.locator(f"{INPUTS} > div .guided-input-name-display")).to_have_text(["Strained base"])
    expect(page.locator("#guided-previous-outputs-container button")).to_contain_text(["Spent juniper"])

    _next(page, "outputs")
    output = page.locator("#guided-outputs-list > div").first
    output.locator(".guided-output-name").fill("Blended")
    _next(page, "evidence-and-prompts")
    _save_step(page)
    steps = page.request.get(f"/api/core/processes/{pid}").json()["steps"]
    (saved,) = next(step for step in steps if step["name"] == "Blend")["inputs"]
    assert (saved["name"], saved["quantity"], saved["unit"]) == ("Strained base", 3, "L")
    base = next(step for step in steps if step["name"] != "Blend")["outputs"][0]
    assert saved["source_output_id"] == base["id"]


def test_editing_a_step_with_nothing_in_stock_keeps_its_stock_inputs(logged_in_page: Page):
    page = logged_in_page
    pid, sid = _create_process_with_step(page, f"E2E No stock {uuid.uuid4().hex[:8]}")
    kept = {"name": "Juniper", "quantity": 2, "unit": "kg", "is_variable": True, "requires_inventory_selection": True}
    url = f"/api/core/processes/{pid}/steps/{sid}"
    assert page.request.put(url, headers=csrf_headers(page), data={"inputs": [kept]}).ok
    page.goto(f"/core/flows/create/step-name?id={pid}&edit={sid}")
    page.wait_for_load_state("networkidle")
    _next(page, "inputs", INPUTS, 1)
    row = page.locator(f"{INPUTS} > div")
    expect(row.locator(".guided-input-name-display")).to_have_text("Juniper")
    expect(row.locator(".guided-input-quantity")).to_have_value("2")
    expect(row.locator(".guided-input-unit")).to_have_value("kg")
    _next(page, "outputs")
    _next(page, "evidence-and-prompts")
    _save_step(page)
    (step,) = page.request.get(f"/api/core/processes/{pid}").json()["steps"]
    assert step["inputs"] == [kept]


def test_editing_a_step_keeps_an_earlier_outputs_input_as_saved(logged_in_page: Page):
    """One in a unit the list doesn't offer, and one saved with no unit."""
    page = logged_in_page
    pid = _process_with_two_outputs(page)
    (first,) = page.request.get(f"/api/core/processes/{pid}").json()["steps"]
    base, spent = (output["id"] for output in first["outputs"])
    row = {"quantity": 2, "is_variable": True, "requires_inventory_selection": True}
    inputs = [
        {"name": "Strained base", "unit": "bottles", "source_output_id": base, **row},
        {"name": "Spent juniper", "unit": "", "source_output_id": spent, "note": "dried", **row},
    ]
    made = page.request.post(
        f"/api/core/processes/{pid}/steps",
        headers=csrf_headers(page),
        data={"step_number": 2, "name": "Blend", "inputs": inputs},
    )
    assert made.ok, made.text()
    page.goto(f"/core/flows/create/step-name?id={pid}&edit={made.json()['id']}")
    _next(page, "inputs", INPUTS, 2)
    page.reload()
    _arrived(page, "inputs", INPUTS, 2)
    _next(page, "outputs")
    _next(page, "evidence-and-prompts")
    _save_step(page)
    steps = page.request.get(f"/api/core/processes/{pid}").json()["steps"]
    assert next(step for step in steps if step["name"] == "Blend")["inputs"] == inputs


def _steps(page: Page, pid: str) -> dict[str, dict]:
    return {step["name"]: step for step in page.request.get(f"/api/core/processes/{pid}").json()["steps"]}


def _add_step(page: Page, pid: str, number: int, name: str, **fields) -> str:
    made = page.request.post(
        f"/api/core/processes/{pid}/steps",
        headers=csrf_headers(page),
        data={"step_number": number, "name": name, **fields},
    )
    assert made.ok, made.text()
    return made.json()["id"]


def _finish(page: Page) -> None:
    _next(page, "outputs")
    _next(page, "evidence-and-prompts")
    _save_step(page)


def test_a_picked_output_is_saved_with_its_link_and_reopens_as_one(logged_in_page: Page):
    page = logged_in_page
    pid = _process_with_two_outputs(page)
    (first,) = _steps(page, pid).values()
    base = first["outputs"][0]["id"]
    page.goto(f"/core/flows/create/step-name?id={pid}")
    _arrived(page, "step-name")
    page.locator("#guided-step-name").fill("Blend")
    _next(page, "inputs")
    page.locator("#input-tab-previous-output").click()
    page.locator("#guided-previous-outputs-container button", has_text="Strained base").click()
    row = page.locator(f"{INPUTS} > div")
    row.locator(".guided-input-quantity").fill("750")  # the output itself is 5 L
    row.locator(".guided-input-unit").select_option("mL")
    _next(page, "outputs")
    page.locator("#guided-outputs-list > div .guided-output-name").first.fill("Blended")
    _next(page, "evidence-and-prompts")
    _save_step(page)
    blend = _steps(page, pid)["Blend"]
    (saved,) = blend["inputs"]
    assert saved["source_output_id"] == base
    assert (saved["name"], saved["quantity"], saved["unit"]) == ("Strained base", 750, "mL")

    page.goto(f"/core/flows/create/step-name?id={pid}&edit={blend['id']}")
    _arrived(page, "step-name")
    _next(page, "inputs", INPUTS, 1)
    expect(row).to_have_attribute("data-input-type", "previous_output")  # not as stock
    expect(row.locator(".guided-input-quantity")).to_have_value("750")
    expect(row.locator(".guided-input-unit")).to_have_value("mL")
    _finish(page)
    assert _steps(page, pid)["Blend"]["inputs"] == [saved]


def test_a_reopened_input_is_not_offered_again_until_it_is_removed(logged_in_page: Page):
    page = logged_in_page
    pid = _process_with_two_outputs(page)
    (first,) = _steps(page, pid).values()
    base = first["outputs"][0]["id"]
    row = {"quantity": 2, "is_variable": True, "requires_inventory_selection": True}
    linked = {"name": "Strained base", "unit": "bottles", "source_output_id": base, **row}
    sid = _add_step(page, pid, 2, "Blend", inputs=[linked])
    page.goto(f"/core/flows/create/step-name?id={pid}&edit={sid}")
    _arrived(page, "step-name")
    _next(page, "inputs", INPUTS, 1)
    page.locator("#input-tab-previous-output").click()
    offered = page.locator("#guided-previous-outputs-container button span:first-child")
    expect(offered).to_have_text(["Step 1: Spent juniper"])
    page.locator(f"{INPUTS} > div").get_by_role("button", name="Remove").click()
    expect(offered).to_have_text(["Step 1: Strained base", "Step 1: Spent juniper"])
    offered.first.click()
    expect(offered).to_have_text(["Step 1: Spent juniper"])
    _finish(page)
    (saved,) = _steps(page, pid)["Blend"]["inputs"]
    assert (saved["source_output_id"], saved["quantity"], saved["unit"]) == (base, 5, "L")


def test_two_outputs_with_the_same_name_can_both_be_picked(logged_in_page: Page):
    page = logged_in_page
    pid = _process_with_two_outputs(page, second="Strained base")
    (first,) = _steps(page, pid).values()
    page.goto(f"/core/flows/create/step-name?id={pid}")
    _arrived(page, "step-name")
    page.locator("#guided-step-name").fill("Blend")
    _next(page, "inputs")
    page.locator("#input-tab-previous-output").click()
    offered = page.locator("#guided-previous-outputs-container button")
    expect(offered).to_have_count(2)
    offered.first.click()
    expect(offered).to_have_count(1)
    offered.first.click()
    expect(offered).to_have_count(0)
    page.locator(f"{INPUTS} > div").first.get_by_role("button", name="Remove").click()
    expect(offered).to_have_count(1)
    expect(offered).to_contain_text("L")
    offered.first.click()
    _next(page, "outputs")
    page.locator("#guided-outputs-list > div .guided-output-name").first.fill("Blended")
    _next(page, "evidence-and-prompts")
    _save_step(page)
    saved = _steps(page, pid)["Blend"]["inputs"]
    assert {row["source_output_id"] for row in saved} == {output["id"] for output in first["outputs"]}


def test_a_step_is_offered_only_the_steps_before_it(logged_in_page: Page):
    """Its own output, or a later one, would link the recipe in a circle. Ten steps, because the tenth's
    position sorts before the second's when read as text."""
    page = logged_in_page
    pid = _process_with_two_outputs(page)
    ids = {}
    for number in range(2, 12):
        output = {"id": str(uuid.uuid4()), "name": f"Made {number}", "quantity": 1, "unit": "L"}
        ids[number] = _add_step(page, pid, number, f"Stage {number}", outputs=[output])
    for number in (3, 10):
        page.goto(f"/core/flows/create/step-name?id={pid}&edit={ids[number]}")
        _arrived(page, "step-name")
        _next(page, "inputs")
        page.locator("#input-tab-previous-output").click()
        expect(page.locator("#guided-previous-outputs-container button span:first-child")).to_have_text(
            ["Step 1: Strained base", "Step 1: Spent juniper", *(f"Step {n}: Made {n}" for n in range(2, number))]
        )
