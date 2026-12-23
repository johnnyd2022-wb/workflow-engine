"""Is another member (or business) live right now? Evaluated in SQL on every read (spec A6).

The requester's own access is checked in ``membership``. This answers the same question for
*other* members, so a person cut off by any route (deactivated, access end date passed, role or
custom role without ``hub.access``, Auditor, org suspended, entitlement revoked, Hub switched off
for their org, suspended in Hub) leaves the directory, the DM recipient list and order-request
notifications on the very next request, without waiting for the flush hook.

It reads only account-status columns, through Core ``table()`` objects so the tenant filter
(which binds to the ``TenantScoped`` ORM entities) is not involved and nothing else is loaded:
``users.(id, is_active, access_expires_at, role, custom_role_id)``, ``org_roles.(id,
permissions)``, ``organisations.(id, status)``, ``feature_subscriptions.(org_id, feature_key,
active)``. Never operational data.
"""

from __future__ import annotations

from sqlalchemy import and_, column, exists, false, func, literal, or_, select, table, true
from sqlalchemy.dialects.postgresql import JSONB

from app.core.security.tenant_scope import unscoped
from app.core.utils.time import utc_now
from app.features.hub import FEATURE_KEY
from app.features.hub.models import HubBusinessProfile, HubMember, HubOrgSettings
from app.features.hub.services.switches import platform_default

_users = table(
    "users",
    column("id"),
    column("org_id"),
    column("is_active"),
    column("access_expires_at"),
    column("role"),
    column("custom_role_id"),
)
_roles = table("org_roles", column("id"), column("permissions", JSONB))
_orgs = table("organisations", column("id"), column("status"))
_subs = table("feature_subscriptions", column("org_id"), column("feature_key"), column("active"))


def org_live_clause(org_id_column):
    """The org is active, holds the ``hub`` entitlement, and has Hub switched on."""
    switch = (
        select(HubOrgSettings.hub).where(HubOrgSettings.org_id == org_id_column).correlate_except(HubOrgSettings)
    ).scalar_subquery()
    default = true() if platform_default("hub") else false()
    return and_(
        exists().where(_orgs.c.id == org_id_column, _orgs.c.status == literal("ACTIVE")),
        exists().where(
            _subs.c.org_id == org_id_column,
            _subs.c.feature_key == literal(FEATURE_KEY),
            _subs.c.active.is_(True),
        ),
        func.coalesce(switch, default).is_(True),
    )


def member_live_clause(now=None):
    now = now or utc_now()
    user_ok = exists().where(
        _users.c.id == HubMember.user_id,
        _users.c.org_id == HubMember.org_id,
        _users.c.is_active.is_(True),
        or_(_users.c.access_expires_at.is_(None), _users.c.access_expires_at > now),
        _users.c.role != literal("AUDITOR"),
        or_(
            _users.c.custom_role_id.is_(None),
            exists().where(_roles.c.id == _users.c.custom_role_id, _roles.c.permissions.has_key("hub.access")),
        ),
    )
    return and_(
        HubMember.is_active.is_(True),
        HubMember.org_suspended_at.is_(None),
        HubMember.platform_suspended_at.is_(None),
        user_ok,
        org_live_clause(HubMember.org_id),
    )


def business_live_clause():
    return and_(HubBusinessProfile.is_active.is_(True), org_live_clause(HubBusinessProfile.org_id))


def live_member_ids(db, member_ids) -> set:
    ids = {i for i in member_ids if i is not None}
    if not ids:
        return set()
    return {row for (row,) in db.query(HubMember.id).filter(HubMember.id.in_(ids), member_live_clause())}


def live_org_ids(db, org_ids) -> set:
    ids = {i for i in org_ids if i is not None}
    if not ids:
        return set()
    # A public story is read by people with no organisation, and it is about someone else's.
    with unscoped():
        return {
            row
            for (row,) in db.query(HubBusinessProfile.org_id).filter(
                HubBusinessProfile.org_id.in_(ids), business_live_clause()
            )
        }


def live_business_orgs_select():
    return select(HubBusinessProfile.org_id).where(business_live_clause())


def publishers_of(db, org_id) -> list:
    """Live members of ``org_id`` who may handle its offers: ``hub.publish`` and no access end date.

    Built-in roles other than Auditor all hold ``hub.publish``; a custom role must list it.
    """
    can_publish = exists().where(
        _users.c.id == HubMember.user_id,
        _users.c.access_expires_at.is_(None),
        or_(
            _users.c.custom_role_id.is_(None),
            exists().where(_roles.c.id == _users.c.custom_role_id, _roles.c.permissions.has_key("hub.publish")),
        ),
    )
    return db.query(HubMember).filter(HubMember.org_id == org_id, member_live_clause(), can_publish).all()


def pillar_on_clause(org_id_column, pillar: str):
    """``pillar`` is switched on for the org that owns a row (A23)."""
    return and_(org_live_clause(org_id_column), pillar_switch_clause(org_id_column, pillar))


def pillar_switch_clause(org_id_column, pillar: str):
    """Check the pillar's setting independently of Hub eligibility (AC4's historical posts)."""
    override = (
        select(getattr(HubOrgSettings, pillar))
        .where(HubOrgSettings.org_id == org_id_column)
        .correlate_except(HubOrgSettings)
    ).scalar_subquery()
    default = true() if platform_default(pillar) else false()
    return func.coalesce(override, default).is_(True)


def pillar_on_for(db, org_id, pillar: str) -> bool:
    from app.features.hub.services.switches import switches_for

    return bool(switches_for(db, org_id).get(pillar)) and org_id in live_org_ids(db, {org_id})


def managers_of(db, org_id) -> list:
    """Live members of ``org_id`` who may approve stories: ``hub.manage`` and no access end date."""
    can_manage = exists().where(
        _users.c.id == HubMember.user_id,
        _users.c.access_expires_at.is_(None),
        or_(
            _users.c.custom_role_id.is_(None),
            exists().where(_roles.c.id == _users.c.custom_role_id, _roles.c.permissions.has_key("hub.manage")),
        ),
    )
    return db.query(HubMember).filter(HubMember.org_id == org_id, member_live_clause(), can_manage).all()
