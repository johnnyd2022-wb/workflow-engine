"""Approving exactly what the person was shown (SALES-NX-CREDIT-UI).

Someone else can change a draft, or the invoice behind it, while the question "Approve?" is open. A
page sends back what its question was built from as ``shown``, and the approval compares it with the
rows as they are under its own locks: anything different is refused, so nobody approves an amount they
never saw. A caller that sends nothing is not checked.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from app.features.crm.services.bize_invoices import InvoiceConflictError, InvoiceError


def _same(sent: Any, now: Any) -> bool:
    if isinstance(now, datetime):
        try:
            return datetime.fromisoformat(str(sent)) == now
        except (TypeError, ValueError):
            return False
    if isinstance(now, Decimal):
        try:
            return Decimal(str(sent)) == now
        except InvalidOperation:
            return False
    return type(sent) is type(now) and sent == now


def require_as_shown(
    shown: Any, now: dict[str, Any], message: str, error: type[InvoiceConflictError] = InvoiceConflictError
) -> None:
    """Refuse (409, ``message``) when a value in ``shown`` isn't what ``now`` holds."""
    if shown is None:
        return
    if not isinstance(shown, dict) or not set(shown) <= set(now):
        raise InvoiceError(f"shown may only hold {', '.join(sorted(now))}")
    if not all(_same(value, now[name]) for name, value in shown.items()):
        raise error(message)
