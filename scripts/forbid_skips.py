"""pytest plugin: a run that skips anything fails, and names what it skipped.

The suite's rule elsewhere is "an absent dependency is a skip with a reason". The nightly pipeline is the one
place that provides every dependency, so a skip there means a test nobody runs. Load it with
``PYTHONPATH=scripts pytest -p forbid_skips``. An expected failure (xfail) ran, so it is not a skip.
"""

from __future__ import annotations

_SKIPPED: dict[str, str] = {}


def _record(report) -> None:
    if not report.skipped or hasattr(report, "wasxfail"):
        return
    # A skip's longrepr is (file, line, reason). xdist reports a skipped module once per worker: keep one.
    reason = report.longrepr[2] if isinstance(report.longrepr, tuple) else str(report.longrepr)
    _SKIPPED[report.nodeid] = reason.removeprefix("Skipped: ")


def pytest_configure(config) -> None:
    _SKIPPED.clear()


def pytest_runtest_logreport(report) -> None:
    _record(report)


def pytest_collectreport(report) -> None:
    _record(report)


def pytest_sessionfinish(session, exitstatus) -> None:
    if _SKIPPED and exitstatus == 0:
        session.exitstatus = 1


def pytest_terminal_summary(terminalreporter) -> None:
    if not _SKIPPED:
        return
    terminalreporter.section("skips are not allowed in this run", red=True)
    for nodeid, reason in sorted(_SKIPPED.items()):
        terminalreporter.write_line(f"{nodeid}: {reason}")
