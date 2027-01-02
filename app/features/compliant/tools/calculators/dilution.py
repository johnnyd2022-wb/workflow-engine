"""Dilution calculator: solve any one of (starting ABV, starting volume, final ABV,
final volume) given the other three, plus how much water to actually pour in.

Two distinct pieces of physics live here, and they must not be conflated:

1. The (a, b, c, d) relationship itself is an *exact* identity
   (`starting_abv * starting_volume_ml = final_abv * final_volume_ml`), a direct
   consequence of ethanol mass conservation and the standard %ABV(v/v) definition. No
   density/contraction model enters it — any attempt to "correct" it with one is a bug.
2. `water_to_add_ml` — how much water, measured on its own, must be poured in — is where
   contraction genuinely applies, via mass balance over OIML R 22 at 20 °C for ethanol and water.
"""

from __future__ import annotations

import math

from app.features.compliant.tools.calculators._validate import (
    SPIRIT_NOTE,
    TEMPERATURE_FIELDS,
    finalise,
    guarded,
    mass_fraction_for_abv,
    spirit_at_reference,
    spirit_density,
    spirit_temperature,
)
from app.features.compliant.tools.errors import CalculatorValidationError

KEY = "dilution"
TITLE = "Dilution / proofing down"
CATEGORY = "general"
SOURCES = ["OIML R 22, International alcoholometric tables, 20 °C (Table IVa)"]

ABV_FIELDS = frozenset({"starting_abv", "final_abv"})
VOLUME_FIELDS = frozenset({"starting_volume_ml", "final_volume_ml"})
FIELD_NAMES = ABV_FIELDS | VOLUME_FIELDS

DISCLAIMER = (
    "Includes expected contraction when ethanol and water mix at 20 °C. "
    "Sugar and other ingredients change the result. Verify with a calibrated hydrometer before labelling."
)


class DilutionValidationError(CalculatorValidationError):
    """Backwards-compatible alias; message text is unchanged from the pre-move service."""


def _is_finite_number(value: object) -> bool:
    if not isinstance(value, int | float) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


_mass_fraction_for_abv = mass_fraction_for_abv


def _validate_and_extract(payload: dict) -> tuple[str, dict[str, float]]:
    if not isinstance(payload, dict):
        raise DilutionValidationError("Request body must be a JSON object")

    solve_for = payload.get("solve_for")
    if not isinstance(solve_for, str) or solve_for not in FIELD_NAMES:
        raise DilutionValidationError(f"solve_for must be one of: {', '.join(sorted(FIELD_NAMES))}")

    if payload.get(solve_for) is not None:
        raise DilutionValidationError(f"'{solve_for}' must be omitted or null — it is the value being solved for")

    given: dict[str, float] = {}
    for field in FIELD_NAMES - {solve_for}:
        value = payload.get(field)
        if value is None:
            raise DilutionValidationError(f"'{field}' is required")
        if not _is_finite_number(value):
            raise DilutionValidationError(f"'{field}' must be a finite number")
        value = float(value)
        if field in ABV_FIELDS and not (0.0 <= value <= 100.0):
            raise DilutionValidationError(f"'{field}' must be between 0 and 100")
        if field in VOLUME_FIELDS and not (value > 0.0):
            raise DilutionValidationError(f"'{field}' must be greater than 0")
        given[field] = value

    return solve_for, given


def _check_dilution_direction(solve_for: str, given: dict[str, float]) -> None:
    """AC5: one rule, checked on whichever pair is fully known pre-solve. Adding water can
    only lower ABV and raise volume, so a request implying otherwise is rejected before
    any division happens.
    """
    if solve_for in VOLUME_FIELDS:
        if given["final_abv"] >= given["starting_abv"]:
            raise DilutionValidationError("final_abv must be less than starting_abv")
        if solve_for == "final_volume_ml" and given["final_abv"] == 0.0:
            raise DilutionValidationError("final_abv must be greater than 0 to solve for final_volume_ml")
    else:
        if given["final_volume_ml"] <= given["starting_volume_ml"]:
            raise DilutionValidationError("final_volume_ml must be greater than starting_volume_ml")


def _solve_value(solve_for: str, given: dict[str, float]) -> float:
    if solve_for == "final_volume_ml":
        return given["starting_abv"] * given["starting_volume_ml"] / given["final_abv"]
    if solve_for == "final_abv":
        return given["starting_abv"] * given["starting_volume_ml"] / given["final_volume_ml"]
    if solve_for == "starting_volume_ml":
        return given["final_abv"] * given["final_volume_ml"] / given["starting_abv"]
    return given["final_abv"] * given["final_volume_ml"] / given["starting_volume_ml"]  # starting_abv


@guarded
def solve(payload: dict) -> dict:
    """Validate `payload` and return the full result dict, or raise DilutionValidationError."""
    solve_for, given = _validate_and_extract(payload)
    corrected = bool(TEMPERATURE_FIELDS.intersection(payload))
    if corrected:
        if solve_for != "final_volume_ml":
            raise DilutionValidationError("Temperature correction requires solving for final_volume_ml")
        given["starting_abv"], given["starting_volume_ml"] = spirit_at_reference(
            payload, given["starting_abv"], given["starting_volume_ml"]
        )
    water_temp = spirit_temperature(payload, "water_temp_c")
    _check_dilution_direction(solve_for, given)

    solved_value = _solve_value(solve_for, given)

    if not math.isfinite(solved_value):
        raise DilutionValidationError(f"solving for '{solve_for}' produced a non-finite value — check inputs")
    if solve_for in ABV_FIELDS and not (0.0 <= solved_value <= 100.0):
        raise DilutionValidationError(f"solving for '{solve_for}' produced a value outside 0-100 — check inputs")
    if solve_for in VOLUME_FIELDS and not (solved_value > 0.0):
        raise DilutionValidationError(f"solving for '{solve_for}' produced a non-positive volume — check inputs")

    resolved = dict(given)
    resolved[solve_for] = solved_value

    w_start = _mass_fraction_for_abv(resolved["starting_abv"])
    w_final = _mass_fraction_for_abv(resolved["final_abv"])
    # Volume in mL × density in kg/m³ gives mg.
    water_mg = resolved["final_volume_ml"] * spirit_density(w_final) - resolved["starting_volume_ml"] * spirit_density(
        w_start
    )
    water_to_add_ml = water_mg / spirit_density(0, water_temp)
    water_to_add_naive_ml = resolved["final_volume_ml"] - resolved["starting_volume_ml"]

    result = {
        "solved_field": solve_for,
        "solved_value": solved_value,
        "starting_abv": resolved["starting_abv"],
        "starting_volume_ml": resolved["starting_volume_ml"],
        "final_abv": resolved["final_abv"],
        "final_volume_ml": resolved["final_volume_ml"],
        "water_to_add_ml": water_to_add_ml,
        "water_to_add_naive_ml": water_to_add_naive_ml,
        "disclaimer": DISCLAIMER,
    }

    if corrected:
        result.update(
            water_mass_g=water_mg / 1000,
            water_temp_c=water_temp,
            reference_temp_c=20,
            lal=resolved["starting_volume_ml"] / 1000 * resolved["starting_abv"] / 100,
        )
        result["disclaimer"] = SPIRIT_NOTE + " Water volume is at the supplied water temperature."
    return finalise(result)


# Backwards-compatible name used by the pre-move API route and its tests.
solve_dilution = solve
