"""Tables in the compliance PDFs whose rows hold whatever somebody typed."""

from __future__ import annotations

from reportlab.platypus import Table


class _TextTable(Table):
    """Cuts a row in two only when a whole page can't hold it. Any other row goes to the next page whole."""

    page_height = 0.0

    def split(self, avail_width, avail_height):
        self.wrap(avail_width, avail_height)
        self.splitInRow = int(sum(self._rowHeights[:2]) > self.page_height)  # the header and the next row
        parts = super().split(avail_width, avail_height)
        for part in parts:
            part.page_height = self.page_height
        return parts


def table_of_text(data: list[list], widths: list[float], page_height: float) -> Table:
    """A table that repeats its header on each page and can hold a row longer than a page: left whole, such a row makes
    reportlab refuse the whole document."""
    table = _TextTable(data, colWidths=widths, repeatRows=1)
    table.page_height = page_height
    return table
