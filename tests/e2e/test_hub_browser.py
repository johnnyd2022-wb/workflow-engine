"""Producer Hub in a real browser (spec producer-hub AC35, AC40).

Two businesses, each in its own browser context, signed in through the landing page:
create an offer and request it, post and comment, message, RSVP, block, and check that
member-written markup renders as text. One flow runs at phone size through the dock.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import login_through_ui


def _entitle(org_id: str) -> None:
    from uuid import UUID

    from app.core.db import db_session
    from app.core.db.repositories.feature_subscription_repo import FeatureSubscriptionRepository

    FeatureSubscriptionRepository(db_session()).grant(UUID(org_id), "hub")


def _name(user: dict, first: str) -> None:
    from uuid import UUID

    from app.core.db import db_session
    from app.core.db.models.user import User

    db = db_session()
    db.get(User, UUID(user["user_id"])).first_name = first
    db.commit()


@pytest.fixture()
def two_members(browser, browser_context_args, fresh_user):
    users = []
    for first in ("Ana", "Bo"):
        u = fresh_user()
        _entitle(u["org_id"])
        _name(u, first)
        users.append(u)
    pages = []
    for u in users:
        context = browser.new_context(**browser_context_args)
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda e, errors=errors: errors.append(str(e)))
        login_through_ui(page, u["email"], u["password"])
        page.hub_errors = errors
        pages.append(page)
    yield pages
    for page in pages:
        assert page.hub_errors == [], page.hub_errors
        page.context.close()


def _sheet_submit(page):
    page.locator("[data-hub-sheet] button[type='submit']").click()


def test_hub_tab_and_offer_order_request(two_members):
    a, b = two_members
    a.goto("/core/dashboard")
    a.locator("a[data-nav-hub]").click()
    a.wait_for_url("**/hub")
    a.goto("/hub/offers/new")
    a.locator("input[name='title']").fill("Members save on Ridge Gin")
    a.locator("input[name='product_name']").fill("Ridge Gin 700ml")
    a.locator("input[name='price']").fill("38.50")
    a.locator("[data-testid='hub-offer-save']").click()
    a.wait_for_url("**/hub/offers/*")
    expect(a.locator("h1")).to_have_text("Members save on Ridge Gin")

    b.goto("/hub/offers")
    b.locator("a[data-hub-offer]", has_text="Members save on Ridge Gin").click()
    b.locator("[data-testid='hub-request-order']").click()
    b.locator("[data-testid='hub-order-qty']").fill("3")
    b.locator("[data-testid='hub-order-send']").click()
    expect(b.locator("[data-hub-toast]")).to_contain_text("Request sent")

    a.goto("/hub/offers?tab=received")
    expect(a.locator(".hub-card", has_text="Qty 3")).to_be_visible()


def test_post_comment_and_markup_renders_as_text(two_members):
    a, b = two_members
    a.goto("/hub")
    a.locator("[data-testid='hub-new-post']").click()
    a.locator("[data-testid='hub-post-body']").fill('Sharing a pallet? <img src=x onerror="window.pwned=1">')
    a.locator("[data-testid='hub-post-submit']").click()
    post = a.locator(".hub-post").first
    expect(post).to_contain_text('<img src=x onerror="window.pwned=1">')
    assert post.locator("img").count() == 0
    assert a.evaluate("window.pwned") is None

    b.goto("/hub")
    card = b.locator(".hub-post", has_text="Sharing a pallet?").first
    card.locator("[data-testid='hub-comments-toggle']").click()
    card.locator("[data-testid='hub-comment-input']").fill("Count us in")
    card.locator("[data-testid='hub-comment-send']").click()
    expect(card.locator(".hub-comment", has_text="Count us in")).to_be_visible()

    a.goto("/hub/notifications")
    expect(a.locator(".hub-list__item", has_text="commented on your post")).to_be_visible()


def test_direct_message(two_members):
    a, b = two_members
    a.goto("/hub/profile")  # creates Ana's member row
    b.goto("/hub/members")
    b.locator(".hub-tiles a.hub-card", has_text="Ana").click()
    b.locator("[data-testid='hub-message-member']").first.click()
    b.wait_for_url("**/hub/messages/*")
    b.locator("[data-testid='hub-dm-input']").fill("Kia ora Ana")
    b.locator("[data-testid='hub-dm-send']").click()
    expect(b.locator(".hub-msg--mine", has_text="Kia ora Ana")).to_be_visible()
    a.goto("/hub/messages")
    a.locator("a.hub-list__item", has_text="Bo").click()
    expect(a.locator(".hub-msg", has_text="Kia ora Ana")).to_be_visible()


def test_event_and_rsvp(two_members):
    import uuid

    a, b = two_members
    title = f"Tasting night {uuid.uuid4().hex[:6]}"
    a.goto("/hub/events")
    a.locator("[data-testid='hub-new-event']").click()
    a.locator("[data-testid='hub-event-title']").fill(title)
    start = (datetime.now(UTC) + timedelta(days=5)).strftime("%Y-%m-%dT%H:%M")
    a.locator("[data-testid='hub-event-start']").fill(start)
    a.locator("[data-testid='hub-event-save']").click()
    a.wait_for_url("**/hub/events/*")
    b.goto("/hub/events")
    b.locator("a.hub-list__item", has_text=title).click()
    b.locator("[data-testid='hub-rsvp-going']").click()
    expect(b.locator("[data-testid='hub-rsvp-going']")).to_have_attribute("aria-pressed", "true")
    going = b.locator(".hub-facts div", has=b.locator("dt", has_text="Going")).locator("dd")
    expect(going).to_have_text("1")


def test_block_hides_their_posts(two_members):
    a, b = two_members
    a.goto("/hub")
    a.locator("[data-testid='hub-new-post']").click()
    a.locator("[data-testid='hub-post-body']").fill("Post from Ana to be hidden")
    a.locator("[data-testid='hub-post-submit']").click()
    expect(a.locator(".hub-post", has_text="Post from Ana to be hidden")).to_be_visible()
    b.goto("/hub")
    card = b.locator(".hub-post", has_text="Post from Ana to be hidden").first
    card.get_by_role("button", name="More actions").click()
    card.get_by_role("menuitem", name="Block Ana").click()
    b.locator("[data-testid='hub-confirm-block']").click()
    expect(b.locator(".hub-post", has_text="Post from Ana to be hidden")).to_have_count(0)
    b.reload()
    expect(b.locator("[data-hub-feed]")).to_be_visible()
    expect(b.locator(".hub-post", has_text="Post from Ana to be hidden")).to_have_count(0)


def test_phone_dock_posts_and_no_sideways_scroll(two_members):
    a, _ = two_members
    a.set_viewport_size({"width": 390, "height": 844})
    a.goto("/hub")
    dock = a.locator("[data-testid='hub-new-post-dock']")
    expect(dock).to_be_visible()
    box = dock.bounding_box()
    assert box["y"] > 844 / 2, "the main action sits in the bottom half, in reach of the thumb"
    dock.click()
    sheet = a.locator("[data-hub-sheet]")
    expect(sheet).to_be_visible()
    a.wait_for_timeout(400)  # let the rise animation finish
    sheet_box = sheet.bounding_box()
    assert abs(sheet_box["y"] + sheet_box["height"] - 844) < 2, "dialogs are bottom sheets"
    a.locator("[data-testid='hub-post-body']").fill("From my phone")
    a.locator("[data-testid='hub-post-submit']").click()
    expect(a.locator(".hub-post", has_text="From my phone")).to_be_visible()
    assert a.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
