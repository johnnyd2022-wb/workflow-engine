"""Find UUIDs in what a person reads: page text, read-out attributes and PDF text.

The founder's rule (AUDIT-NAME-AS-ID, .agents/conventions.md "IDs, not names"): ids may travel in
APIs, URLs and ``data-*`` attributes, never in text a person sees. Scripts, styles and templates are
not shown, so they are skipped; ``title``, ``aria-label``, ``alt`` and ``placeholder`` are read
out or shown, so they count as text.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from io import BytesIO

UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)

# Attributes whose value a person sees or a screen reader reads.
VISIBLE_ATTRIBUTES = frozenset({"title", "aria-label", "aria-description", "alt", "placeholder"})
# Elements whose content is never shown as text.
HIDDEN_ELEMENTS = frozenset({"script", "style", "template", "noscript"})


class _VisibleText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.hidden_depth = 0
        self.found: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in HIDDEN_ELEMENTS:
            self.hidden_depth += 1
        for name, value in attrs:
            if name in VISIBLE_ATTRIBUTES and value:
                self.found += [f"<{tag} {name}>: {m}" for m in UUID_RE.findall(value)]

    def handle_endtag(self, tag):
        if tag in HIDDEN_ELEMENTS and self.hidden_depth:
            self.hidden_depth -= 1

    def handle_data(self, data):
        if not self.hidden_depth:
            self.found += [f"text: {m}" for m in UUID_RE.findall(data)]


def visible_uuids(html: str) -> list[str]:
    """Every UUID a person could read on this HTML page, with where it sat."""
    parser = _VisibleText()
    parser.feed(html)
    parser.close()
    return parser.found


def pdf_uuids(pdf: bytes) -> list[str]:
    """Every UUID in a PDF's extracted text."""
    from pypdf import PdfReader

    text = "\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(pdf)).pages)
    return UUID_RE.findall(text)
