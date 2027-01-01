"""How many full kegs a finished volume yields, accounting for per-fill loss.

Source draw per full keg = keg_size_l * (1 + fill_loss_pct/100).
"""

from __future__ import annotations

from decimal import Decimal

from app.features.compliant.tools.calculators._validate import finalise, guarded, is_absent, required_number
from app.features.compliant.tools.errors import CalculatorValidationError

KEY = "keg_fill"
TITLE = "Keg fill"
CATEGORY = "vessel"
SOURCES = ["Arithmetic (integer packaging with proportional fill loss)"]
DISCLAIMER = "Estimate; real fill loss depends on line length, foaming and temperature."


@guarded
def solve(payload: dict) -> dict:
    available_l = required_number(payload, "available_l", exclusive_min=0)
    keg_size_l = required_number(payload, "keg_size_l", exclusive_min=0)
    fill_loss_pct = (
        0.0 if is_absent(payload, "fill_loss_pct") else required_number(payload, "fill_loss_pct", minimum=0, maximum=50)
    )

    # Decimal inputs preserve whole kegs at exact boundaries such as 91.8 / 30.6.
    available, size, loss = (Decimal(str(x)) for x in (available_l, keg_size_l, fill_loss_pct))
    draw = size * (1 + loss / 100)
    if available / draw > 2**53 - 1:
        raise CalculatorValidationError("Keg count is too large to display accurately")
    count, remainder = divmod(available, draw)
    full_kegs = int(count)
    packaged_l = float(count * size)
    loss_l = float(count * size * loss / 100)

    return finalise(
        {
            "full_kegs": full_kegs,
            "packaged_l": packaged_l,
            "loss_l": loss_l,
            "remainder_l": float(remainder),
            "disclaimer": DISCLAIMER,
            "sources": SOURCES,
        }
    )
