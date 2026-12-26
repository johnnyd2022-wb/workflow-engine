"""A run that crosses midnight still agrees with the app about what today is (CI-MIDNIGHT-UTC-TESTS)."""

import sys
from datetime import date, datetime, timedelta
from types import ModuleType

import pytest

from tests import midnight

TODAY = date.today()


def _module(today):
    module = ModuleType("tests.test_example")
    module.TODAY = today
    return module


def test_only_a_today_that_was_the_old_day_moves():
    old, new = date(2026, 12, 26), date(2026, 12, 27)
    fixed, moment = date(2026, 9, 1), datetime(2026, 12, 26)
    modules = [_module(old), _module(fixed), _module(moment), ModuleType("tests.none")]
    midnight.move_on(modules, old, new)
    assert [vars(m).get("TODAY") for m in modules] == [new, fixed, moment, None]


@pytest.fixture
def started_yesterday(monkeypatch):
    """This module as it would be if the run had loaded it yesterday."""
    yesterday = date.today() - timedelta(days=1)
    monkeypatch.setattr(midnight, "_day", yesterday)
    monkeypatch.setattr(sys.modules[__name__], "TODAY", yesterday)


def test_every_test_starts_with_the_right_today(started_yesterday, request):
    from tests.conftest import pytest_runtest_setup

    pytest_runtest_setup(request.node)
    assert TODAY == date.today()
