"""Saving a step again after its reply was lost adds it once (WB RECIPE-DRAFT-SAVE-LOSES-STEPS)."""

import pytest
from playwright.sync_api import Page, expect

from tests.e2e.test_process_step_edit_round_trip import _arrived, _next
from tests.e2e.test_process_wizard_kept_inputs import _process_with_two_outputs

pytestmark = pytest.mark.e2e


def _to_summary(page: Page, pid: str, name: str) -> None:
    page.goto(f"/core/flows/create/step-name?id={pid}")
    _arrived(page, "step-name")
    page.locator("#guided-step-name").fill(name)
    for to in ("inputs", "outputs", "evidence-and-prompts"):
        _next(page, to)
    page.evaluate("window.createProcessFromGuidedFlow()")
    _arrived(page, "summary")


def _save(page: Page) -> None:
    page.evaluate("window.savePendingStepFromFlowWizard()")


def _names(page: Page, pid: str) -> list[str]:
    return [step["name"] for step in page.request.get(f"/api/core/processes/{pid}").json()["steps"]]


def test_a_step_saved_again_after_a_lost_reply_is_added_once(logged_in_page: Page):
    page = logged_in_page
    pid = _process_with_two_outputs(page)
    _to_summary(page, pid, "Rest overnight")
    lost = []

    def lose_the_first_reply(route):
        if route.request.method != "POST" or lost:
            return route.continue_()
        lost.append(route.fetch().status)  # the server saved it
        return route.abort()

    page.route(f"**/api/core/processes/{pid}/steps", lose_the_first_reply)
    _save(page)
    expect(page.get_by_text("Could not save step")).to_be_visible()
    assert lost == [201]
    _save(page)
    page.wait_for_url("**/create/next-steps?*")
    assert _names(page, pid) == ["Mix", "Rest overnight"]
    expect(page.locator("#next-steps-steps-container").get_by_text("Rest overnight")).to_have_count(1)


def test_the_same_step_can_still_be_added_twice_on_purpose(logged_in_page: Page):
    page = logged_in_page
    pid = _process_with_two_outputs(page)
    for _ in range(2):
        _to_summary(page, pid, "Filter")
        _save(page)
        page.wait_for_url("**/create/next-steps?*")
    assert _names(page, pid) == ["Mix", "Filter", "Filter"]
