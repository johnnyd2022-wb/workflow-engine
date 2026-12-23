"""The board says when a batch counts on another workflow's output, and when it's short of it."""

from __future__ import annotations

from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from tests.features.planning import test_intermediates as intermediates
from tests.features.planning import test_material_adapter as fixtures

board_clients = fixtures.board_clients
base_board_clients = fixtures.base_board_clients
demand_clients = fixtures.demand_clients
flask_app = fixtures.flask_app
pytestmark = pytest.mark.e2e


def test_phone_shows_what_a_batch_waits_for_and_who_makes_what_is_short(db, board_clients, browser):
    client, org_id, gin = board_clients[0]
    still = intermediates.add_still(db, org_id, gin)
    intermediates._ready(still)
    intermediates._plan(still, still.gin, 500)
    intermediates._plan(still, still.spirit, 100)
    db.commit()
    page = browser.new_page(viewport={"width": 390, "height": 844})

    def proxy(route):
        request = route.request
        parsed = urlsplit(request.url)
        if parsed.netloc != "planner.test":
            route.abort()
            return
        response = client.open(
            parsed.path + ("?" + parsed.query if parsed.query else ""),
            method=request.method,
            data=request.post_data,
            headers={"Content-Type": request.headers.get("content-type", "application/json")},
        )
        route.fulfill(status=response.status_code, body=response.data, headers={"Content-Type": response.content_type})

    page.route("**/*", proxy)
    try:
        page.goto("https://planner.test/core/planner/board")
        expect(page.locator(".board-batch")).to_have_count(3)
        page.get_by_role("button", name="Check materials").click()
        waiting = page.locator(".board-batch", has_text="Waiting for 100 L of Neutral spirit from ORDER-600 · batch 1")
        expect(waiting).to_have_count(1)
        waiting.locator(".board-batch__details > summary").click()
        expect(waiting.get_by_role("button", name="Start batch")).to_be_disabled()
        short = page.get_by_text(
            "Short of Neutral spirit: 100 L · made by Distil spirit, plan it on the Planner", exact=True
        )
        expect(short).to_have_count(1)
        assert str(still.spirit) not in page.locator("[data-board-root]").inner_text()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

        page.goto("https://planner.test/core/planner")
        need = page.locator(".planner-row", has_text="Needed by 2 planned batches")
        expect(need).to_have_count(1)
        expect(need.locator(".planner-source")).to_have_text("Ingredient")
        expect(need).to_contain_text("planned as one need, not added together")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    finally:
        page.close()
