"""Who is a Hub member, decided live on every Hub request (spec: Users & permissions).

A member is an active user, of an org with an active ``hub`` entitlement, holding ``hub.access``,
whose Hub membership is not suspended (by their org or by a platform Hub admin). Nothing here is
cached between requests, so removing someone from the org, changing their role or revoking the
entitlement cuts them off on their very next request.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy.orm import Session

from app.core.db.models.user import UserRole
from app.core.security.access_policy import access_expired, has_permission
from app.core.security.entitlements import org_has_feature
from app.core.utils.time import utc_now
from app.features.hub import FEATURE_KEY
from app.features.hub.models import HubBusinessProfile, HubMember, HubPlatformAdmin

_SEEN_EVERY = timedelta(minutes=5)


@dataclass(frozen=True)
class Viewer:
    """The signed-in member a Hub request acts as."""

    member: HubMember
    user: object
    is_platform_admin: bool
    switches: dict

    @property
    def id(self):
        return self.member.id

    @property
    def org_id(self):
        return self.member.org_id

    def can(self, permission: str) -> bool:
        return has_permission(self.user, permission)

    @property
    def speaks_for_business(self) -> bool:
        """Publishing offers and approving stories speak for the business: not for anyone whose
        access has an end date (spec A18)."""
        return getattr(self.user, "access_expires_at", None) is None

    def pillar(self, name: str) -> bool:
        return bool(self.switches.get(name))


class NotEligibleError(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _name_for(user) -> str:
    name = " ".join(part for part in (user.first_name, user.last_name) if part).strip()
    # Never fall back to the email: other businesses see this name (AC6). They can set one in Hub.
    return (name or "Hub member")[:120]


def org_entitled(db: Session, org_id) -> bool:
    return org_has_feature(db, org_id, FEATURE_KEY)


def ensure_business_profile(db: Session, org_id) -> HubBusinessProfile:
    profile = db.query(HubBusinessProfile).filter(HubBusinessProfile.org_id == org_id).first()
    if profile is None:
        from app.core.db.models.organisation import Organisation

        org = db.get(Organisation, org_id)
        profile = HubBusinessProfile(org_id=org_id, display_name=(org.name if org else "Business")[:120])
        db.add(profile)
        db.flush()
    elif not profile.is_active:
        profile.is_active = True
    return profile


def resolve_viewer(db: Session, user) -> Viewer:
    """The member for ``user``, creating their Hub profile on first visit; raises ``NotEligibleError``."""
    if user is None:
        raise NotEligibleError("signed_out")
    if not user.is_active or access_expired(user):
        raise NotEligibleError("inactive")
    if user.role == UserRole.AUDITOR:
        # Founder, 2026-11-28: no Hub for Auditors, including custom roles cloned from Auditor.
        _deactivate(db, user.id)
        raise NotEligibleError("auditor")
    from app.core.db.models.organisation import Organisation, OrganisationStatus
    from app.features.hub.services.switches import switches_for

    org = db.get(Organisation, user.org_id)
    if org is None or org.status != OrganisationStatus.ACTIVE:
        raise NotEligibleError("org_suspended")
    switches = switches_for(db, user.org_id)
    if not switches["hub"]:
        raise NotEligibleError("switched_off")
    if not org_entitled(db, user.org_id):
        _deactivate(db, user.id)
        raise NotEligibleError("not_entitled")
    if not has_permission(user, "hub.access"):
        _deactivate(db, user.id)
        raise NotEligibleError("no_permission")
    member = db.query(HubMember).filter(HubMember.user_id == user.id).first()
    if member is not None and member.org_id != user.org_id:
        # Defensive: a user row never changes org, but a member row must never cross one.
        raise NotEligibleError("org_mismatch")
    if member is None:
        ensure_business_profile(db, user.org_id)
        member = HubMember(user_id=user.id, org_id=user.org_id, display_name=_name_for(user))
        db.add(member)
        db.flush()
    if member.suspended:
        if member.is_active:
            member.is_active = False
            db.commit()
        raise NotEligibleError("suspended")
    now = utc_now()
    changed = False
    if not member.is_active:
        member.is_active = True
        ensure_business_profile(db, user.org_id)
        changed = True
    if member.last_seen_at is None or now - member.last_seen_at > _SEEN_EVERY:
        member.last_seen_at = now
        changed = True
    if changed or db.new:
        db.commit()
    is_admin = db.get(HubPlatformAdmin, user.id) is not None
    return Viewer(member=member, user=user, is_platform_admin=is_admin, switches=switches)


def _deactivate(db: Session, user_id) -> None:
    member = db.query(HubMember).filter(HubMember.user_id == user_id, HubMember.is_active.is_(True)).first()
    if member is not None:
        member.is_active = False
        db.commit()


def hub_tab_visible(db: Session, user) -> bool:
    """Whether the sidebar and phone tab bar show Hub: the same checks as ``resolve_viewer``,
    without creating anything (AC1, AC2b, AC36)."""
    if user is None or not user.is_active or access_expired(user) or user.role == UserRole.AUDITOR:
        return False
    if not has_permission(user, "hub.access"):
        return False
    from app.features.hub.services.switches import switches_for

    if not switches_for(db, user.org_id)["hub"] or not org_entitled(db, user.org_id):
        return False
    member = (
        db.query(HubMember.org_suspended_at, HubMember.platform_suspended_at)
        .filter(HubMember.user_id == user.id)
        .first()
    )
    return member is None or (member[0] is None and member[1] is None)
