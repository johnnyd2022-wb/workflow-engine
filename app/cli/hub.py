"""``workflow hub ...``: Producer Hub operator commands (spec producer-hub A4, A14, A27).

- ``grant-admin`` / ``revoke-admin``: the platform Hub admin role. Off by default; there is no web
  route that grants it. A platform admin must still be an eligible member to use it.
- ``switch``: set or clear an organisation's override of a rollout switch (master or pillar).
- ``status``: an organisation's effective switches and entitlement.
Every change is recorded in ``hub_audit_events``.
"""

from uuid import UUID

import click

from app.core.db import db_session
from app.core.db.models.organisation import Organisation
from app.core.db.models.user import User
from app.core.security.tenant_scope import unscoped

ACTOR = "cli"


def _org(db, value: str) -> Organisation:
    try:
        org_id = UUID(value)
    except ValueError:
        raise click.UsageError("--org-id must be a UUID") from None
    org = db.get(Organisation, org_id)
    if org is None:
        raise click.UsageError(f"No organisation {org_id}")
    return org


def _user(db, email: str) -> User:
    user = db.query(User).filter(User.email == email.strip().lower()).first()
    if user is None:
        raise click.UsageError(f"No user with email {email}")
    return user


def _audit(db, org_id, action, target_type, target_id, details):
    from app.features.hub.models import HubAuditEvent

    db.add(
        HubAuditEvent(
            org_id=org_id,
            actor_user_id=None,
            actor_label=ACTOR,
            action=action,
            target_type=target_type,
            target_id=target_id,
            details={k: str(v) for k, v in details.items()},
        )
    )


@click.group(name="hub")
def hub():
    """Producer Hub: platform admins and rollout switches."""


@hub.command(name="grant-admin")
@click.option("--email", required=True, help="The user's email")
def grant_admin(email):
    """Make a user a platform Hub admin (manages groups, stories and moderation across Hub)."""
    from app.features.hub.models import HubPlatformAdmin

    db = db_session()
    try:
        with unscoped():  # operator CLI: names a user from outside any tenant
            user = _user(db, email)
            if db.get(HubPlatformAdmin, user.id) is None:
                db.add(HubPlatformAdmin(user_id=user.id, org_id=user.org_id, granted_by=ACTOR))
                _audit(db, user.org_id, "platform_admin_granted", "user", user.id, {})
                db.commit()
        click.echo(f"{user.email} is a platform Hub admin.")
    finally:
        db.close()


@hub.command(name="revoke-admin")
@click.option("--email", required=True, help="The user's email")
def revoke_admin(email):
    """Remove a user's platform Hub admin role."""
    from app.features.hub.models import HubPlatformAdmin

    db = db_session()
    try:
        with unscoped():
            user = _user(db, email)
            row = db.get(HubPlatformAdmin, user.id)
            if row is not None:
                db.delete(row)
                _audit(db, user.org_id, "platform_admin_revoked", "user", user.id, {})
                db.commit()
        click.echo(f"{user.email} is not a platform Hub admin.")
    finally:
        db.close()


def _print_status(db, org):
    from app.core.security.entitlements import org_has_feature
    from app.features.hub import FEATURE_KEY
    from app.features.hub.models import HubOrgSettings
    from app.features.hub.services.switches import SWITCHES, platform_default, switches_for

    row = db.get(HubOrgSettings, org.id)
    effective = switches_for(db, org.id)
    click.echo(f"{org.name} ({org.id}): hub entitlement {'on' if org_has_feature(db, org.id, FEATURE_KEY) else 'off'}")
    for switch in SWITCHES:
        override = getattr(row, switch, None) if row else None
        source = "default" if override is None else "override"
        click.echo(
            f"  {switch:<8} {'on ' if effective[switch] else 'off'}  ({source}; platform default "
            f"{'on' if platform_default(switch) else 'off'})"
        )


@hub.command(name="switch")
@click.option("--org-id", required=True, help="Organisation ID")
@click.option("--switch", "name", required=True, help="hub, offers, feed, dms, groups, events or stories")
@click.option("--on", "state", flag_value="on", help="Turn it on for this organisation")
@click.option("--off", "state", flag_value="off", help="Turn it off for this organisation")
@click.option("--default", "state", flag_value="default", help="Follow the platform default again")
def switch(org_id, name, state):
    """Set or clear an organisation's override of a Hub rollout switch."""
    from app.features.hub.services.switches import SWITCHES, set_switch

    if name not in SWITCHES:
        raise click.UsageError(f"--switch must be one of: {', '.join(SWITCHES)}")
    if state is None:
        raise click.UsageError("Choose --on, --off or --default")
    db = db_session()
    try:
        with unscoped():
            org = _org(db, org_id)
            value = {"on": True, "off": False, "default": None}[state]
            set_switch(db, org.id, name, value, actor=ACTOR)
            _audit(db, org.id, "switch_changed", "organisation", org.id, {"switch": name, "value": state})
            db.commit()
            _print_status(db, org)
    finally:
        db.close()


@hub.command(name="status")
@click.option("--org-id", required=True, help="Organisation ID")
def status(org_id):
    """An organisation's Hub entitlement and effective switches."""
    db = db_session()
    try:
        with unscoped():
            _print_status(db, _org(db, org_id))
    finally:
        db.close()
