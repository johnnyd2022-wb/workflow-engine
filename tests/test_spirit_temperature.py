"""Spirit examples shared with the public workbench. Values refer to 20 °C unless specified."""

import pytest

from app.features.compliant.tools.calculators import dilution, lal
from app.features.compliant.tools.calculators._validate import spirit_density
from app.features.compliant.tools.errors import CalculatorValidationError


@pytest.mark.parametrize(
    ("w", "densities"),
    [
        (0.5, [929.17, 921.59, 913.77, 905.71, 897.44]),
        (1, [806.22, 797.76, 789.24, 780.65, 771.93]),
    ],
)
def test_oiml_table_i(w, densities):
    """OIML R 22, pp. 21, 23, 25 and 27, rounded to 0.01 kg/m³."""
    for t, expected in zip(range(0, 41, 10), densities, strict=True):
        assert spirit_density(w, t) == pytest.approx(expected, abs=0.005)


@pytest.mark.parametrize(
    ("reading", "sample", "v", "bulk", "target", "water", "abv", "litres", "addition"),
    [
        (65, 25, 20, 25, 40, 15, 63.293424, 19.909198, 11.926305),
        (80, 12, 250, 10, 42, 12, 82.346587, 252.491006, 252.541755),
        (95, 30, 100, 32, 37.5, 27, 92.696999, 98.716064, 151.879033),
        (65, 20, 20, 20, 40, 20, 65, 20, 12.881616),
    ],
)
def test_workbench_equivalence(reading, sample, v, bulk, target, water, abv, litres, addition):
    result = lal.solve(dict(abv_pct=reading, volume_l=v, sample_temp_c=sample, bulk_temp_c=bulk))
    assert result["abv_pct"] == pytest.approx(abv, abs=1e-6)
    assert result["volume_l"] == pytest.approx(litres, abs=1e-6)
    assert (
        lal.solve(dict(solve_for="corrected_abv", abv_pct=reading, sample_temp_c=sample))["abv_pct"]
        == result["abv_pct"]
    )
    request = dict(
        solve_for="final_volume_ml", starting_volume_ml=v * 1000, final_abv=target, bulk_temp_c=bulk, water_temp_c=water
    )
    proof = dilution.solve(dict(request, starting_abv=reading, sample_temp_c=sample))
    assert proof == dilution.solve(dict(request, starting_abv=result["abv_pct"]))
    assert proof["water_to_add_ml"] == pytest.approx(addition * 1000, abs=0.001)
    assert proof["lal"] == pytest.approx(result["lal"])
    assert proof["final_volume_ml"] * target / 100000 == pytest.approx(result["lal"])
    assert proof["water_mass_g"] == pytest.approx(proof["water_to_add_ml"] * spirit_density(0, water) / 1000)


@pytest.mark.parametrize("temperature", [None, True, "20", -1, 41, float("nan"), float("inf")])
def test_unusable_temperature(temperature):
    with pytest.raises(CalculatorValidationError):
        lal.solve(dict(abv_pct=65, volume_l=20, bulk_temp_c=temperature))


def test_impossible_inputs():
    with pytest.raises(CalculatorValidationError):
        lal.solve(dict(abv_pct=100, volume_l=20, sample_temp_c=0))
    with pytest.raises(CalculatorValidationError):
        dilution.solve(
            dict(solve_for="final_volume_ml", starting_abv=40, starting_volume_ml=1000, final_abv=39, sample_temp_c=30)
        )
