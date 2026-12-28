"""Saving a custom role without giving back access somebody removed while the form was open.

What a role can do is its permissions and its sites, checked together. The page sends them only when the person
changed them, with ``seen``: all three as they were when the form opened. If the role no longer matches, nothing is
saved and the page shows what it has now, so the person ticks again. Changing them without ``seen`` is refused: that
is a page from before this check, sending its whole form. Call with ``lock_role_administration`` held.
"""

from app.core.security.access_policy import PERMISSIONS
from app.core.utils.seen_edits import ChangedElsewhereError, refuse_if_changed

ACCESS_FIELDS = ("permissions", "site_access_mode", "site_ids")
_LABELS = {"name": "Its name", "description": "What it's for"}


def role_access(permissions, mode, site_ids) -> dict:
    """What a role can do, in one form for comparing and for the page."""
    return {
        "permissions": sorted(set(permissions or [])),
        "site_access_mode": mode,
        "site_ids": sorted({str(site_id).lower() for site_id in site_ids or []}),
    }


def check_role_edit(role, now: dict, wanted: dict, data: dict) -> bool:
    """Whether this save changes what the role can do. Raises ``ChangedElsewhereError`` when it would overwrite what
    somebody else saved since the form opened. ``now`` and ``wanted`` are ``role_access``."""
    seen = data.get("seen")
    changes_access = wanted != now
    if changes_access:
        if seen is None or any(seen.get(field) is None for field in ACCESS_FIELDS):
            raise ChangedElsewhereError(
                "This page is out of date, so what this role can do can't be changed from it. Reload the page, then "
                "make your change. Nothing was saved.",
                {},
                "reload_needed",
            )
        was = role_access(*(seen[field] for field in ACCESS_FIELDS))
        if was != now:
            raise ChangedElsewhereError(_what_changed(was, now), now, "role_access_changed")
    refuse_if_changed("role", _LABELS, {field: getattr(role, field) for field in _LABELS}, data, _texts(seen))
    return changes_access


def _texts(seen: dict | None) -> dict | None:
    return None if seen is None else {k: v for k, v in seen.items() if k in _LABELS}


def _what_changed(was: dict, now: dict) -> str:
    def words(keys):
        return ", ".join(f"“{PERMISSIONS.get(key, key)}”" for key in sorted(keys))

    before, after = set(was["permissions"]), set(now["permissions"])
    facts = []
    if removed := before - after:
        facts.append(f"Removed: {words(removed)}.")
    if added := after - before:
        facts.append(f"Added: {words(added)}.")
    if (was["site_access_mode"], was["site_ids"]) != (now["site_access_mode"], now["site_ids"]):
        facts.append("Its site access is different too." if facts else "Its site access is different.")
    return (
        f"Somebody changed what this role can do while you had it open. {' '.join(facts)} Nothing was saved. The boxes "
        "now show what the role has, so make your changes again, then save."
    )
