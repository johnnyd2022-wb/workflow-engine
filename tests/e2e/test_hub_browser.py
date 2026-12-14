"""Producer Hub in a real browser (spec producer-hub AC35, AC40).

Two businesses, each in its own browser context, signed in through the landing page:
create an offer and request it, post and comment, message, RSVP, block, and check that
member-written markup renders as text. One flow runs at phone size through the dock.
"""

from __future__ import annotations

import re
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
        page.hub_email = u["email"]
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


def test_publisher_links_stock_and_buyer_sees_only_the_chosen_availability(two_members, db):
    from app.core.db.models.user import User
    from tests.costing_helpers import lot
    from tests.product_outputs import declare_output

    seller, buyer = two_members
    org_id = db.query(User.org_id).filter_by(email=seller.hub_email).scalar()
    output = declare_output(db, org_id, "Ridge Gin 700ml")
    lot(db, org_id, "Back room", 3, "bottles", inventory_type="final_product", source_output_id=output)
    db.commit()
    seller.set_viewport_size({"width": 390, "height": 844})
    seller.goto("/hub/offers/new")
    seller.locator("select[name=product_output_id]").select_option(str(output))
    expect(seller.locator("input[name=product_name]")).to_have_value("Ridge Gin 700ml")
    expect(seller.locator("input[name=quantity_available]")).to_be_hidden()
    seller.locator("input[name=title]").fill("Members special")
    seller.locator("input[name=price]").fill("35")
    seller.locator("[data-testid=hub-offer-save]").click()
    expect(seller.locator("h1")).to_have_text("Members special")
    buyer.goto(seller.url)
    expect(buyer.locator(".hub-facts")).to_contain_text("Low stock")
    expect(buyer.locator(".hub-facts")).not_to_contain_text("3 bottles")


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


def _api(page, method, path, body=None):
    return page.evaluate("([method, path, body]) => Hub.api(method, path, body ?? undefined)", [method, path, body])


def _grant_hub_admin(page):
    from uuid import UUID

    from app.core.db import db_session
    from app.features.hub.models import HubMember, HubPlatformAdmin

    member_id = UUID(_api(page, "GET", "/me")["id"])
    db = db_session()
    member = db.get(HubMember, member_id)
    db.add(HubPlatformAdmin(user_id=member.user_id, org_id=member.org_id, granted_by="test"))
    db.commit()


def test_ac20_load_older_messages_and_report_the_selected_message(two_members):
    first, second = two_members
    for page in (first, second):
        page.goto("/hub/messages")
    recipient = _api(second, "GET", "/me")
    conversation = _api(first, "POST", "/conversations", {"member_id": recipient["id"]})
    url = f"/conversations/{conversation['id']}/messages"
    original = _api(first, "POST", url, {"body": "The older message I want to report"})
    first.evaluate(
        """async ([url, count]) => {
          for (let i = 0; i < count; i++) await Hub.api('POST', url, {body: 'A newer message ' + i});
        }""",
        [url, 50],
    )

    second.goto(f"/hub/messages/{conversation['id']}")
    expect(second.get_by_text("A newer message 49", exact=True)).to_be_visible()
    expect(second.get_by_text(original["body"], exact=True)).to_have_count(0)
    second.get_by_role("button", name="Load older messages").click()
    message = second.locator("[data-hub-message]", has_text=original["body"])
    expect(message).to_be_visible()
    message.get_by_role("button", name="Report message").click()
    with second.expect_request("**/api/hub/reports") as sent:
        second.get_by_role("button", name="Send report").click()
    assert sent.value.post_data_json["target_id"] == original["id"]
    expect(second.locator("[data-hub-toast]")).to_contain_text("A Hub admin will take a look")


