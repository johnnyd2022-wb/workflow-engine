"""Keep the static prototype gallery portable and avoid sharing its page URL."""

from html.parser import HTMLParser
from pathlib import Path

MOCKUPS = Path(__file__).resolve().parents[1] / "docs/design-options/production-overview"


class Page(HTMLParser):
    def __init__(self, path):
        super().__init__()
        self.tags = []
        self.feed(path.read_text())

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))


def test_gallery_links_every_numbered_mockup():
    links = {attrs["href"] for tag, attrs in Page(MOCKUPS / "index.html").tags if tag == "a"}
    assert links == {path.name for path in MOCKUPS.glob("[0-9]*.html")}
    assert len(links) == 22


def test_remote_font_pages_omit_the_page_referrer():
    for path in MOCKUPS.glob("*.html"):
        tags = Page(path).tags
        if any(tag == "link" and "fonts.googleapis.com" in attrs.get("href", "") for tag, attrs in tags):
            assert ("meta", {"name": "referrer", "content": "no-referrer"}) in tags, path.name
