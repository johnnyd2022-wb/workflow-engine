"""Saving a role, or a person's role and end date, without giving back access somebody removed meanwhile.

What a role can do is its permissions and its sites, checked together. The page sends them only when the person
changed them, with ``seen``: all three as they were when the form opened. If the role no longer matches, nothing is
saved and the page shows what it has now, so the person ticks again. Changing them without ``seen`` is refused: that
is a page from before this check, sending its whole form. Call with ``lock_role_administration`` held.

A person's end date follows the same rule, together with their role: only somebody who saw the current one changes it.
"""

import hashlib
import json
from datetime import UTC, datetime

from sqlalchemy import select

from app.core.db.models.org_role_site import OrgRoleSite
from app.core.security.access_policy import PERMISSIONS
from app.core.utils.seen_edits import ChangedElsewhereError, refuse_if_changed
from app.core.utils.time import nz_date_words

ACCESS_FIELDS = ("permissions", "site_access_mode", "site_ids")
_LABELS = {"name": "Its name", "description": "What it's for"}


def role_access(permissions, mode, site_ids) -> dict:
    """What a role can do, in one form for comparing and for the page."""
    return {
        "permissions": sorted(set(permissions or [])),
        "site_access_mode": mode,
        "site_ids": sorted({str(site_id).lower() for site_id in site_ids or []}),
    }


def access_marks(db, org_id, roles) -> dict:
    """A short mark of what each role can do, by role id. It says whether that changed without saying what it is."""
    sites: dict = {}
    for role_id, site_id in db.execute(
        select(OrgRoleSite.role_id, OrgRoleSite.site_id).where(OrgRoleSite.org_id == org_id)
    ):
        sites.setdefault(role_id, []).append(site_id)
    return {
        role.id: hashlib.sha256(
            json.dumps(
                role_access(role.permissions, role.site_access_mode, sites.get(role.id)), sort_keys=True
            ).encode()
        ).hexdigest()[:32]
        for role in roles
    }


def check_chosen_role(db, org_id, role, seen_mark: str | None) -> None:
    """Refuse to give someone a role that can do something else than when it was picked. Call with
    ``lock_role_administration`` held. A caller that names no mark (a script) isn't checked."""
    if role is None or seen_mark is None or access_marks(db, org_id, [role])[role.id] == seen_mark:
        return
    raise ChangedElsewhereError(
        f"Somebody changed what “{role.name}” can do since you picked it. Nothing was saved. Look at the role, "
        "then choose again.",
        {},
        "chosen_role_changed",
    )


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


def _instant(value) -> str:
    """An end date in one form for comparing: the database, the page and the person each write it differently."""
    moment = datetime.fromisoformat(value) if isinstance(value, str) and value else value
    return moment.astimezone(UTC).isoformat() if moment else ""


def check_person_edit(now: dict, data: dict, role_names: dict, *, expires: datetime | None) -> None:
    """Raise ``ChangedElsewhereError`` when saving ``data`` would overwrite a role or an end date somebody else set
    since the page showed this person. ``now`` is their ``role`` and ``access_expires_at``; ``expires`` is the end
    date being saved, if ``data`` has one."""
    seen, wanted = data.get("seen"), {k: v for k, v in data.items() if k == "role"}
    current = {"role": now["role"], "access_expires_at": _instant(now["access_expires_at"])}
    pairs = []
    if "access_expires_at" in data and _instant(expires) != current["access_expires_at"]:
        if seen is not None and "access_expires_at" in seen:
            seen = {**seen, "access_expires_at": _instant(seen["access_expires_at"])}
            wanted["access_expires_at"] = _instant(expires)
            pairs = [("role", "access_expires_at")]
        elif current["access_expires_at"]:
            raise ChangedElsewhereError(
                f"Their access already ends on {nz_date_words(now['access_expires_at'])}, and this page is out of "
                "date, so it can't change that. Reload the page, then make your change. Nothing was saved.",
                {},
                "reload_needed",
            )

    def words(field, value):
        if field == "role":
            return role_names.get(value, "a role that was deleted")
        return f"until {nz_date_words(datetime.fromisoformat(value))}" if value else "no end date"

    labels = {"role": "Their role", "access_expires_at": "end date"}
    refuse_if_changed("person", labels, current, wanted, seen, show=words, pairs=pairs)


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