def test_ac37_business_and_published_story_link_to_each_other(two_members):
    producer, editor = two_members
    producer.goto("/hub/profile")
    editor.goto("/hub/profile")
    _grant_hub_admin(editor)
    business_id = _api(producer, "GET", "/business")["id"]
    story = _api(editor, "POST", "/stories", {"business_id": business_id, "title": "The makers of Ridge Gin"})
    url = f"/stories/{story['id']}"
    _api(editor, "POST", f"{url}/request-approval")
    _api(producer, "POST", f"{url}/decision", {"approve": True})
    _api(editor, "POST", f"{url}/publish")

    editor.goto(f"/hub/businesses/{business_id}")
    editor.get_by_role("link", name=story["title"]).click()
    editor.wait_for_url(f"**/hub{url}")
    business_link = editor.get_by_role("link").and_(editor.locator(f'a[href="/hub/businesses/{business_id}"]'))
    business_link.click()
    editor.wait_for_url(f"**/hub/businesses/{business_id}")


def test_ac35_phone_pillar_navigation_and_group_actions_fit(two_members):
    page, _ = two_members
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto("/hub/groups")
    _grant_hub_admin(page)
    group = _api(page, "POST", "/groups", {"name": "Shared bottling", "category": "interest"})
    group_path = f"/groups/{group['id']}"
    _api(page, "PUT", f"{group_path}/membership")
    page.goto(f"/hub{group_path}")

    # Bar 2 is one row that scrolls sideways inside itself, never the page; Groups is scrolled into view.
    nav = page.get_by_role("navigation", name="Hub", exact=True)
    expect(nav.get_by_role("link", name="Groups")).to_have_attribute("aria-current", "page")
    expect(nav.get_by_role("link", name="Groups")).to_be_in_viewport()
    stories = nav.get_by_role("link", name="Stories")
    stories.scroll_into_view_if_needed()
    expect(stories).to_be_in_viewport()
    assert stories.bounding_box()["height"] >= 44
    assert page.locator("#sidebar").is_hidden(), "no bottom tab bar on Hub"
    dock = page.locator("[data-hub-dock]")
    for name in ("Post in group", "Leave group", "Archive"):
        button = dock.get_by_role("button", name=name)
        expect(button).to_be_visible()
        assert button.evaluate("el => el.scrollWidth <= el.clientWidth")
        assert button.locator("span").evaluate("el => el.scrollWidth <= el.clientWidth"), name
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


@pytest.mark.parametrize("size", [(1440, 900), (1280, 800), (390, 844)])
def test_ac42_hub_shell_replaces_topbar_without_changing_settings(two_members, size):
    """Hub's two bars replace the app's chrome: no top bar, no side rail on desktop, no tab bar on a phone."""
    page, _ = two_members
    phone = size[0] == 390
    page.set_viewport_size({"width": size[0], "height": size[1]})
    page.goto("/core/dashboard")
    legacy = page.locator(".bee-topbar-wrap > .main-header")
    rail = page.locator("#sidebar")
    expect(legacy).to_be_visible()
    expect(rail).to_be_visible()
    page.locator("a[data-nav-hub]").click()
    page.wait_for_url("**/hub")
    top = page.locator("[data-hub-top]")
    expect(top).to_be_visible()
    expect(legacy).to_be_hidden()
    expect(rail).to_be_hidden()
    assert page.locator("[data-hub-root]").bounding_box()["y"] < 2, "the glass runs edge to edge"
    bar = top.bounding_box()
    assert 10 <= bar["y"] <= 20, "bar 1 floats clear of the top edge"
    root = page.locator("[data-hub-root]").bounding_box()
    assert bar["x"] - root["x"] >= 12 and root["x"] + root["width"] - bar["x"] - bar["width"] >= 12

    # Bar 1: the workspaces (Hub current) on desktop; bar 2 below it: Hub's sections (Feed current).
    workspaces = top.get_by_role("navigation", name="Workspaces")
    sections = page.get_by_role("navigation", name="Hub", exact=True)
    expect(sections.get_by_role("link", name="Feed")).to_have_attribute("aria-current", "page")
    assert sections.bounding_box()["y"] > bar["y"] + bar["height"]
    expect(top.locator("[data-hub-nav]")).to_have_count(0)
    if phone:
        expect(workspaces).to_be_hidden()
    else:
        expect(workspaces.get_by_role("link", name="Hub")).to_have_attribute("aria-current", "page")
        expect(workspaces.get_by_role("link", name="Home")).to_be_visible()

    settings = top.get_by_role("link", name="Settings")
    icon = settings.bounding_box()
    assert icon["width"] >= 44 and icon["height"] >= 44
    settings.click()
    page.wait_for_url("**/core/settings")
    expect(legacy).to_be_visible()
    expect(top).to_have_count(0)
    expect(rail).to_be_visible()
    if size[0] > 768:
        expect(page.locator(".sidebar .nav-item--settings")).to_be_visible()


