"""Convert using specific gravity measured at 20 °C relative to water at 20 °C."""

from __future__ import annotations

from app.features.compliant.modules.nz_alcohol.constants import ETHANOL_DENSITY_20C_G_PER_ML, WATER_DENSITY_20C_G_PER_ML
from app.features.compliant.tools.calculators._validate import finalise, guarded, required_number, solve_target
from app.features.compliant.tools.errors import CalculatorValidationError

KEY = "abv_abw"
TITLE = "ABV ↔ ABW"
CATEGORY = "general"
SOURCES = ["OIV-MA-AS2-01 relative density at 20 °C and OIML R 22 Table IVb"]
DISCLAIMER = "Use SG measured at 20 °C relative to water at 20 °C. Verify ABV separately for tax or labels."


@guarded
def solve(payload: dict) -> dict:
    target = solve_target(payload, "solve_for", ["abw_pct", "abv_pct"], "abw_pct")
    solution_sg = required_number(payload, "solution_sg", exclusive_min=0.7, exclusive_max=1.1)

    density = solution_sg * WATER_DENSITY_20C_G_PER_ML
    if target == "abw_pct":
        abv_pct = required_number(payload, "abv_pct", minimum=0, maximum=100)
        abw_pct = abv_pct * ETHANOL_DENSITY_20C_G_PER_ML / density
        if not 0.0 <= abw_pct <= 100.0:
            raise CalculatorValidationError("solving for abw_pct produced a value outside 0-100 — check inputs")
    else:  # abv_pct
        abw_pct = required_number(payload, "abw_pct", minimum=0, maximum=100)
        abv_pct = abw_pct * density / ETHANOL_DENSITY_20C_G_PER_ML
        if not 0.0 <= abv_pct <= 100.0:
            raise CalculatorValidationError("solving for abv_pct produced a value outside 0-100 — check inputs")

    return finalise(
        {
            "solved_field": target,
            "abv_pct": abv_pct,
            "abw_pct": abw_pct,
            "solution_sg": solution_sg,
            "disclaimer": DISCLAIMER,
            "sources": SOURCES,
        }
    )
