"""Why a sale is waiting for stock, in words: the status Batch matching shows, and what its alert says to do.

Keyed by the ``reason`` of ``SalesTraceabilityService._unmatched_sales_lines``. An alert is also shown, without names, to
people who can't open Sales, so nothing here names a product, a customer or a sale.
"""

from __future__ import annotations

# reason: (status, what to do)
WORDS = {
    "unmapped": ("Unmapped item", "Choose which product it sells"),
    "ambiguous": ("Two mappings match", "Keep one mapping for it"),
    "mapping_off": ("Mapping turned off", "Turn it on, or choose another product"),
    "needs_product": ("Product needed", "Choose which product its mapping sells"),
    "site_unclear": ("Site needed", "Check which site its sales channel ships from"),
    "choose_site": ("More than one site has stock", "Choose which site it ships from"),
    "credited": ("Credited: did it go out?", "Say how much of it went out"),
    "no_stock": ("Short on stock", "Receive the stock it needs"),
    "awaiting_replay": ("Stock available", "Re-run matching to take it"),
    "awaiting_assignment": ("Ready to match", "Choose the batches it came from"),
    "allocation_mismatch": ("Quantity changed", "Re-run matching to correct its batches"),
    "pick_batches": ("Edited after return", "Choose batches for the part that wasn't returned"),
    "returned_conflict": ("Check in Xero", "It was changed after some of it came back, so correct the invoice"),
    "invalid_quantity": ("Check quantity", "Correct the quantity on the invoice"),
}
UNKNOWN = ("Needs attention", "Open Batch matching to see what it needs")


def code(line: dict) -> str:
    """What the line waits for. An alert's id is built on it (never shown), so it outlives a change of words."""
    # An edit after a return is one reason with two answers: pick batches here, or put it right in Xero.
    return "pick_batches" if line.get("conflict") == "pick_batches" else line.get("reason") or "unknown"


def _words(line: dict) -> tuple[str, str]:
    return WORDS.get(code(line), UNKNOWN)


def status(line: dict) -> str:
    return _words(line)[0]


def sentence(line: dict) -> str:
    """The status as a sentence of its own, for people who can't act on it."""
    said = status(line)
    return said if said.endswith("?") else f"{said}."


def what_to_do(line: dict) -> str:
    return f"{sentence(line)} {_words(line)[1]}."
