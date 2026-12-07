"""NAMEID-SOURCEMAP-HISTORY: the Timeline's "Produced" cards show each item's own recorded
quantity, matched by output id, never by name.

Seeded by `build_same_name_outputs`: one step recorded two outputs both named "Gin" (10 and 4
bottles), an output recorded as "Tails" whose item is now "Heads & Tails" (7 L), and a legacy
"Old Gin" row with no output id. Before the fix the page searched the step's recorded outputs
for the item's name, so both Gin cards showed 10 bottles, the renamed item fell back to
current stock, and the legacy item borrowed the "Old Gin" row by name.
"""

from __future__ import annotations

from uuid import UUID

import pytest
from playwright.sync_api import expect

from tests.dag_traversal_helpers import build_same_name_outputs
from tests.e2e.conftest import assert_clean_page, attach_probe, login_through_ui

pytestmark = pytest.mark.e2e


@pytest.fixture()
def same_name_chain(browser, app_url, fresh_user):
    from app.core.db import db_session

    user = fresh_user()
    ids = build_same_name_outputs(db_session(), UUID(user["org_id"]))
    context = browser.new_context(base_url=app_url, ignore_https_errors=True)
    page = context.new_page()
    attach_probe(page)
    login_through_ui(page, user["email"], user["password"])
    try:
        yield page, ids
    finally:
        context.close()


def test_produced_cards_show_each_outputs_own_recorded_quantity(same_name_chain):
    page, ids = same_name_chain
    page.goto("/core/sourcemap")
    page.wait_for_load_state("networkidle")

    page.locator(".sm-browse-card", has_text="Spirit").first.click()
    expect(page.locator(".sm-impact-header__item-name")).to_have_text("Spirit")
    page.get_by_role("tab", name="Timeline").click()
    entry = page.locator(".sm-timeline-entry").first
    entry.locator(".sm-timeline-expand-btn").click()

    def card(item_id):
        return entry.locator(f'.sm-item-card[data-item-id="{item_id}"]')

    # Two outputs named Gin: told apart by label, each with its own recorded quantity.
    gin_a, gin_b = card(ids["gin_a"]), card(ids["gin_b"])
    expect(gin_a.locator(".sm-item-card__summary")).to_contain_text("10 bottles")
    expect(gin_b.locator(".sm-item-card__summary")).to_contain_text("4 bottles")
    names = {gin_a.locator(".sm-item-card__name").inner_text(), gin_b.locator(".sm-item-card__name").inner_text()}
    assert names == {"Gin (1 of 2)", "Gin (2 of 2)"}, names

    # Renamed output: found by id although the recorded row says "Tails".
    renamed = card(ids["renamed"])
    expect(renamed.locator(".sm-item-card__name")).to_have_text("Heads & Tails")
    expect(renamed.locator(".sm-item-card__summary")).to_contain_text("7 L")

    # Legacy record with no output id: shown as not linked, never matched by name.
    legacy = card(ids["legacy"])
    legacy.click()
    expect(legacy.locator(".sm-detail-grid")).to_contain_text("Not linked to a step output")
    expect(legacy.locator(".sm-detail-grid")).not_to_contain_text("3 bottles")
    expect(legacy.locator(".sm-item-card__summary")).to_contain_text("1 bottles in stock")

    # No UUID anywhere in the visible timeline.
    text = entry.inner_text()
    for item_id in ids.values():
        assert item_id not in text
    assert_clean_page(page)
