"""S2S 7.3h: with several sites, the planner picks one that has the paperwork and says why."""

from datetime import timedelta
from urllib.parse import urlsplit

import pytest

from app.core.db.models.organisation import Organisation
from app.core.db.models.site import Site
from app.core.db.repositories.feature_subscription_repo import FeatureSubscriptionRepository
from app.features.compliant.models.compliance_profile import ComplianceProfile
from app.features.compliant.models.food_registration import FoodRegistration, FoodRegistrationSite
from tests.features.planning import test_batches as fixtures
from tests.features.planning.test_site_choice import register

board_clients = fixtures.board_clients
demand_clients = fixtures.demand_clients
flask_app = fixtures.flask_app
payload = fixtures.payload
TODAY = fixtures.TODAY

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("width", [390, 1440])
def test_choose_for_me_plans_at_the_registered_site_and_a_picked_one_is_refused(db, board_clients, browser, width):
    client, org_id, output = board_clients[0]
    db.query(Organisation).filter(Organisation.id == org_id).one().multiple_sites_enabled = True
    FeatureSubscriptionRepository(db).grant(org_id, "multi_site")
    main = Site(org_id=org_id, name="Wellington", is_default=True)
    other = Site(org_id=org_id, name="Cromwell")
    db.add_all([main, other, ComplianceProfile(org_id=org_id, enabled=True, industry_module="nz_alcohol", settings={})])
    db.flush()
    register(db, org_id, other)
    db.commit()
    created = client.post(
        "/api/core/planner/demands",
        json=payload(output, reference="Site order", due_date=(TODAY + timedelta(days=2)).isoformat()),
    )
    assert created.status_code == 201, created.get_json()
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
        page.locator("[data-workflow-settings] summary").click()
        page.locator('[name="batch_quantity"]').fill("250")
        page.locator('[name="duration_minutes"]').fill("60")
        page.locator('[name="waiting_minutes"]').fill("2820")
        page.get_by_role("button", name="Save planning settings").click()
        page.get_by_text("Planning settings saved", exact=True).wait_for()

        site = page.locator("[data-plan-site]")
        assert site.locator("option").all_text_contents() == ["Choose for me", "Wellington", "Cromwell"]
        site.select_option(label="Wellington")
        page.get_by_role("button", name="Plan batches").click()
        page.get_by_text("Or plan it at Cromwell, which can make it", exact=False).wait_for()
        assert page.locator("[data-batch-id]").count() == 0

        site.select_option(label="Choose for me")
        page.get_by_role("button", name="Plan batches").click()
        page.get_by_text("Batches planned at Cromwell", exact=False).wait_for()
        card = page.locator("[data-batch-id]").first
        assert "Cromwell" in card.locator(".board-batch__meta").text_content()
        card.locator("summary").click()
        card.get_by_text(
            "Planned at Cromwell. No food registration covers manufacturing at Wellington", exact=False
        ).wait_for()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    finally:
        page.close()
        for model in (FoodRegistrationSite, FoodRegistration):  # they hold on to the business otherwise
            db.query(model).filter(model.org_id == org_id).delete(synchronize_session=False)
        db.commit()
