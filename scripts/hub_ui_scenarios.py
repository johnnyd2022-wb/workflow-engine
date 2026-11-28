"""Producer Hub screenshot scenarios for scripts/ui_shots.py (seed kind: hub).

    UI_SHOTS_HOME=~/.cache/workflow-engine-ui-shots/hub PYTEST_XDIST_WORKER=hub env -u ENVIRONMENT \\
        uv run python scripts/ui_shots.py shoot OUT --scenarios scripts/hub_ui_scenarios.py [names]

Each page is shot at desktop, laptop and phone, in light and dark (dark set through
localStorage and a reload, as base_spa reads it).
"""

from ui_shots import DESKTOP, LAPTOP, PHONE, settle, shot

LAYOUTS = (("desktop", DESKTOP), ("laptop", LAPTOP), ("phone", PHONE))


def _dark(page, on: bool):
    page.evaluate(
        "on => { try { on ? localStorage.setItem('spa-theme','dark') : localStorage.removeItem('spa-theme') } catch (e) {} }",
        on,
    )


def _first_href(page, list_path, selector):
    page.goto(list_path)
    settle(page, 600)
    return page.locator(selector).first.get_attribute("href")


def _all(page, out, name, path, *, full=False):
    for mode in ("light", "dark"):
        for label, size in LAYOUTS:
            page.set_viewport_size(size)
            _dark(page, mode == "dark")
            page.goto(path)
            settle(page, 700)
            shot(page, out, f"{name}-{label}-{mode}", full=full)
    _dark(page, False)


def feed(page, out):
    _all(page, out, "feed", "/hub")


def offers(page, out):
    _all(page, out, "offers", "/hub/offers")


def offer_detail(page, out):
    href = _first_href(page, "/hub/offers", "a[data-hub-offer]")
    _all(page, out, "offer", href)


def offer_form(page, out):
    _all(page, out, "offer-new", "/hub/offers/new")


def members(page, out):
    _all(page, out, "members", "/hub/members")


def member(page, out):
    href = _first_href(page, "/hub/members", ".hub-tiles a.hub-card")
    _all(page, out, "member", href)


def business(page, out):
    href = _first_href(page, "/hub/offers", "a[data-hub-offer]")
    page.goto(href)
    settle(page, 600)
    biz = page.locator("a[href^='/hub/businesses/']").first.get_attribute("href")
    _all(page, out, "business", biz)


def messages(page, out):
    _all(page, out, "messages", "/hub/messages")


def conversation(page, out):
    href = _first_href(page, "/hub/messages", "a.hub-list__item")
    _all(page, out, "conversation", href)


def groups(page, out):
    _all(page, out, "groups", "/hub/groups")


def group(page, out):
    href = _first_href(page, "/hub/groups", ".hub-tiles a.hub-h3")
    _all(page, out, "group", href)


def events_page(page, out):
    _all(page, out, "events", "/hub/events")


def event(page, out):
    href = _first_href(page, "/hub/events", "a.hub-list__item")
    _all(page, out, "event", href)


def stories_page(page, out):
    _all(page, out, "stories", "/hub/stories")


def story(page, out):
    href = _first_href(page, "/hub/stories", ".hub-tiles a.hub-card")
    _all(page, out, "story", href)


def public_story(page, out):
    page.goto("/hub/stories")
    settle(page, 600)
    page.locator(".hub-tiles a.hub-card").first.click()
    settle(page, 600)
    href = page.locator("a[href^='/stories/']").first.get_attribute("href")
    _all(page, out, "public-story", href)


def profile(page, out):
    _all(page, out, "profile", "/hub/profile")


def notifications(page, out):
    _all(page, out, "notifications", "/hub/notifications")


def moderation(page, out):
    _all(page, out, "moderation", "/hub/moderation")


def sheet(page, out):
    """The composer as a bottom sheet, opened from the phone dock and from the desktop bar."""
    for label, size in (("phone", PHONE), ("desktop", DESKTOP)):
        page.set_viewport_size(size)
        page.goto("/hub")
        settle(page, 700)
        target = "[data-testid='hub-new-post-dock']" if label == "phone" else "[data-testid='hub-new-post']"
        page.locator(target).click()
        page.wait_for_timeout(500)
        shot(page, out, f"sheet-composer-{label}")


def long_text(page, out):
    """A very long unbroken word and a long post must wrap inside their cards."""
    page.set_viewport_size(PHONE)
    page.goto("/hub")
    settle(page, 600)
    page.locator("[data-testid='hub-new-post-dock']").click()
    page.locator("[data-testid='hub-post-body']").fill(
        "Supercalifragilisticexpialidocious" * 4 + " " + "Long text. " * 60
    )
    page.locator("[data-testid='hub-post-submit']").click()
    settle(page, 700)
    shot(page, out, "long-text-phone")


def dashboard_with_hub(page, out):
    """A non-Hub page: the only change is the Hub tab (sidebar, phone tab bar)."""
    for label, size in LAYOUTS:
        page.set_viewport_size(size)
        page.goto("/core/dashboard")
        settle(page, 900)
        shot(page, out, f"dashboard-{label}")
