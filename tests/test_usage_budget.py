"""How many tasks the daily scout and sweep may take (scripts/usage_budget.py). No database, no network."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import usage_budget  # noqa: E402


def test_budget_takes_more_when_both_windows_are_quiet(monkeypatch, tmp_path):
    """The founder's ask: 2 a day baseline, but pick up more when the quota affords it."""
    monkeypatch.setattr(usage_budget, "CONFIG_PATH", tmp_path / "c.json")
    monkeypatch.setattr(
        usage_budget, "read_quota", lambda cfg: {"five_hour_pct": 10.0, "seven_day_pct": 12.0, "age_sec": 5}
    )
    result = usage_budget.compute_budget()
    assert result["items"] == 4
    assert result["quota"] is not None


def test_budget_ladder_steps_down_as_the_five_hour_window_fills(monkeypatch, tmp_path):
    monkeypatch.setattr(usage_budget, "CONFIG_PATH", tmp_path / "c.json")
    seen = []
    for pct in (10.0, 45.0, 65.0, 80.0):
        monkeypatch.setattr(
            usage_budget, "read_quota", lambda cfg, p=pct: {"five_hour_pct": p, "seven_day_pct": 10.0, "age_sec": 5}
        )
        seen.append(usage_budget.compute_budget()["items"])
    assert seen == sorted(seen, reverse=True), f"budget must not grow as quota fills: {seen}"
    assert seen[0] > seen[-1]


def test_weekly_window_can_hold_the_budget_down_on_a_quiet_day(monkeypatch, tmp_path):
    """A Pro plan can look fine on the 5h window daily and still burn the week by
    Thursday; the 7d window is in the test for exactly that."""
    monkeypatch.setattr(usage_budget, "CONFIG_PATH", tmp_path / "c.json")
    monkeypatch.setattr(
        usage_budget, "read_quota", lambda cfg: {"five_hour_pct": 5.0, "seven_day_pct": 85.0, "age_sec": 5}
    )
    assert usage_budget.compute_budget()["items"] == 1


def test_budget_stands_down_at_the_ceiling(monkeypatch, tmp_path):
    monkeypatch.setattr(usage_budget, "CONFIG_PATH", tmp_path / "c.json")
    monkeypatch.setattr(
        usage_budget, "read_quota", lambda cfg: {"five_hour_pct": 94.0, "seven_day_pct": 20.0, "age_sec": 5}
    )
    result = usage_budget.compute_budget()
    assert result["items"] == 0
    assert "ceiling" in result["why"]


def test_unknown_quota_falls_back_to_the_configured_default(monkeypatch, tmp_path):
    """An absent reading must not stand the loop down — the cache only refreshes on an
    interactive render, so 'no reading' is the normal state on an unattended box."""
    monkeypatch.setattr(usage_budget, "CONFIG_PATH", tmp_path / "c.json")
    monkeypatch.setattr(usage_budget, "read_quota", lambda cfg: None)
    result = usage_budget.compute_budget()
    assert result["items"] == 2
    assert result["quota"] is None


def test_stale_quota_reading_is_treated_as_absent(tmp_path, monkeypatch):
    cache = tmp_path / "rate.json"
    cache.write_text(json.dumps({"captured_at": 0, "five_hour": {"used_percentage": 99}}), encoding="utf-8")
    monkeypatch.setattr(usage_budget, "RATE_CACHE", cache)
    assert usage_budget.read_quota({"quota_cache_max_age_sec": 60}) is None
