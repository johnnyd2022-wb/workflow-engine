"""The Tasks page (/core/tasks) as Production and as Admin: a Sales task without, and with, its details."""

from datetime import date, timedelta
from uuid import UUID

import pytest
from playwright.sync_api import expect

from app.core.db.models.user import UserRole
from tests.e2e.conftest import attach_probe, login_through_ui

pytestmark = pytest.mark.e2e

TITLE, NOTES = "Call Harbour Bottle Store", "Mere wants 10% off the next pallet"
MINE = "Taste the Harbour sample"


@pytest.mark.parametrize("role", [UserRole.PRODUCTION, UserRole.ADMIN], ids=lambda r: r.value)
def test_the_board_names_a_sales_task_only_with_sales_access(browser, app_url, fresh_user, db, role):
    from app.core.db.models.core_task import CoreTask
    from app.features.crm.models.crm_task import CRMTask
    from app.features.crm.models.xero_contact import XeroContact

    _ = XeroContact
    user = fresh_user(role)
    org_id, late = UUID(user["org_id"]), date.today() - timedelta(days=3)
    db.add(CRMTask(org_id=org_id, title=TITLE, description=NOTES, due_date=late))
    db.add(CRMTask(org_id=org_id, title=MINE, due_date=late, assigned_to_user_id=UUID(user["user_id"])))
    db.add(CoreTask(org_id=org_id, title="Clean the still", due_date=late))
    db.commit()

    context = browser.new_context(base_url=app_url, ignore_https_errors=True, viewport={"width": 390, "height": 844})
    page = context.new_page()
    attach_probe(page)
    try:
        login_through_ui(page, user["email"], user["password"])
        page.goto("/core/tasks")
        cards = page.locator(".core-tasks__card")
        expect(cards).to_have_count(3)
        search = page.locator(".core-tasks input[type=search], .core-tasks [x-model='searchQuery']").first
        sees_sales = role == UserRole.ADMIN

        # Neither the title nor the notes can be found by searching for them.
        for words in (TITLE, NOTES):
            search.fill(words)
            expect(cards).to_have_count(1 if sees_sales else 0)
        search.fill("")
        expect(cards).to_have_count(3)

        # The filter and the lane count still include it.
        page.locator(".core-tasks [x-model='sourceFilter']").select_option("crm")
        expect(cards).to_have_count(2)
        expect(page.locator(".core-tasks__lane-count").first).to_have_text("2")
        expect(cards.filter(has_text=MINE)).to_have_count(1)  # assigned to them: they can read it

        card = cards.filter(has_text=TITLE if sees_sales else "A sales task")
        expect(card).to_have_count(1)
        expect(card).to_contain_text(f"Overdue · {late.isoformat()}")
        expect(card).to_contain_text("Unassigned")
        card.click()
        if sees_sales:
            page.wait_for_url("**/crm/tasks?task_id=*")
        else:
            assert "Harbour Bottle" not in page.locator("#page-content").inner_text()
            page.wait_for_timeout(500)  # a click that navigates would have left by now
            assert "/crm/" not in page.url and "null" not in page.url
            expect(card).to_be_visible()
    finally:
        context.close()
