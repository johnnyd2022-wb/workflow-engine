"""Library stock's product identity (plan 1.2, wb NAMEID-FIFO).

A run that doesn't divide into whole bottles records the remainder as **Library stock**, in mL.
It is sold through its own Xero mapping, so it needs its own identity: sales draw finished stock
by ``source_output_id``, never by name. It can't share the bottles' output id, or a bottle sale
would drain mL lots (and planning, review and forecast would count them as bottles).

So each output's library stock has a fixed id derived from that output's id. The same output
always gives the same id: every batch's library stock of one product is one product, and an
opening count of it lands on the same product. Nothing in a recipe declares it.
"""

from __future__ import annotations

from uuid import UUID, uuid5

# Fixed for ever: changing it would orphan every library lot's identity.
LIBRARY_STOCK_NAMESPACE = UUID("7913090d-7a97-4a61-8176-16841e12362f")


def library_output_id(output_id: UUID | str | None) -> UUID | None:
    """The identity of the library stock of workflow output ``output_id`` (None for None)."""
    if output_id is None or str(output_id).strip() == "":
        return None
    return uuid5(LIBRARY_STOCK_NAMESPACE, str(UUID(str(output_id))))
