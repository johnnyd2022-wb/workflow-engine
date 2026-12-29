"""Mark Hub members inactive the moment they stop being eligible (spec A6, AC4).

A member's *own* access is checked live on every Hub request (``services.membership``), so the
cut-off never depends on this hook. The hook decides how *other* members see them: an inactive
member drops out of the directory, can't be messaged, and their posts read "Former member".

It watches the writes that can end eligibility, wherever they come from (the People page, the
admin site, the CLI): a user deactivated, expired or moved to a role without ``hub.access``; a
custom role losing ``hub.access``; the org's ``hub`` entitlement revoked. It only ever
*deactivates*; a member who becomes eligible again is reactivated on their next Hub visit.
"""

from __future__ import annotations

from sqlalchemy import bindparam, event, inspect, text
from sqlalchemy.orm import Session

_USER_FIELDS = ("is_active", "role", "custom_role_id", "access_expires_at")


def _changed(obj, *fields: str) -> bool:
    state = inspect(obj)
    return any(state.attrs[f].history.has_changes() for f in fields if f in state.attrs)


def _after_flush(session, _flush_context):
    from app.core.db.models.feature_subscription import FeatureSubscription
    from app.core.db.models.org_role import OrgRole
    from app.core.db.models.user import User, UserRole
    from app.core.security.access_policy import access_expired, has_permission
    from app.features.hub import FEATURE_KEY

    users, roles, orgs_off, orgs_on = set(), set(), set(), set()
    for obj in session.dirty | session.new:
        if isinstance(obj, User) and obj in session.dirty and _changed(obj, *_USER_FIELDS):
            if (
                not obj.is_active
                or access_expired(obj)
                or obj.role == UserRole.AUDITOR
                # Asked only when the role changed: a new end date can't change what a role allows, and the staff
                # admin site, which sets those, may not read it (app/admin_site/db_role.py).
                or (_changed(obj, "role", "custom_role_id") and not has_permission(obj, "hub.access"))
            ):
                users.add(obj.id)
        elif isinstance(obj, OrgRole) and obj in session.dirty and _changed(obj, "permissions"):
            if "hub.access" not in (obj.permissions or []):
                roles.add(obj.id)
        elif isinstance(obj, FeatureSubscription) and obj.feature_key == FEATURE_KEY:
            (orgs_on if obj.active else orgs_off).add(obj.org_id)
    for obj in session.deleted:
        if isinstance(obj, FeatureSubscription) and obj.feature_key == FEATURE_KEY:
            orgs_off.add(obj.org_id)
        elif isinstance(obj, User):
            users.add(obj.id)
    if not (users or roles or orgs_off or orgs_on):
        return
    conn = session.connection()
    # Set-based statements: one per kind of change, however many rows the flush touched.
    if users:
        conn.execute(
            text("UPDATE hub_members SET is_active = false WHERE user_id IN :ids").bindparams(
                bindparam("ids", expanding=True)
            ),
            {"ids": list(users)},
        )
    if roles:
        conn.execute(
            text(
                "UPDATE hub_members SET is_active = false WHERE user_id IN "
                "(SELECT id FROM users WHERE custom_role_id IN :ids)"
            ).bindparams(bindparam("ids", expanding=True)),
            {"ids": list(roles)},
        )
    if orgs_off:
        conn.execute(
            text("UPDATE hub_members SET is_active = false WHERE org_id IN :ids").bindparams(
                bindparam("ids", expanding=True)
            ),
            {"ids": list(orgs_off)},
        )
        conn.execute(
            text("UPDATE hub_business_profiles SET is_active = false WHERE org_id IN :ids").bindparams(
                bindparam("ids", expanding=True)
            ),
            {"ids": list(orgs_off)},
        )
    if orgs_on - orgs_off:
        conn.execute(
            text("UPDATE hub_business_profiles SET is_active = true WHERE org_id IN :ids").bindparams(
                bindparam("ids", expanding=True)
            ),
            {"ids": list(orgs_on - orgs_off)},
        )


def register_membership_hook() -> None:
    if not getattr(register_membership_hook, "_registered", False):
        event.listen(Session, "after_flush", _after_flush, propagate=True)
        register_membership_hook._registered = True
