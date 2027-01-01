"""Estimate ABV and apparent attenuation from original and final gravity.

abv_pct = (og_sg - fg_sg) * 131.25
apparent_attenuation_pct = (og_sg - fg_sg) / (og_sg - 1.0) * 100
"""

from __future__ import annotations

from app.features.compliant.tools.calculators._validate import finalise, guarded, required_number
from app.features.compliant.tools.errors import CalculatorValidationError

KEY = "abv_from_og_fg"
TITLE = "ABV from OG & FG"
CATEGORY = "beer"
SOURCES = ['Standard craft-brewing reference (Palmer, "How to Brew") — the ×131.25 approximation']
DISCLAIMER = "The ×131.25 approximation; for tax or label ABV use a measured method rather than a gravity estimate."

_ABV_FACTOR = 131.25


@guarded
def solve(payload: dict) -> dict:
    og_sg = required_number(payload, "og_sg", exclusive_min=1.0, maximum=1.2)
    fg_sg = required_number(payload, "fg_sg", minimum=0.98, maximum=1.1)
    if og_sg <= fg_sg:
        raise CalculatorValidationError("og_sg must be greater than fg_sg")

    # Guard unstable estimates near an original gravity of 1 without excluding dry finishes.
    if 1 - fg_sg > og_sg - 1 + 2**-52:
        raise CalculatorValidationError("Recheck both readings. The finish is too far below 1.000 for this estimate.")

    note = DISCLAIMER + " Apparent attenuation uses the drop in gravity points."
    if fg_sg < 1:
        note += " Below 1.000 SG the estimate can exceed 100%. Recheck both readings before relying on it."
    return finalise(
        {
            "abv_pct": (og_sg - fg_sg) * _ABV_FACTOR,
            "apparent_attenuation_pct": (og_sg - fg_sg) / (og_sg - 1.0) * 100.0,
            "og_sg": og_sg,
            "fg_sg": fg_sg,
            "disclaimer": note,
            "sources": SOURCES,
        }
    )
