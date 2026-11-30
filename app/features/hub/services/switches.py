"""Producer Hub rollout switches (spec A14, founder addendum 2026-11-28).

A master switch (``hub``) and one per pillar. The platform default comes from ``[features]`` in the
ini (``config.hub_switch_default``: off in production, on in local and test); an org's row in
``hub_org_settings`` overrides it either way (``None`` = use the default). A pillar is on only when
the master switch is on too. Read once per request.
"""

from __future__ import annotations

from flask import has_request_context, request
from sqlalchemy.orm import Session

PILLARS = ("offers", "feed", "dms", "groups", "events", "stories")
SWITCHES = ("hub", *PILLARS, "anonymous")
# Which notification kinds belong to which pillar, so a switched-off pillar leaves no trace.
PILLAR_OF_KIND = {
    "comment": "feed",
    "reaction": "feed",
    "dm": "dms",
    "order_request": "offers",
    "event": "events",
    "story": "stories",
    "group": "groups",
}
_CACHE = "bize.hub_switches"


def platform_default(switch: str) -> bool:
    from app.utils.config_loader import config

    return config.hub_switch_default(switch)


def switches_for(db: Session, org_id) -> dict[str, bool]:
    cache = request.environ.setdefault(_CACHE, {}) if has_request_context() else None
    key = str(org_id)
    if cache is not None and key in cache:
        return cache[key]
    from app.features.hub.models import HubOrgSettings

    row = db.get(HubOrgSettings, org_id) if org_id else None
    values = {}
    for switch in SWITCHES:
        override = getattr(row, switch, None) if row is not None else None
        values[switch] = platform_default(switch) if override is None else bool(override)
    for pillar in (*PILLARS, "anonymous"):
        values[pillar] = values["hub"] and values[pillar]
    if cache is not None:
        cache[key] = values
    return values


def set_switch(db: Session, org_id, switch: str, value: bool | None, actor: str):
    from app.features.hub.models import HubOrgSettings

    if switch not in SWITCHES:
        raise ValueError(f"Unknown Hub switch {switch!r}. Use one of: {', '.join(SWITCHES)}.")
    row = db.get(HubOrgSettings, org_id)
    if row is None:
        row = HubOrgSettings(org_id=org_id)
        db.add(row)
    setattr(row, switch, value)
    row.updated_by = actor[:120]
    db.commit()
    if has_request_context():
        request.environ.pop(_CACHE, None)
    return row
