"""An open board follows the plan when a batch is finished elsewhere, without redrawing under a person."""

from __future__ import annotations

from datetime import timedelta
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from tests.features.planning import test_live_replan as live_tests

board_clients = live_tests.board_clients
base_board_clients = live_tests.base_board_clients
demand_clients = live_tests.demand_clients
flask_app = live_tests.flask_app
pytestmark = pytest.mark.e2e

# Stands in for app/ui/shared/pulse.js: keeps what the page asked to hear, so the test can say it happened.
PULSE = "window.heard = []; window.Pulse = {on: (topic, kind, fn) => { window.heard.push({topic, kind, fn}); return () => { window.heard = []; }; }};"


def test_the_open_board_refreshes_unless_a_card_is_in_use(db, board_clients, browser):
    client, org_id, output = board_clients[0]
    live_tests._plan(db, client, output)
    page = browser.new_page(viewport={"width": 1440, "height": 900})

    def proxy(route):
        parsed = urlsplit(route.request.url)
        if parsed.netloc != "planner.test":
            route.abort()
            return
        if parsed.path == "/ui/shared/pulse.js":
            route.fulfill(status=200, body=PULSE, headers={"Content-Type": "text/javascript"})
            return
        response = client.open(
            parsed.path + ("?" + parsed.query if parsed.query else ""),
            method=route.request.method,
            data=route.request.post_data,
            headers={"Content-Type": route.request.headers.get("content-type", "application/json")},
        )
        route.fulfill(status=response.status_code, body=response.data, headers={"Content-Type": response.content_type})

    page.route("**/*", proxy)
    try:
        page.goto("https://planner.test/core/planner/board")
        page.locator('[data-board-root][data-state="ready"]').wait_for()
        page.locator('[name="date"]').first.fill((live_tests.TODAY + timedelta(days=7)).isoformat())
        page.locator('[name="view"]').first.select_option("month")
        cards = page.locator(".board-batch")
        expect(cards).to_have_count(2)
        assert page.evaluate("heard.map(row => [row.topic, row.kind])") == [
            [f"org:{org_id}:planner", "planner.changed"]
        ]
        live_tests._finish_a_batch(db, client, org_id, output, 300)
        cards.first.locator(".board-batch__details > summary").click()
        page.evaluate("heard[0].fn({})")
        expect(page.locator("[data-board-notice]")).to_have_text("The plan has changed. Reload the page to see it.")
        expect(cards).to_have_count(2)
        cards.first.locator(".board-batch__details > summary").click()
        page.evaluate("heard[0].fn({})")
        expect(cards).to_have_count(1)
    finally:
        page.close()
