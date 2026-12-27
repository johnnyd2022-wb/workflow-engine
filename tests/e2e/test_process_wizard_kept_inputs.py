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


def _process_with_two_outputs(page: Page) -> str:
    pid, sid = _create_process_with_step(page, f"E2E Kept {uuid.uuid4().hex[:8]}")
    made = page.request.put(
        f"/api/core/processes/{pid}/steps/{sid}",
        headers=csrf_headers(page),
        data={
            "outputs": [
                {"id": str(uuid.uuid4()), "name": "Strained base", "quantity": 5, "unit": "L"},
                {"id": str(uuid.uuid4()), "name": "Spent juniper", "quantity": 0.4, "unit": "kg"},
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
