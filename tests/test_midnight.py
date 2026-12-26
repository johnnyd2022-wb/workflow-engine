"""A run that crosses midnight still agrees with the app about what today is (CI-MIDNIGHT-UTC-TESTS)."""

import ast
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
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


TESTS = Path(__file__).parent


def _reads_today(node) -> bool:
    return any(
        (isinstance(n, ast.Name) and n.id == "TODAY") or (isinstance(n, ast.Attribute) and n.attr == "TODAY")
        for n in ast.walk(node)
    )


def _left_behind(source: str) -> list[int]:
    """Lines that work something out from a moving ``TODAY`` as the file loads: it would stay a day behind."""
    tree = ast.parse(source)
    lines = []
    for node in tree.body:
        if isinstance(node, ast.Assign) and _reads_today(node.value):
            copy = isinstance(node.value, ast.Name | ast.Attribute) and getattr(node.targets[0], "id", None) == "TODAY"
            if not copy:  # a copy called TODAY is moved on too
                lines.append(node.lineno)
        elif isinstance(node, ast.AnnAssign) and node.value is not None and _reads_today(node.value):
            lines.append(node.lineno)
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            defaults = [d for d in [*node.args.defaults, *node.args.kw_defaults] if d is not None]
            lines += [d.lineno for d in defaults if _reads_today(d)]
    return sorted(lines)


# Their TODAY is a fixed date, so nothing moves and nothing falls behind.
FIXED = {
    "features/planning/test_commitment_visibility.py",
    "features/planning/test_engine.py",
    "features/planning/test_materials.py",
    "test_be_cache.py",
}


def test_nothing_is_worked_out_from_today_as_a_file_loads():
    """Work it out where it is used: a function, or ``None`` as the default."""
    found = {str(p.relative_to(TESTS)): _left_behind(p.read_text()) for p in TESTS.rglob("*.py")}
    assert {name: lines for name, lines in found.items() if lines and name not in FIXED} == {}


@pytest.mark.parametrize("name", sorted(FIXED))
def test_the_files_left_out_really_have_a_fixed_date(name):
    source = (TESTS / name).read_text()
    # A copy counts when it is of test_materials.py, which is on the list itself.
    assert "\nTODAY = date(20" in source or "\nTODAY = materials.TODAY" in source


def test_the_check_sees_each_way_a_date_can_fall_behind():
    assert _left_behind("TODAY = other.TODAY\ndef f(day=None):\n    return TODAY\n") == []
    assert _left_behind("TODAY = date.today()\nDUE = TODAY + week\n") == [2]
    assert _left_behind("DUE: date = other.TODAY\n") == [1]
    assert _left_behind("def f(day=TODAY): ...\ndef g(*, day=TODAY): ...\n") == [1, 2]
