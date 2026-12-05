"""Quick re-shoot of the Customs settings page only."""
from scenarios import LAYOUTS, _open  # noqa: F401
from ui_shots import DESKTOP, LAPTOP, PHONE, shot


def settings_quick(page, out):
    for name, vp in (("desktop", DESKTOP), ("laptop", LAPTOP), ("phone", PHONE)):
        _open(page, "settings", vp)
        shot(page, out, f"settings-{name}")
    _open(page, "settings", LAPTOP, dark=True)
    shot(page, out, "settings-laptop-dark")
