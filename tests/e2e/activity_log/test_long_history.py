"""A history longer than one page opens on the newest entries on every screen that shows one, says how
many older ones it left out, and loads them. And at phone width an Activity entry's text stays readable."""

import re
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from playwright.sync_api import expect
from sqlalchemy import func

from app.core.db import db_session
from app.core.db.models.entity_event import EntityEvent
from app.core.db.repositories.inventory_repo import InventoryRepository
from tests.e2e.conftest import assert_clean_page, attach_probe, login_through_ui
from tests.factories import ProcessFactory

pytestmark = pytest.mark.e2e

ITEM, WORKFLOW = "Juniper berries", "Dry gin"


def _plant(org_id, entity_type, entity_id, event_type, count, payload, diff=None):
    """`count` events a minute apart, the last an hour ago."""
    db = db_session()
    first = (db.query(func.max(EntityEvent.seq)).filter(EntityEvent.org_id == org_id).scalar() or 0) + 1
    start = datetime.now(UTC) - timedelta(minutes=60 + count)
    for i in range(count):
        db.add(
            EntityEvent(
                org_id=org_id,
                seq=first + i,
                event_type=event_type,
                entity_type=entity_type,
                entity_id=entity_id,
                actor_type="user",
                actor_label="ana@example.test",
                payload=payload(i),
                diff=diff,
                created_at=start + timedelta(minutes=i),
            )
        )
    db.commit()


@pytest.fixture
def signed_in(browser, app_url, fresh_user):
    """A page signed in to a business with one stock item, its creation recorded."""
    user = fresh_user()
    db, org_id = db_session(), UUID(user["org_id"])
    item = InventoryRepository(db).create_inventory_item(
        org_id, name=ITEM, quantity="4", unit="kg", inventory_type="raw_material"
    )
    db.commit()
    context = browser.new_context(base_url=app_url, ignore_https_errors=True)
    page = context.new_page()
    attach_probe(page)
    login_through_ui(page, user["email"], user["password"])
    yield page, org_id, item.id
    context.close()


def _loads_the_rest(history, first_line, last_line):
    """`history` is the open panel: the newest entry is there, the oldest only after asking for it."""
    rows = history.locator("ol > li")
    expect(rows).to_have_count(200, timeout=10_000)
    cut = "els => els.filter(e => e.scrollWidth > e.clientWidth + 1).map(e => e.textContent)"
    assert history.locator("ol [class*=__time]").evaluate_all(cut) == [], "every date fits its column"
    expect(history).to_contain_text(last_line)
    expect(history.get_by_text(first_line, exact=True)).to_have_count(0)
    expect(history.get_by_role("status")).to_have_text(re.compile(r"^\d+ older entries not shown$"))
    history.get_by_role("button", name="Show older").click()
    expect(history.get_by_text(first_line, exact=True)).to_have_count(1)
    assert rows.count() > 200
    expect(history.get_by_role("button", name="Show older")).to_have_count(0)


def test_a_stock_items_long_history(signed_in):
    page, org_id, item_id = signed_in
    _plant(
        org_id,
        "inventory_item",
        item_id,
        "inventory_item.quantity_adjusted",
        204,
        lambda i: {"quantity_before": i, "quantity_after": i + 1, "unit": "kg"},
    )
    oldest, newest = "Quantity adjusted 0 → 1 kg", "Quantity adjusted 203 → 204 kg"

    page.goto("/core/inventory/view")
    page.get_by_role("row", name=re.compile(ITEM)).get_by_role("button", name=ITEM).click()
    _loads_the_rest(page.get_by_role("dialog", name=ITEM).locator(".inv-audit-history__body"), oldest, newest)

    page.goto("/core/inventory/live")
    page.locator("[data-inv-group]", has_text=ITEM).click()
    _loads_the_rest(page.locator(".core2-inv-detail__history"), oldest, newest)

    page.goto("/core/sourcemap?tab=activity")
    entry = page.locator(".sm-act-entry", has_text="Quantity adjusted").first
    entry.get_by_role("button", name="Audit history").click()
    _loads_the_rest(page.get_by_role("dialog", name="Audit history"), oldest, newest)
    expect(page.locator(".sm-act-limit")).to_contain_text("Only the latest 200 entries")
    assert_clean_page(page)


def test_a_workflows_long_history(signed_in):
    page, org_id, _ = signed_in
    db = db_session()
    workflow_id = ProcessFactory(org_id=org_id, name=WORKFLOW).id
    db.commit()
    _plant(org_id, "process", workflow_id, "process.step_added", 204, lambda i: {"step": {"name": f"Step {i}"}})

    page.goto("/core/processes")
    page.get_by_role("button", name=f"View history for {WORKFLOW}").click()
    panel = page.locator("#pl-story-panel")
    expect(panel).to_contain_text("Step 203")
    newest, oldest = (panel.locator("ol > li", has_text=re.compile(rf"Step {n}\b")).first for n in (203, 0))
    newest_line = newest.locator(".pl-story-timeline__text").inner_text()
    oldest_line = newest_line.replace("203", "0")
    expect(oldest).to_have_count(0)
    _loads_the_rest(panel, oldest_line, newest_line)

    page.goto(f"/core/flows?id={workflow_id}")
    page.locator("#flows2-audit-log-heading").click()
    _loads_the_rest(page.locator("#flows2-audit-log-body"), oldest_line, newest_line)
    assert_clean_page(page)


def test_an_activity_entrys_text_keeps_its_width_on_a_phone(signed_in):
    """Its badge and two buttons left the text a column a few letters wide."""
    page, org_id, item_id = signed_in
    _plant(
        org_id,
        "inventory_item",
        item_id,
        "inventory_item.quantity_adjusted",
        1,
        lambda i: {
            "quantity_before": "36",
            "quantity_after": "24",
            "reason": "sales_fifo_consumption",
            "sale": {
                "product_name": "Shoreline Gin 700ml",
                "quantity_from_batch": "12",
                "batch_number": 7,
                "action": "sale",
            },
        },
        diff={"quantity": {"before": "36", "after": "24"}},
    )
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto("/core/sourcemap?tab=activity")
    entry = page.locator(".sm-act-entry", has_text="Shoreline Gin").first
    expect(entry.get_by_role("button", name=re.compile("Details"))).to_be_visible()
    text, body = (entry.locator(c).bounding_box() for c in (".sm-act-entry__summary", ".sm-act-entry__body"))
    assert text["width"] >= body["width"] - 1
    assert_clean_page(page)
