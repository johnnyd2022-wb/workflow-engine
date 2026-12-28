"""Saving the AI assistant settings without giving back access somebody removed while the page was open.

The switch, the ticked roles and contact sharing together decide what assistants can read, so they are checked
together. The page sends only what the person changed, with ``seen``: all three as it showed them. If they have moved
on, nothing is saved and the page shows what is there now, so the person chooses again. Without ``seen`` (a page from
before this check, sending its whole form) a save that would widen access is refused; one that only narrows it is not.
Switching assistants off is never refused for being out of date: that part is saved, the rest is left as it is now, and
the answer says so. Call with ``lock_role_administration`` held.
"""

from __future__ import annotations

from app.core.utils.seen_edits import ChangedElsewhereError

ACCESS_FIELDS = {"enabled", "allowed_roles", "share_customer_contacts"}
_SWITCHES = {
    "enabled": ("Assistants are now on.", "Assistants are now off."),
    "share_customer_contacts": ("Contact details are now shared.", "Contact details are no longer shared."),
}


def _access(settings: dict) -> dict:
    return {**{field: settings[field] for field in _SWITCHES}, "allowed_roles": set(settings["allowed_roles"])}


def gives_more_access(now: dict, changes: dict) -> bool:
    """Whether ``changes`` would let assistants read anything they can't read ``now``."""
    is_now, wanted = _access(now), _access({**now, **changes})
    more = any(wanted[field] and not is_now[field] for field in _SWITCHES)
    return more or bool(wanted["allowed_roles"] - is_now["allowed_roles"])


ONLY_SWITCHED_OFF = (
    "Assistants are now off. Nothing else was saved, because this page was out of date. It now shows what is there."
)


def settings_to_save(now: dict, changes: dict, seen: dict | None) -> tuple[dict, str | None]:
    """What to save of ``changes``, and what to tell the person if that isn't all of it. ``now`` is
    ``settings_service.get_settings``. Raises ``ChangedElsewhereError`` when saving could undo what somebody else saved."""
    try:
        _check(now, changes, seen)
    except ChangedElsewhereError:
        if now["enabled"] and changes.get("enabled") is False:
            return {"enabled": False}, ONLY_SWITCHED_OFF
        raise
    return changes, None


def _check(now: dict, changes: dict, seen: dict | None) -> None:
    if changes == {"enabled": False}:
        return
    is_now = _access(now)
    if seen is None:
        if gives_more_access(now, changes):
            raise ChangedElsewhereError(
                "This page is out of date, so assistants can't be given more access from it. Reload the page, then "
                "make your change. Nothing was saved.",
                {},
                "reload_needed",
            )
        return
    was = _access(seen)
    if was != is_now:
        raise ChangedElsewhereError(_what_changed(was, is_now, now["roles"]), now, "assistant_access_changed")


def _what_changed(was: dict, now: dict, roles: list[dict]) -> str:
    labels = {role["key"]: role["label"] for role in roles}

    def words(keys) -> str:
        return ", ".join(sorted(labels.get(key, "a deleted role") for key in keys))

    facts = [words_for[0 if now[field] else 1] for field, words_for in _SWITCHES.items() if was[field] != now[field]]
    if removed := was["allowed_roles"] - now["allowed_roles"]:
        facts.append(f"No longer ticked: {words(removed)}.")
    if added := now["allowed_roles"] - was["allowed_roles"]:
        facts.append(f"Now ticked: {words(added)}.")
    return (
        f"Somebody changed these settings while you had them open. {' '.join(facts)} Nothing was saved. The page now "
        "shows what is there, so make your change again, then save."
    )
