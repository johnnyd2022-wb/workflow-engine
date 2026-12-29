"""Who changed a product's Customs setup, when, and from what to what (WB EXCISE-SETUP-NO-HISTORY).

The setup works out the duty on every bottle, so an auditor can ask why a figure moved. Each change is an
``excise_setup.changed`` row in ``audit_logs``, saved in the same transaction as the change: neither exists without
the other. It isn't an ``entity_events`` row, because those feed Home and the activity log, and a version of the app
from before this existed shows every kind of event it doesn't know to people who can't open the Customs pages.

Whoever writes a setup records it, holding the setup's row: ``values`` before the change and ``record_change`` after,
or ``record`` for the "Not alcohol" mark and an org's own duty rate, which have their own tables. A rate can only be
added, and is kept under its own id. ``tests/test_excise_setup_history.py`` fails if a
function in ``app`` or ``bize_mcp`` writes one and doesn't.

Changes from before this existed can't be recovered. A lodged entry keeps its own figures and is never read here.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import Any
from uuid import UUID

from flask import g, has_request_context
from sqlalchemy import func
from sqlalchemy.orm import Session, scoped_session

from app.core.db.models.audit_log import AuditLog
from app.core.db.models.user import User
from app.core.utils.seen_edits import plain
from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile

ACTION = "excise_setup.changed"
ENTITY = "excise_setup"
# Being linked and in use is what having a setup means, so neither is a change when the setup is first saved.
_IMPLIED = ("is_active", "output_id")
# Each saved value that decides which duty a product owes, or which measurements Customs accepts for it.
RECORDED = (
    "product_type",
    "excise_category",
    "pack_volume_ml",
    "abv_percent",
    "customs_product_code",
    *_IMPLIED,
)
# compliance_alcohol_product_profiles.product_type: the kind of drink, not the page's "Product type" (its category).
_KINDS = {"rtd": "RTD"}


def values(profile: AlcoholProductProfile | None) -> dict[str, Any]:
    """The setup as it is now; empty when the product has none. Call it with the setup's row locked."""
    return {column: plain(getattr(profile, column)) for column in RECORDED} if profile is not None else {}


def record_change(session: Session | scoped_session, profile: AlcoholProductProfile, before: dict[str, Any]) -> None:
    """Record how ``profile`` differs from ``before``. Saves it first, to compare what the database kept. Doesn't
    commit."""
    session.flush()
    session.refresh(profile)
    after = values(profile)
    columns = [c for c in RECORDED if before or c not in _IMPLIED]
    diff = {c: {"before": before.get(c, ""), "after": after[c]} for c in columns if before.get(c, "") != after[c]}
    if diff:
        record(session, profile.org_id, profile.output_id or profile.id, diff)


def record(
    session: Session | scoped_session, org_id: UUID, key: UUID, diff: dict[str, dict], user_id: UUID | None = None
) -> None:
    """Write one change. ``key`` is the product: its output's id, or its setup's own id until it is linked.
    For a duty rate it is the rate's id."""
    if user_id is None and has_request_context():
        user_id = getattr(g.get("current_user"), "id", None)
    session.add(
        AuditLog(org_id=org_id, user_id=user_id, action=ACTION, entity=ENTITY, entity_id=key, meta_data={"diff": diff})
    )


# ── reading it back ──────────────────────────────────────────────────────────


def _words(column: str, before: Any, after: Any) -> str:
    from app.features.compliant.modules.nz_alcohol import product_setup_edits as edits

    if column == "not_alcohol":
        return "Marked as not alcohol" if after else "Not alcohol mark removed"
    if column == "is_active":
        return "Setup put back in use" if after else "Setup taken out of use"
    if column == "output_id":
        return "Linked to its workflow output" if after else "Link to its workflow output removed"
    if column == "product_type":
        old, new = (_KINDS.get(value, str(value).capitalize()) for value in (before, after))
        return f"Kind of drink changed from {old} to {new}" if before else f"Kind of drink set to {new}"
    field, label = next((f, label) for f, (c, label) in edits.FIELDS.items() if c == column)
    old, new = edits.words(field, before), edits.words(field, after)
    if old and new:
        return f"{label} changed from {old} to {new}"
    return f"{label} set to {new}" if new else f"{label} cleared (it was {old})"


def changes(session: Session | scoped_session, org_id: UUID, *, since: datetime | None = None) -> dict[UUID, list]:
    """``{product key: [{"at", "by", "changes"}, …]}``, newest first. ``by`` is None for something no person did."""
    name = func.nullif(func.trim(func.concat_ws(" ", User.first_name, User.last_name)), "")
    rows = (
        session.query(AuditLog, func.coalesce(name, User.email))
        .outerjoin(User, User.id == AuditLog.user_id)
        .filter(AuditLog.org_id == org_id, AuditLog.action == ACTION)
        .order_by(AuditLog.timestamp.desc())
    )
    if since is not None:
        rows = rows.filter(AuditLog.timestamp >= since)
    found = defaultdict(list)
    for change, by in rows:
        diff = change.meta_data["diff"]
        said = [_words(c, diff[c]["before"], diff[c]["after"]) for c in (*RECORDED, "not_alcohol") if c in diff]
        found[change.entity_id].append({"at": change.timestamp.isoformat(), "by": by, "changes": said})
    return dict(found)
