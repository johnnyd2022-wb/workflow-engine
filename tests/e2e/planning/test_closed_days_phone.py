"""S2S 7.3h: close the site for a day on the board; the batch moves off it, and the day says why."""

from datetime import timedelta
from urllib.parse import urlsplit

import pytest

from app.core.db.models.site import Site
from app.features.planning.batch_models import PlanningBatch, PlanningReplanEvent
from app.features.planning.capacity_models import PlanningCapacitySetting
from tests.features.planning import test_batches as fixtures

board_clients = fixtures.board_clients
demand_clients = fixtures.demand_clients
flask_app = fixtures.flask_app
TODAY = fixtures.TODAY

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("width", [390, 1440])
def test_closing_a_day_moves_the_batch_and_opening_it_again_clears_the_note(db, board_clients, browser, width):
    client, org_id, output = board_clients[0]
    db.add(Site(org_id=org_id, name="Main", is_default=True))
    db.commit()
    demand = fixtures.configure_http(db, client, output)
    client.post(f"/api/core/planner/demands/{demand['id']}/cancel", json={})
    demand = client.post(
        "/api/core/planner/demands",
        json=fixtures.payload(output, quantity="250", due_date=(TODAY + timedelta(days=3)).isoformat()),
    ).get_json()
    (batch,) = client.post(f"/api/core/planner/demands/{demand['id']}/plan", json={}).get_json()["batches"]
    visit = TODAY + timedelta(days=1)
    assert batch["proposed_start_date"] == visit.isoformat()
    page = browser.new_page(viewport={"width": width, "height": 844})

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
        page.locator("#board-view").select_option("month")
        page.locator("#board-date").fill(visit.isoformat())
        page.get_by_role("button", name="Show board").click()
        page.locator("[data-closed-days] summary").click()
        page.get_by_text("No closed days coming up.").wait_for()
        form = page.locator("[data-closed-day-form]")
        assert form.locator("[data-closed-day-site-field]").is_hidden(), "one site: nothing to choose"
        form.locator('[name="day"]').fill(visit.isoformat())
        form.locator('[name="reason"]').fill("Verification visit")
        form.get_by_role("button", name="Close this day").click()
        page.get_by_text("Day closed.", exact=False).wait_for()
        assert page.locator(".board-day__closed").all_text_contents() == ["Closed: Verification visit"]
        assert page.locator(".board-day[data-closed] [data-batch-id]").count() == 0
        page.locator("[data-replan-list]").get_by_text("(Verification visit)", exact=False).wait_for()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

        page.locator("[data-closed-day-list]").get_by_role("button", name="Open again").click()
        page.get_by_text("Day opened again.", exact=False).wait_for()
        assert page.locator(".board-day__closed").count() == 0
    finally:
        page.close()
        for model in (PlanningReplanEvent, PlanningBatch, PlanningCapacitySetting, Site):
            db.query(model).filter(model.org_id == org_id).delete(synchronize_session=False)
        db.commit()
