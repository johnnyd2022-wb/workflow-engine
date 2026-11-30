"""IMG-COMPLIANT screenshot scenarios: product images on the Compliance pages.

    env -u ENVIRONMENT uv run python scripts/ui_shots.py shoot OUT \
        --scenarios .agents/reports/img_compliant/scenarios.py
"""

from ui_shots import DESKTOP, LAPTOP, PHONE, settle, shot

PAGES = {
    "settings": ("/compliant/nz-alcohol/customs/settings", "[data-excise-products] form, [data-excise-products] p"),
    "entry": ("/compliant/nz-alcohol/customs", "[data-excise-draft] *, .customs-breakdown, .excise-head"),
    "stock": ("/compliant/nz-alcohol/customs/stock", "[data-stock-places] *"),
    "np3": ("/compliant/nz-alcohol/food-safety", "[data-np3-health-cards] *"),
}
LAYOUTS = {"desktop": DESKTOP, "laptop": LAPTOP, "phone": PHONE}


def _open(page, key, viewport, dark=False):
    url, ready = PAGES[key]
    page.set_viewport_size(viewport)
    page.goto("/compliant")
    page.evaluate("mode => localStorage.setItem('spa-theme', mode)", "dark" if dark else "light")
    settle(page, 200)
    page.goto(url)
    page.locator(ready).first.wait_for(state="attached", timeout=20000)
    settle(page, 700)
    for details in page.locator("details.customs-breakdown").all():
        details.evaluate("d => d.open = true")
    settle(page, 200)


def _all(page, out, key):
    for layout, viewport in LAYOUTS.items():
        _open(page, key, viewport)
        shot(page, out, f"{key}-{layout}")
        if layout == "desktop":
            shot(page, out, f"{key}-{layout}-full", full=True)
    for layout in ("desktop", "phone"):
        _open(page, key, LAYOUTS[layout], dark=True)
        shot(page, out, f"{key}-{layout}-dark")
        if layout == "phone":
            shot(page, out, f"{key}-{layout}-dark-full", full=True)
    page.evaluate("localStorage.setItem('spa-theme', 'light')")


def settings(page, out):
    _all(page, out, "settings")


def entry(page, out):
    _all(page, out, "entry")


def stock(page, out):
    _all(page, out, "stock")


def np3(page, out):
    _all(page, out, "np3")


def sidebar_collapsed(page, out):
    _open(page, "settings", DESKTOP)
    toggle = page.locator("[data-sidebar-toggle], .sidebar-toggle, [aria-label*='ollapse']").first
    if toggle.count():
        toggle.click()
        settle(page, 400)
    shot(page, out, "settings-desktop-collapsed")
    _open(page, "settings", LAPTOP)
    shot(page, out, "settings-laptop-collapsed")
