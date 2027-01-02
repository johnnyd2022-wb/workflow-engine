"""Shared input-validation helpers for the calculator solvers.

These enforce the "Shared solver rules" in .agents/specs/compliant_tools.md: finite
non-bool numbers, missing-required messages, and the `solve` shapes
(`one_omitted_of` / `one_provided_of` / explicit `solve_for`).
"""

from __future__ import annotations

import functools
import math
from collections.abc import Callable, Iterable
from typing import Any

from app.features.compliant.tools.errors import CalculatorValidationError

_MISSING = object()

_OUT_OF_RANGE_MSG = "input magnitudes produced a result outside the representable range — check your values"


def finalise(result: dict) -> dict:
    """Last-line guard: reject a result carrying any non-finite number (inf/nan).

    Individual inputs are range-checked, but a product/quotient of two in-range extremes
    can still overflow to inf or underflow a divisor to 0. Every solver pipes its return
    dict through this so such a case surfaces as a clean 400, never an ``Infinity`` in the
    JSON body or a 500 from a downstream ``int()`` / ``math.ceil``.
    """

    def _check(value: Any) -> None:
        if isinstance(value, bool):
            return
        if isinstance(value, (int, float)) and not math.isfinite(value):
            raise CalculatorValidationError(_OUT_OF_RANGE_MSG)
        if isinstance(value, list):
            for item in value:
                _check(item)
        elif isinstance(value, dict):
            for item in value.values():
                _check(item)

    _check(result)
    return result


def guarded(solve: Callable[[dict], dict]) -> Callable[[dict], dict]:
    """Decorator: turn an arithmetic blow-up on extreme-but-finite inputs into a clean
    ``CalculatorValidationError`` so the solver contract ("raises CalculatorValidationError")
    holds even when a product overflows or a divisor underflows to zero mid-calculation.
    """

    @functools.wraps(solve)
    def _wrapped(payload: dict) -> dict:
        try:
            return solve(payload)
        except (OverflowError, ZeroDivisionError):
            raise CalculatorValidationError(_OUT_OF_RANGE_MSG) from None

    return _wrapped


