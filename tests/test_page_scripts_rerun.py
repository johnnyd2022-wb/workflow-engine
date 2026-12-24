"""An in-app visit runs a page's scripts again in the same window, where a top-level ``const``, ``let`` or
``class`` throws "already been declared" and the rest of that file never runs. Page scripts use ``var``,
functions or an IIFE instead."""

import re
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app"
SHELL = APP / "core/frontend/shared/base_spa.html"  # loaded once, and stays through in-app visits
_DECLARED = re.compile(r"^(?:const|let|class)\s+(\w+)", re.M)


def _page_scripts() -> dict[str, set[Path]]:
    """Every local script a page loads itself, with the files of that name."""
    files: dict[str, set[Path]] = {}
    for script in APP.rglob("*.js"):
        files.setdefault(script.name, set()).add(script)
    loaded = {}
    for template in APP.rglob("*.html"):
        if template == SHELL:
            continue
        source = template.read_text(encoding="utf-8")
        for tag in re.findall(r"<script\b[^>]*\bsrc=[^>]*>", source):
            for name in re.findall(r"([\w.-]+\.js)\b", tag):
                if name in files:
                    loaded.setdefault(name, set()).update(files[name])
    return loaded


def test_no_page_script_declares_what_a_second_visit_cannot_declare_again():
    scripts = _page_scripts()
    assert {"invoice-sheet.js", "credit-note-sheet.js", "invoices.js"} <= set(scripts), "the scan found the pages"
    broken = {
        str(path.relative_to(APP)): names
        for paths in scripts.values()
        for path in paths
        if (names := _DECLARED.findall(path.read_text(encoding="utf-8")))
    }
    assert broken == {}
