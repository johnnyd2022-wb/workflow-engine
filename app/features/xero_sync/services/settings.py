"""``[xero_sync]`` in ``app/config/<env>.ini``: the kill switch and the scheduler's timing.

    enabled = true             off in prod.ini until the founder turns it on
    interval_minutes = 60      each connected org's scheduled incremental sync
    jitter_minutes = 10        plus a stable per-org offset, so orgs don't all start together
    stale_after_minutes = 180  no successful sync for this long: logged ``xero_sync.stale``

``BIZE_XERO_SYNC_ENABLED=0`` forces it off (an operator's emergency stop without a redeploy). Nothing in the
environment can force it on: production enables it only by an ini change that is reviewed and deployed.
"""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class XeroSyncSettings:
    enabled: bool
    interval_minutes: int = 60
    jitter_minutes: int = 10
    stale_after_minutes: int = 180


def _forced_off() -> bool:
    raw = (os.getenv("BIZE_XERO_SYNC_ENABLED") or "").strip().lower()
    return raw in {"0", "false", "no", "off"}


def xero_sync_settings() -> XeroSyncSettings:
    from app.utils.config_loader import config

    enabled = config.getboolean("xero_sync", "enabled", fallback=False) and not _forced_off()
    return XeroSyncSettings(
        enabled=enabled,
        interval_minutes=max(5, config.getint("xero_sync", "interval_minutes", fallback=60)),
        jitter_minutes=max(0, config.getint("xero_sync", "jitter_minutes", fallback=10)),
        stale_after_minutes=max(30, config.getint("xero_sync", "stale_after_minutes", fallback=180)),
    )
