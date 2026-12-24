"""A calendar date in the browser comes from ``window.localIsoDate`` (core-api.js), never from ``toISOString()``.

``toISOString()`` gives the UTC date. In New Zealand that is the day before until 12 noon or 1pm, and a Date set
to local midnight is the day before all day long. BUG-TASKS-TODAY-A-DAY-LATE found it in ten scripts.
"""

import re
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app"
_UTC_DATE = re.compile(
    r"\.to(?:ISOString|JSON)\(\)\s*\.\s*(?:(?:slice|substring|substr)\(\s*0\s*,\s*10\s*\)|split\(\s*['\"]T['\"]\s*\))"
)
# Adds days to a date it reads as noon UTC and writes back in UTC, so the person's timezone never comes into it.
_ALLOWED = {"features/crm/frontend/js/tastings.js": 1}


def _uses(source: str) -> int:
    return len(_UTC_DATE.findall(source))


def test_no_page_turns_a_moment_into_its_utc_date():
    scripts = [
        path
        for kind in ("*.js", "*.html")
        for path in APP.rglob(kind)
        if not path.name.endswith((".min.js", ".iife.js", ".full.js"))
    ]
    assert len(scripts) > 200, "the scan found the pages"
    found = {str(p.relative_to(APP)): n for p in scripts if (n := _uses(p.read_text(encoding="utf-8")))}
    assert found == _ALLOWED, "use window.localIsoDate(date) for a date the person sees or saves"


def test_the_scan_knows_the_ways_it_is_written():
    for bad in (
        "new Date().toISOString().slice(0, 10)",
        "d.toISOString()\n      .substring(0,10)",
        "d.toISOString().split('T')[0]",
        'd.toJSON().split("T")[0]',
    ):
        assert _uses(bad) == 1, bad
    for good in ("d.toISOString()", "d.toISOString().slice(0, 16)", "window.localIsoDate(d)"):
        assert _uses(good) == 0, good
