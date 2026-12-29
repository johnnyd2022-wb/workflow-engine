"""Tables in the compliance PDFs whose rows hold whatever somebody typed."""

from __future__ import annotations

from reportlab.platypus import Table


def table_of_text(data: list[list], widths: list[float], page_height: float) -> Table:
    """A table that repeats its header on each page. A row stays on one page unless it is taller than one: left whole,
    such a row makes reportlab refuse the whole document."""
    whole = Table(data, colWidths=widths, repeatRows=1)
    whole.wrap(sum(widths), page_height)
    header, *rows = whole._rowHeights
    if all(header + height <= page_height for height in rows):
        return whole
    return Table(data, colWidths=widths, repeatRows=1, splitInRow=1)
