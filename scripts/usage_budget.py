"""How many board tasks today's Claude usage affords, for the daily scout and sweep runs.

The founder's rule, two a day and more when we can afford it, kept as data in
`.agents/usage-budget.json`. Used by `scripts/scheduled_agent.py`. Stdlib only.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

CONFIG_PATH = Path(__file__).resolve().parent.parent / ".agents" / "usage-budget.json"
RATE_CACHE = Path.home() / ".claude" / "rate-limits-cache.json"


def load_config() -> dict[str, Any]:
    defaults = {
        "budget_ladder": [
            {"max_five_hour_pct": 35, "max_seven_day_pct": 45, "items": 4},
            {"max_five_hour_pct": 55, "max_seven_day_pct": 65, "items": 3},
            {"max_five_hour_pct": 75, "max_seven_day_pct": 80, "items": 2},
            {"max_five_hour_pct": 88, "max_seven_day_pct": 92, "items": 1},
        ],
        "budget_when_unknown": 2,
        "budget_ceiling_pct": 88,
        "quota_cache_max_age_sec": 86400,
    }
    if CONFIG_PATH.exists():
        try:
            user = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            defaults.update({k: v for k, v in user.items() if not k.startswith("_")})
        except (json.JSONDecodeError, OSError):
            pass
    return defaults


def read_quota(cfg: dict[str, Any]) -> dict[str, Any] | None:
    """Best-effort quota reading from the statusline cache.

    Same limitation slack_watch.py documents: `claude -p` carries no rate_limits field,
    so this cache -- refreshed only when an interactive session renders -- is the sole
    place the percentage exists. It is therefore advisory. The staleness window here is
    much wider than slack_watch's 30 minutes (a full day) because the consequence is
    different: slack_watch uses it to *block* a launch, where a wrong read strands a
    request; this uses it to *size* a batch, where a wrong read just means today's run
    takes two items instead of three.
    """
    if not RATE_CACHE.exists():
        return None
    try:
        data = json.loads(RATE_CACHE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    age = time.time() - float(data.get("captured_at", 0))
    if age > cfg.get("quota_cache_max_age_sec", 86400):
        return None
    five = (data.get("five_hour") or {}).get("used_percentage")
    seven = (data.get("seven_day") or {}).get("used_percentage")
    if five is None and seven is None:
        return None
    return {
        "five_hour_pct": float(five) if five is not None else 0.0,
        "seven_day_pct": float(seven) if seven is not None else 0.0,
        "age_sec": int(age),
    }


def compute_budget(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """How many items this run should take on.

    The founder asked for "2 a day, but take more when we can afford it". This is that
    rule, as data: walk the ladder from most-generous to least and take the first rung
    BOTH windows fit under. The 7-day window is in the test deliberately -- a Pro plan
    can look fine on the 5h window every single day and still burn the week by Thursday.
    """
    cfg = cfg or load_config()
    quota = read_quota(cfg)
    if quota is None:
        n = int(cfg.get("budget_when_unknown", 2))
        return {"items": n, "why": "no fresh quota reading; using the configured default", "quota": None}

    ceiling = float(cfg.get("budget_ceiling_pct", 88))
    if quota["five_hour_pct"] >= ceiling or quota["seven_day_pct"] >= ceiling:
        return {
            "items": 0,
            "why": (
                f"5h at {quota['five_hour_pct']:.0f}%, 7d at {quota['seven_day_pct']:.0f}% "
                f"— at/over the {ceiling:.0f}% ceiling, so this run stands down"
            ),
            "quota": quota,
        }

    for rung in cfg.get("budget_ladder", []):
        if quota["five_hour_pct"] < rung["max_five_hour_pct"] and quota["seven_day_pct"] < rung["max_seven_day_pct"]:
            return {
                "items": int(rung["items"]),
                "why": (
                    f"5h at {quota['five_hour_pct']:.0f}%, 7d at {quota['seven_day_pct']:.0f}% "
                    f"→ ladder rung <{rung['max_five_hour_pct']}%/<{rung['max_seven_day_pct']}%"
                ),
                "quota": quota,
            }

    return {
        "items": 1,
        "why": f"5h at {quota['five_hour_pct']:.0f}%, 7d at {quota['seven_day_pct']:.0f}% — below every rung, taking one",
        "quota": quota,
    }