def as_number(value: Any, field: str) -> float:
    """Coerce to float, rejecting bool / non-numeric / non-finite. `None` is a caller bug."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CalculatorValidationError(f"'{field}' must be a number")
    if not math.isfinite(value):
        raise CalculatorValidationError(f"'{field}' must be a finite number")
    return float(value)


def is_absent(payload: dict, field: str) -> bool:
    """A key that is missing entirely or explicitly JSON null counts as absent."""
    return payload.get(field, _MISSING) is _MISSING or payload.get(field) is None


def required_number(
    payload: dict,
    field: str,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
    exclusive_min: float | None = None,
    exclusive_max: float | None = None,
) -> float:
    if is_absent(payload, field):
        raise CalculatorValidationError(f"'{field}' is required")
    return bounded(
        as_number(payload[field], field),
        field,
        minimum=minimum,
        maximum=maximum,
        exclusive_min=exclusive_min,
        exclusive_max=exclusive_max,
    )


def bounded(
    value: float,
    field: str,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
    exclusive_min: float | None = None,
    exclusive_max: float | None = None,
) -> float:
    if minimum is not None and value < minimum:
        raise CalculatorValidationError(f"'{field}' must be at least {minimum}")
    if maximum is not None and value > maximum:
        raise CalculatorValidationError(f"'{field}' must be at most {maximum}")
    if exclusive_min is not None and value <= exclusive_min:
        raise CalculatorValidationError(f"'{field}' must be greater than {exclusive_min}")
    if exclusive_max is not None and value >= exclusive_max:
        raise CalculatorValidationError(f"'{field}' must be less than {exclusive_max}")
    return value


def one_omitted_of(payload: dict, fields: list[str]) -> str:
    """Exactly one of `fields` absent, the rest present. Return the absent (solved) one."""
    present = [f for f in fields if not is_absent(payload, f)]
    if len(present) != len(fields) - 1:
        raise CalculatorValidationError(f"provide exactly {len(fields) - 1} of: {', '.join(fields)}")
    return next(f for f in fields if is_absent(payload, f))


def one_provided_of(payload: dict, fields: list[str]) -> str:
    """Exactly one of `fields` present, the rest absent. Return the present one."""
    present = [f for f in fields if not is_absent(payload, f)]
    if len(present) != 1:
        raise CalculatorValidationError(f"provide exactly one of: {', '.join(fields)}")
    return present[0]


def solve_target(payload: dict, field: str, enum: Iterable[str], default: str) -> str:
    """Resolve an explicit `solve_for` field; the named target must be absent/null."""
    enum = list(enum)
    raw = payload.get(field, _MISSING)
    if raw is _MISSING or raw is None:
        target = default
    elif raw in enum:
        target = raw
    else:
        raise CalculatorValidationError(f"{field} must be one of: {', '.join(enum)}")
    if not is_absent(payload, target):
        raise CalculatorValidationError(f"'{target}' must be omitted when solving for it")
    return target


# Canonicalise spirit inputs for the dilution and LAL solvers before applying
# the 20 °C balance equations. OIML R 22 (1975), Annex I VIIIb and pp. 12–13.
# kg/m³. Row zero contains A, remaining rows B_i followed by C_i,k.
_OIML_DENSITY_ROWS = (
    (
        998.20123,
        -192.9769495,
        389.1238958,
        -1668.103923,
        13522.15441,
        -88292.78388,
        306287.4042,
        -613838.1234,
        747017.2998,
        -547846.1354,
        223446.0334,
        -39032.85426,
    ),
    (
        -0.20618513,
        0.1693443461530087,
        -10.46914743455169,
        71.96353469546523,
        -704.7478054272792,
        3924.090430035045,
        -12101.64659068747,
        22486.46550400788,
        -26055.62982188164,
        18523.73922069467,
        -7420.201433430137,
        1285.617841998974,
    ),
    (
        -0.0052682542,
        -0.0119301300505701,
        0.2517399633803461,
        -2.170575700536993,
        13.53034988843029,
        -50.29988758547014,
        109.635566657757,
        -142.2753946421155,
        108.043594285623,
        -44.14153236817392,
        7.442971530188783,
    ),
    (
        3.6130013e-05,
        -0.0006802995733503803,
        0.01876837790289664,
        -0.2002561813734156,
        1.02299296671922,
        -2.895696483903638,
        4.810060584300675,
        -4.672147440794683,
        2.458043105903461,
        -0.5411227621436812,
    ),
    (-3.8957702e-07, 4.075376675622027e-06, -8.76305857347111e-06, 6.515031360099368e-06, -1.51578483698721e-06),
    (7.169354e-09, -2.788074354782409e-08, 1.345612883493354e-08),
    (-9.9739231e-11,),
)

TEMPERATURE_FIELDS = frozenset({"sample_temp_c", "bulk_temp_c", "water_temp_c"})


def spirit_density(w: float, temp: float = 20) -> float:
    """Density at mass fraction w in kg/m³."""
    result = 0.0
    for row in reversed(_OIML_DENSITY_ROWS if temp != 20 else _OIML_DENSITY_ROWS[:1]):
        part = 0.0
        for coefficient in reversed(row):
            part = part * w + coefficient
        result = result * (temp - 20) + part
    return result


_ETHANOL_DENSITY = spirit_density(1.0)


def _abv(w: float) -> float:
    return w * (spirit_density(w) / _ETHANOL_DENSITY) * 100


def mass_fraction_for_abv(abv: float) -> float:
    if abv <= 0:
        return 0.0
    if abv >= 100:
        return 1.0
    lo, hi = 0.0, 1.0
    for _ in range(60):
        mid = (lo + hi) / 2
        if _abv(mid) < abv:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def spirit_temperature(payload: dict, key: str) -> float:
    if key not in payload:
        return 20.0
    return required_number(payload, key, minimum=0, maximum=40)


def corrected_strength(reading: float, sample: float) -> float:
    """Apply the expansion of a 20 °C glass alcoholmeter then invert liquid density."""
    if sample == 20:
        return reading
    observed = spirit_density(mass_fraction_for_abv(reading)) * (1 - 25e-6 * (sample - 20))
    if not spirit_density(1, sample) <= observed <= spirit_density(0, sample):
        raise CalculatorValidationError("Reading outside the alcoholmeter range at this temperature.")
    lo, hi = 0.0, 1.0
    for _ in range(60):
        mid = (lo + hi) / 2
        if spirit_density(mid, sample) > observed:
            lo = mid
        else:
            hi = mid
    return _abv((lo + hi) / 2)


def spirit_at_reference(payload: dict, strength: float, volume: float) -> tuple[float, float]:
    """Omitted temperatures mean that the corresponding reading is already at 20 °C."""
    abv = corrected_strength(strength, spirit_temperature(payload, "sample_temp_c"))
    w = mass_fraction_for_abv(abv)
    return abv, volume * (spirit_density(w, spirit_temperature(payload, "bulk_temp_c")) / spirit_density(w))


SPIRIT_NOTE = (
    "Results refer to 20 °C for plain ethanol and water. Raw readings require a glass alcoholmeter"
    " calibrated at 20 °C. Verify the final strength."
)
