"""Wastage recorded after a count: the stocktake shows it and asks if it is the same bottles.

Set STOCKTAKE_SHOTS to a directory for screenshots.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from playwright.sync_api import expect

from app.core.db.models.inventory_item import InventoryItem
from tests.e2e.test_crm_contact_sync_ui import client, sales_page  # noqa: F401 -- fixture re-export
from tests.e2e.test_staff_site_stock_page import BASE, _clean_stock, _member, user  # noqa: F401 -- fixture re-export
from tests.e2e.test_stocktake_counted_again_page import gin  # noqa: F401 -- fixture re-export
from tests.test_crm import db, org  # noqa: F401 -- fixture re-export

pytestmark = pytest.mark.e2e
LAYOUTS = [(1440, 900), (1280, 800), (390, 844)]


def _asked(page, lot, width, height, theme, reason="Dropped a case moving it to the front of the store"):
    """Count 3 short, have 3 recorded as wastage, then resolve."""
    page.set_viewport_size({"width": width, "height": height})
    page.goto(f"{BASE}/core/stocktake")
    page.evaluate("theme => localStorage.setItem('spa-theme', theme)", theme)
    page.reload()
    page.get_by_role("button", name="Start stocktake").click()
    page.get_by_role("spinbutton", name="Counted Orris gin OG-7").fill("47")
    line = page.locator(".st-line", has_text="Orris gin")
    line.get_by_role("button", name="Save").click()
    expect(page.get_by_label("Reason", exact=True)).to_be_visible()
    status = page.evaluate(
        """async entry => (await fetch('/api/core/inventory/wastage', { method: 'POST', credentials: 'include',
            headers: { 'Content-Type': 'application/json',
                       'X-CSRFToken': document.querySelector('meta[name="csrf-token"]').content },
            body: JSON.stringify({ entries: [entry] }) })).status""",
        {"inventory_item_id": str(lot), "quantity_wasted": 3, "reason": reason},
    )
    assert status == 201
    page.get_by_label("Reason", exact=True).select_option("unexplained_loss")
    line.get_by_role("button", name="Resolve").click()
    page.wait_for_load_state("networkidle")
    return line


def _shoot(page, line, name):
    if shots := os.environ.get("STOCKTAKE_SHOTS"):
        line.evaluate("el => el.scrollIntoView({ block: 'center' })")
        page.wait_for_timeout(300)
        page.screenshot(path=str(Path(shots) / f"{os.environ.get('SHOT', 'after')}-{name}.png"))


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize(("width", "height"), LAYOUTS)
def test_the_same_bottles_are_counted_again(gin, sales_page, db, width, height, theme):  # noqa: F811
    page = sales_page
    line = _asked(page, gin, width, height, theme)
    _shoot(page, line, f"{width}-{theme}")
    question = line.get_by_role("group", name="Wastage recorded since you counted")
    expect(question).to_contain_text("3 bottles on")
    expect(question).to_contain_text("Dropped a case")
    expect(question).to_contain_text("Is it part of the 3 bottles short?")
    expect(question).to_be_in_viewport()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    question.get_by_role("button", name="Yes, count again").click()
    expect(line.get_by_role("alert")).to_contain_text("Count it again")
    expect(line.get_by_role("spinbutton", name="Counted Orris gin OG-7")).to_be_focused()
    _shoot(page, line, f"same-{width}-{theme}")
    line.get_by_role("button", name="Recount").click()
    expect(line).to_contain_text("Matches")
    db.expire_all()
    assert db.get(InventoryItem, gin).quantity == 47


@pytest.mark.parametrize(("width", "height"), LAYOUTS)
def test_a_separate_loss_carries_on_and_is_remembered(gin, sales_page, db, width, height):  # noqa: F811
    page = sales_page
    line = _asked(page, gin, width, height, "light")
    line.get_by_role("button", name="No, a separate loss").click()
    expect(page.locator("[data-st-message]")).to_have_text("Recorded.")
    expect(line).to_contain_text("separate from the wastage of 3 bottles on")
    _shoot(page, line, f"separate-{width}-light")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    db.expire_all()
    assert db.get(InventoryItem, gin).quantity == 44
