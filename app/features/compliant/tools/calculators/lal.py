"""LAL (litres of absolute alcohol) <-> volume + ABV.

lal = volume_l * abv_pct / 100 ; solve whichever of the three is omitted.
"""

from __future__ import annotations

from app.features.compliant.tools.calculators._validate import (
    SPIRIT_NOTE,
    TEMPERATURE_FIELDS,
    as_number,
    bounded,
    corrected_strength,
    finalise,
    guarded,
    is_absent,
    one_omitted_of,
    spirit_at_reference,
    spirit_temperature,
)
from app.features.compliant.tools.errors import CalculatorValidationError

KEY = "lal"
TITLE = "Litres of absolute alcohol (LAL)"
CATEGORY = "general"
SOURCES = ["NZ Customs — litres-of-alcohol basis for excise duty"]
DISCLAIMER = (
    "Operational estimate; confirm litres of alcohol for excise using NZ Customs' "
    "official method and your product's measured ABV."
)


def _num(payload: dict, field: str, **bounds) -> float:
    return bounded(as_number(payload[field], field), field, **bounds)


@guarded
def solve(payload: dict) -> dict:
    corrected = bool(TEMPERATURE_FIELDS.intersection(payload))
    if "water_temp_c" in payload:
        raise CalculatorValidationError("Water temperature only applies to dilution")
    if payload.get("solve_for") == "corrected_abv":
        if set(payload) != {"solve_for", "sample_temp_c", "abv_pct"}:
            raise CalculatorValidationError("Supply only abv_pct and sample_temp_c for corrected_abv")
        reading = _num(payload, "abv_pct", minimum=0, maximum=100)
        return {
            "solved_field": "corrected_abv",
            "abv_pct": corrected_strength(reading, spirit_temperature(payload, "sample_temp_c")),
            "reference_temp_c": 20,
            "disclaimer": SPIRIT_NOTE,
            "sources": ["OIML R 22, Annex I, VIIIb"],
        }
    target = one_omitted_of(payload, ["volume_l", "abv_pct", "lal"])

    volume_l = None if is_absent(payload, "volume_l") else _num(payload, "volume_l", exclusive_min=0)
    abv_pct = None if is_absent(payload, "abv_pct") else _num(payload, "abv_pct", minimum=0, maximum=100)
    lal = None if is_absent(payload, "lal") else _num(payload, "lal", minimum=0)

    if corrected:
        if target != "lal":
            raise CalculatorValidationError("Temperature correction requires volume_l and abv_pct")
        abv_pct, volume_l = spirit_at_reference(payload, abv_pct, volume_l)
    if target == "lal":
        lal = volume_l * abv_pct / 100.0
    elif target == "volume_l":
        if not abv_pct > 0:
            raise CalculatorValidationError("abv_pct must be greater than 0 to solve for volume_l")
        volume_l = lal * 100.0 / abv_pct
    else:  # abv_pct
        if not volume_l > 0:
            raise CalculatorValidationError("volume_l must be greater than 0 to solve for abv_pct")
        abv_pct = lal * 100.0 / volume_l
        if not 0.0 <= abv_pct <= 100.0:
            raise CalculatorValidationError("solving for abv_pct produced a value outside 0-100 — check inputs")

    return finalise(
        {
            "solved_field": target,
            "volume_l": volume_l,
            "abv_pct": abv_pct,
            "lal": lal,
            "disclaimer": SPIRIT_NOTE if corrected else DISCLAIMER,
            **({"reference_temp_c": 20} if corrected else {}),
            "sources": [*SOURCES, "OIML R 22, Annex I"] if corrected else SOURCES,
        }
    )
