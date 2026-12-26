"""Keep a test module's ``TODAY`` right when the run crosses midnight.

Many modules read ``TODAY = date.today()`` once, as they load. CI runs for up to half an hour, so a run that crosses
midnight (UTC in CI: 1pm in New Zealand) compared yesterday with the app's today and turned main red. Before each test
``conftest.py`` calls ``roll``, which moves on every ``TODAY`` that was the day the run started.
"""

import sys
from datetime import date
from types import ModuleType

_day = date.today()


def move_on(modules: list[ModuleType], old: date, new: date) -> None:
    """Only a ``TODAY`` that is exactly ``old``: one a module fixed at another date stays."""
    for module in modules:
        held = vars(module).get("TODAY")
        if type(held) is date and held == old:
            module.TODAY = new


def roll() -> None:
    global _day
    now = date.today()
    if now == _day:
        return
    move_on([m for name, m in list(sys.modules.items()) if name.startswith("tests.") or "test_" in name], _day, now)
    _day = now