def test_hub_phone_switches_workspace_from_the_top_bar(two_members):
    page, _ = two_members
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto("/hub")
    switch = page.locator("[data-hub-top]").get_by_role("button", name=re.compile("Switch workspace"))
    box = switch.bounding_box()
    assert box["height"] >= 44
    expect(switch).to_have_attribute("aria-expanded", "false")
    switch.click()
    sheet = page.get_by_role("dialog", name="Switch workspace")
    expect(sheet).to_be_visible()
    expect(switch).to_have_attribute("aria-expanded", "true")
    page.wait_for_timeout(400)  # let the rise animation finish
    sheet_box = sheet.bounding_box()
    assert abs(sheet_box["y"] + sheet_box["height"] - 844) < 2, "dialogs are bottom sheets"
    workspaces = sheet.get_by_role("navigation", name="Workspaces")
    here = workspaces.get_by_role("link", name="Hub")
    expect(here).to_have_attribute("aria-current", "page")
    expect(here).to_be_focused()
    for link in workspaces.get_by_role("link").all():
        assert link.bounding_box()["height"] >= 44
    page.keyboard.press("Escape")
    expect(sheet).to_be_hidden()
    expect(switch).to_have_attribute("aria-expanded", "false")

    switch.click()
    workspaces.get_by_role("link", name="Home").click()
    page.wait_for_url("**/core/dashboard")
    expect(page.locator("[data-hub-top]")).to_have_count(0)
    expect(page.locator("#sidebar")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_ac44_open_conversation_receives_new_message_without_reload(two_members):
    sender, recipient = two_members
    for page in (sender, recipient):
        page.goto("/hub/messages")
    member_id = _api(recipient, "GET", "/me")["id"]
    conversation = _api(sender, "POST", "/conversations", {"member_id": member_id})
    url = f"/hub/messages/{conversation['id']}"
    requested = []
    recipient.on("request", lambda r: requested.append(r.url) if r.method == "GET" else None)
    recipient.goto(url)
    expect(recipient.get_by_text("Say hello.", exact=True)).to_be_visible()
    sender.goto(url)
    sender.get_by_role("textbox", name="Write a message").fill("An update for your open conversation")
    sender.get_by_role("button", name="Send", exact=True).click()
    expect(recipient.get_by_text("An update for your open conversation", exact=True)).to_be_visible(timeout=15_000)
    assert sum("/api/hub/updates" in path for path in requested) >= 2
    assert sum(f"/api/hub/conversations/{conversation['id']}" in path for path in requested) == 1
    assert not any("/api/hub/unread" in path for path in requested)


def test_ac45_post_and_comment_anonymously_from_hub(two_members):
    author, reader = two_members
    author.goto("/hub")
    author.get_by_test_id("hub-new-post").click()
    author.get_by_test_id("hub-post-body").fill("Question for the bottling crew")
    author.get_by_label("Post anonymously").check()
    author.get_by_test_id("hub-post-submit").click()
    own_post = author.locator("article", has_text="Question for the bottling crew")
    expect(own_post.get_by_text("Posted anonymously (only you and moderators can see it's you)")).to_be_visible()

    reader.goto("/hub")
    post = reader.locator("article", has_text="Question for the bottling crew")
    expect(post.get_by_text("Anonymous member", exact=True)).to_be_visible()
    expect(post.locator('a[href^="/hub/members/"]')).to_have_count(0)
    post.get_by_test_id("hub-comments-toggle").click()
    post.get_by_test_id("hub-comment-input").fill("A note from the cellar")
    post.get_by_label("Post anonymously").check()
    post.get_by_test_id("hub-comment-send").click()
    comment = post.locator(".hub-comment", has_text="A note from the cellar")
    expect(comment.get_by_text("Anonymous member", exact=True)).to_be_visible()

    post.get_by_role("button", name="More actions", exact=True).first.click()
    post.get_by_role("menuitem", name="Block anonymous member").click()
    reader.get_by_role("button", name="Block", exact=True).click()
    expect(post).to_have_count(0)


def test_ac43_public_story_can_copy_and_call_native_share(two_members):
    producer, editor = two_members
    producer.goto("/hub/profile")
    editor.goto("/hub/profile")
    _grant_hub_admin(editor)
    business_id = _api(producer, "GET", "/business")["id"]
    story = _api(
        editor,
        "POST",
        "/stories",
        {"business_id": business_id, "title": "A story worth sharing", "visibility": "public"},
    )
    url = f"/stories/{story['id']}"
    _api(editor, "POST", f"{url}/request-approval")
    _api(producer, "POST", f"{url}/decision", {"approve": True})
    _api(editor, "POST", f"{url}/publish")
    editor.set_viewport_size({"width": 390, "height": 844})
    editor.add_init_script(
        """Object.defineProperties(navigator, {
          share: {value: async (data) => { window.storyShared = data; }},
          clipboard: {value: {writeText: async (url) => { window.storyCopied = url; }}}
        });"""
    )
    editor.goto(f"/stories/{story['slug']}")
    editor.get_by_role("button", name="Copy link", exact=True).click()
    expect(editor.get_by_role("status")).to_have_text("Link copied.")
    canonical = editor.locator('link[rel="canonical"]').get_attribute("href")
    assert editor.evaluate("window.storyCopied") == canonical
    editor.get_by_role("button", name="Share", exact=True).click()
    assert editor.evaluate("window.storyShared") == {"title": "A story worth sharing", "url": canonical}


def test_ac44_pulse_hints_refresh_one_authorised_stream_and_unmount(two_members):
    """Keep the real Pulse client, Hub APIs and page. Drive only the SSE transport and its ticket."""
    sender, recipient = two_members
    sender.goto("/hub/messages")
    recipient.goto("/hub/messages")
    member = _api(recipient, "GET", "/me")["id"]
    topic = f"user:{member}"
    conversation = _api(sender, "POST", "/conversations", {"member_id": member})
    url = f"/hub/messages/{conversation['id']}"
    recipient.route(
        "**/api/realtime/ticket",
        lambda route: route.fulfill(
            json={"enabled": True, "topics": [topic], "url": "https://rt.example.test", "ticket": "test"}
        ),
    )
    recipient.add_init_script("""
        window.EventSource = class extends EventTarget {
          constructor() {
            super();
            window.stream = this;
            setTimeout(() => this.onopen(), 0);
          }
          close() { this.closed = true; }
          hint(kind, topic) {
            this.dispatchEvent(new MessageEvent(kind, {data: JSON.stringify({kind, topic, ids: []})}));
          }
        };
    """)
    recipient.goto(url)
    expect(recipient.get_by_text("Say hello.", exact=True)).to_be_visible()
    recipient.wait_for_function("window.Pulse.available()")
    _api(sender, "POST", f"/conversations/{conversation['id']}/messages", {"body": "Arrived by hint"})
    recipient.evaluate("topic => window.stream.hint('hub.message', topic)", topic)
    expect(recipient.get_by_text("Arrived by hint", exact=True)).to_be_visible(timeout=3000)
    expect(recipient.locator("[data-hub-unread-notifications]")).to_have_text("1")
    _api(recipient, "POST", "/notifications/read", {})
    recipient.evaluate("topic => window.stream.hint('hub.notification', topic)", topic)
    expect(recipient.locator("[data-hub-unread-notifications]")).to_be_hidden(timeout=3000)
    recipient.locator("[data-hub-root]").dispatch_event("htmx:beforeCleanupElement")
    assert recipient.evaluate("window.stream.closed && window.Pulse.status() === 'idle'")
