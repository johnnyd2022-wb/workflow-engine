"""An admin lets Google stand in for the code, from Settings, and takes it back (S2S-GOOGLE-2FA)."""

import uuid

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import assert_clean_page, attach_probe, login_through_ui

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("width,height", [(1280, 800), (390, 844)])
def test_an_admin_trusts_google_for_their_domain_and_takes_it_back(browser, app_url, fresh_user, width, height):
    from app.core.db import db_session
    from app.core.db.models.user import User, UserRole
    from app.core.db.models.user_identity import UserIdentity

    admin = fresh_user(role=UserRole.ADMIN)
    context = browser.new_context(
        base_url=app_url, ignore_https_errors=True, viewport={"width": width, "height": height}
    )
    page = context.new_page()
    attach_probe(page)
    try:
        login_through_ui(page, admin["email"], admin["password"])
        db = db_session()
        user = db.query(User).filter_by(id=uuid.UUID(admin["user_id"])).one()
        user.two_factor_enabled = True  # after signing in: the code itself is not what this is about
        db.add(
            UserIdentity(
                org_id=user.org_id,
                user_id=user.id,
                provider="google",
                subject=uuid.uuid4().hex,
                email_at_link="ana@maker.test",
            )
        )
        db.commit()

        page.goto("/core/settings?google=linked")
        card = page.get_by_role("region", name="Google as the second step")
        expect(card).to_contain_text("Off.")
        trust = card.get_by_role("button", name="Trust Google for @maker.test")
        card.get_by_label("Confirm your password").fill(admin["password"])
        trust.click()  # the browser holds the form until the box is ticked
        expect(card).to_contain_text("Off.")
        card.get_by_role("checkbox").check()
        trust.click()
        expect(card).to_contain_text("On for @maker.test.")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

        card.get_by_role("button", name="Ask for a code again").click()
        expect(card).to_contain_text("Off.")
        assert_clean_page(page)
    finally:
        context.close()
