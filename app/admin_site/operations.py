"""Platform admin operations: the one implementation behind the admin site and the admin CLI.

Each operation acts on an organisation named by the caller, so every one runs unscoped
(there is no tenant of its own to scope to) and names the organisation explicitly in its
queries. Each change is written to that organisation's audit log with who made it: an
admin's email from the site, or ``cli`` from the command line.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from uuid import UUID

from sqlalchemy import func, text
from sqlalchemy.orm import Session

from app.admin_site import db_role, documents
from app.admin_site.models import AdminOrgDocument, AdminOrgNote
from app.core.db import SessionLocal
from app.core.db.models.audit_log import AuditLog
from app.core.db.models.feature_subscription import FeatureSubscription
from app.core.db.models.org_role import OrgRole
from app.core.db.models.organisation import Organisation, OrganisationStatus
from app.core.db.models.site import Site
from app.core.db.models.trusted_device import TrustedDevice
from app.core.db.models.two_factor_backup_code import TwoFactorBackupCode
from app.core.db.models.user import User, UserRole
from app.core.db.models.user_identity import UserIdentity
from app.core.db.repositories.audit_repo import AuditRepository
from app.core.db.repositories.feature_subscription_repo import FeatureSubscriptionRepository
from app.core.db.repositories.organisation_repo import OrganisationRepository
from app.core.db.repositories.trusted_device_repo import TrustedDeviceRepository
from app.core.db.repositories.user_repo import EmailConflictError, UserRepository
from app.core.security.access_policy import ROLE_LABELS
from app.core.security.auth_service import AuthService
from app.core.security.org_access import end_org_sessions
from app.core.security.org_manager import OrgManager
from app.core.security.people import (
    CUSTOM_PREFIX,
    PeopleError,
    active_admins,
    issue_invite,
    parse_access_expiry,
    role_value,
    validate_new_password,
)
from app.core.security.role_edits import check_person_edit
from app.core.security.tenant_scope import tenant_scope, unscoped
from app.core.utils.seen_edits import ChangedElsewhereError
from app.core.utils.time import nz_day
from app.features.passkeys.repositories.passkey_repo import PasskeyRepository
from app.features.session_revocation.services.session_ids import cut_streams, end_user_sessions
from app.observability import get_logger

LOGGER = get_logger(__name__)

CLI_ACTOR = "cli"
PAGE_SIZE = 50
SIGN_IN_ACTIONS = ("login", "login_google")
# Features that are switched on per organisation (`feature_subscriptions`).
KNOWN_FEATURES = ("compliant", "costing", "hub")  # hub: Producer Hub (spec producer-hub A21)


class AdminOperationError(ValueError):
    """The request cannot be carried out; the message is safe to show the admin."""


@dataclass(frozen=True)
class OrganisationSummary:
    id: UUID
    name: str
    status: OrganisationStatus
    created_at: datetime
    user_count: int


def _audit(org_id: UUID, action: str, entity: str, entity_id: UUID | None, actor: str, **details) -> None:
    """Record the change against the organisation. Never fails the operation it describes."""
    LOGGER.info("admin_operation", action=action, entity=entity, org_id=str(org_id), actor=actor)
    db = SessionLocal()
    try:
        with unscoped():
            AuditRepository(db).write_log(
                org_id=org_id,
                user_id=None,
                action=f"platform_admin.{action}",
                entity=entity,
                entity_id=entity_id,
                metadata={"platform_admin": actor, **details},
            )
    except Exception as exc:
        LOGGER.warning("admin_audit_write_failed", action=action, reason=type(exc).__name__)
        db.rollback()
    finally:
        db.close()


def parse_id(value, what: str = "ID") -> UUID:
    try:
        return value if isinstance(value, UUID) else UUID(str(value))
    except (ValueError, TypeError):
        raise AdminOperationError(f"Invalid {what}: {value}") from None


def _clean_email(value) -> str:
    email = (value or "").strip().lower() if isinstance(value, str) else ""
    if len(email) > 255 or email.count("@") != 1 or not all(email.split("@")) or " " in email:
        raise AdminOperationError("Enter a valid email address.")
    return email


def _role(value) -> UserRole:
    if value in (UserRole.ADMIN, "admin"):
        return UserRole.ADMIN
    if value in (UserRole.MEMBER, "member"):
        return UserRole.MEMBER
    raise AdminOperationError("Role must be admin or member.")


def _check_password(password: str) -> None:
    try:
        validate_new_password(password)
    except PeopleError as exc:
        raise AdminOperationError(str(exc)) from None
    if len(password.encode("utf-8")) > 72:
        raise AdminOperationError("Password is too long.")


# ── Organisations ──────────────────────────────────────────────────────────────


def list_organisations(
    db: Session, *, search: str = "", status: OrganisationStatus | None = None, limit: int = PAGE_SIZE, offset: int = 0
) -> tuple[list[OrganisationSummary], int]:
    """One page of organisations, newest first, with how many matched in total."""
    with unscoped():
        query = db.query(Organisation)
        if search.strip():
            literal = search.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            query = query.filter(Organisation.name.ilike(f"%{literal}%", escape="\\"))
        if status is not None:
            query = query.filter(Organisation.status == status)
        total = query.count()
        orgs = query.order_by(Organisation.created_at.desc(), Organisation.id).limit(limit).offset(offset).all()
        counts = {}
        if orgs:
            counts = dict(
                db.query(User.org_id, func.count(User.id))
                .filter(User.org_id.in_([org.id for org in orgs]))
                .group_by(User.org_id)
                .all()
            )
    return [OrganisationSummary(o.id, o.name, o.status, o.created_at, counts.get(o.id, 0)) for o in orgs], total


def get_organisation(db: Session, org_id) -> Organisation:
    with unscoped():
        org = OrganisationRepository(db).get_org_by_id(parse_id(org_id, "organisation ID"))
    if org is None:
        raise AdminOperationError(f"Organisation not found: {org_id}")
    return org


def create_organisation(
    db: Session, *, name: str, admin_email: str, password: str | None = None, actor: str
) -> tuple[Organisation, User, str | None]:
    """Create an organisation and its first admin.

    With a password the admin can sign in straight away (the CLI's behaviour). Without one
    the admin is invited: the returned one-time token goes in a link they open to choose
    their own password, so no one else ever knows it.
    """
    name = (name or "").strip()
    if not name or len(name) > 255:
        raise AdminOperationError("Enter an organisation name of up to 255 characters.")
    email = _clean_email(admin_email)
    with unscoped():
        if password is not None:
            _check_password(password)
            try:
                org, user = OrgManager(db).create_org_with_admin_user(name, email, password)
            except ValueError as exc:
                raise AdminOperationError(str(exc)) from None
            token = None
        else:
            org_repo, user_repo = OrganisationRepository(db), UserRepository(db)
            if org_repo.get_org_by_name(name):
                raise AdminOperationError(f"Organisation with name '{name}' already exists")
            if user_repo.get_user_by_email(email):
                raise AdminOperationError(f"User with email '{email}' already exists")
            org = org_repo.create_org(name)
            user, token = _invite(db, org.id, email, UserRole.ADMIN)
    _audit(org.id, "create", "organisation", org.id, actor, name=org.name, admin_email=email, invited=bool(token))
    return org, user, token


def set_organisation_status(db: Session, org_id, status: OrganisationStatus, *, actor: str) -> Organisation:
    """Suspend an organisation (its people can no longer sign in) or make it active again."""
    org = get_organisation(db, org_id)
    with unscoped():
        # Read again under the lock: an admin may be closing the account right now, and suspending over
        # that would leave a closure that can be neither erased nor cancelled.
        held = (
            db.query(Organisation).filter(Organisation.id == org.id).populate_existing().with_for_update().one_or_none()
        )
    if held is None:  # erased while we waited for the lock
        raise AdminOperationError(f"Organisation not found: {org_id}")
    if OrganisationStatus.CLOSING in (org.status, status):
        # ACCOUNT-CLOSE: a closure is ended only by cancelling it, which also closes its record.
        raise AdminOperationError("This organisation is closing. Cancel the closure instead.")
    if org.status == status:
        return org
    before = org.status
    if status == OrganisationStatus.SUSPENDED:
        # SUSPENDED-ORG-LOCKOUT: every session ends with the status change (one commit), and stays
        # ended if the organisation is reactivated later.
        end_org_sessions(db, org.id)
    elif before == OrganisationStatus.SUSPENDED and status == OrganisationStatus.ACTIVE:
        from app.features.billing.service import resume_after_suspension

        resume_after_suspension(db, org.id)
    with unscoped():
        org = OrganisationRepository(db).update_org(org.id, status=status)
    if status == OrganisationStatus.SUSPENDED:
        # Every open Pulse stream in the org ends now; Flask refuses the re-ticket (SESSION-END-ON-ACCOUNT-CHANGE).
        cut_streams(db, None, org.id, event="pulse_org_disconnect_failed")
    _audit(org.id, "set_status", "organisation", org.id, actor, before=before.value, after=status.value)
    return org


def open_closure(db: Session, org_id):
    """The organisation's open closure (ACCOUNT-CLOSE), or None."""
    from app.features.account_closure import service as closure_service

    return closure_service.open_closure(db, get_organisation(db, org_id).id)


def cancel_closure(db: Session, org_id, closure_id, *, actor: str) -> Organisation:
    """Reopen a closing organisation on the customer's request. Sign-in works again at once."""
    from app.features.account_closure import service as closure_service

    org = get_organisation(db, org_id)
    try:
        closure_service.cancel_closure(db, org.id, actor=actor, closure_id=closure_id)
    except closure_service.ClosureError as exc:
        raise AdminOperationError(exc.message) from None
    _audit(org.id, "cancel_closure", "organisation", org.id, actor)
    return org


def mark_for_erasing(db: Session, org_id, closure_id, confirm_name: str, *, actor: str) -> Organisation:
    """End a closing organisation's grace period now (written request only); the daily job then erases it.

    ``closure_id`` is the closure the form was shown for: it is re-checked, and the name, under lock, so an
    old form can't mark a later closure."""
    from app.features.account_closure import service as closure_service

    org = get_organisation(db, org_id)
    if (confirm_name or "").strip() != org.name:
        raise AdminOperationError("Type the organisation's name exactly to mark it for erasing.")
    try:
        closure_service.mark_for_erasing(db, org.id, actor=actor, closure_id=closure_id, confirm_name=confirm_name)
    except closure_service.ClosureError as exc:
        raise AdminOperationError(exc.message) from None
    _audit(org.id, "mark_for_erasing", "organisation", org.id, actor)
    return org


def erase_enabled() -> bool:
    """Whether the daily job erases closed organisations in this environment."""
    from app.features.account_closure import service as closure_service

    return closure_service.erase_enabled()


def rename_organisation(db: Session, org_id, name: str, *, actor: str) -> Organisation:
    org = get_organisation(db, org_id)
    name = (name or "").strip()
    if not name or len(name) > 255:
        raise AdminOperationError("Enter an organisation name of up to 255 characters.")
    if name == org.name:
        return org
    before = org.name
    with unscoped():
        repo = OrganisationRepository(db)
        if repo.get_org_by_name(name):
            raise AdminOperationError(f"Organisation with name '{name}' already exists")
        org = repo.update_org(org.id, name=name)
    _audit(org.id, "rename", "organisation", org.id, actor, before=before, after=name)
    return org


def _billed_invoices(db: Session, org_id, issuer) -> list:
    """``billing.list_invoices``, read through the view: the site may not read ``xero_invoices`` (db_role.py)."""
    from app.features.billing import service as billing

    today = billing.nz_today()
    rows = db.execute(
        text("SELECT * FROM admin_billing_invoices WHERE billed_org_id = :org_id AND issuer_org_id = :issuer"),
        {"org_id": org_id, "issuer": issuer},
    ).all()
    invoices = [
        billing.Invoice(
            id=row.id,
            number=row.invoice_number or "Invoice",
            issued_on=row.date,
            due_on=row.due_date,
            total=Decimal(row.total or 0),
            amount_due=Decimal(row.amount_due or 0),
            currency=(row.currency_code or "NZD").upper(),
            status=billing._status(row, today),
        )
        for row in rows
    ]
    overdue = sorted((i for i in invoices if i.status == "overdue"), key=lambda i: (i.due_on, i.number))
    rest = [i for i in invoices if i.status != "overdue"]
    return overdue + sorted(rest, key=lambda i: (i.issued_on or date.min, i.number), reverse=True)


def billing_view(db: Session, org_id) -> dict:
    """The organisation's plan and biz-e's invoices to it, and whether invoices can be made at all."""
    from app.features.billing import service as billing
    from app.features.crm.models.sales_invoice import SalesInvoiceSettings
    from app.ui.legal import PLANS

    org = get_organisation(db, org_id)
    issuer = billing.issuer_org_id()
    ready = False
    if issuer is not None:
        with tenant_scope(issuer):
            # These columns only: the site's database role may read no others (db_role.py).
            details = (
                db.query(
                    SalesInvoiceSettings.legal_name,
                    SalesInvoiceSettings.gst_registered,
                    SalesInvoiceSettings.gst_number,
                )
                .filter(SalesInvoiceSettings.org_id == issuer)
                .one_or_none()
            )
        ready = bool(
            details
            and (details.legal_name or "").strip()
            and details.gst_registered is not None
            and (not details.gst_registered or (details.gst_number or "").strip())
        )
    row = billing.get_billing(db, org.id)
    return {
        "row": row,
        # The hourly run should have moved this date on: something stopped it, and only its log says what.
        "missed": bool(
            ready
            and org.status == OrganisationStatus.ACTIVE
            and row is not None
            and row.next_invoice_on is not None
            and row.next_invoice_on < billing.nz_today()
        ),
        "plans": PLANS,
        "invoices": _billed_invoices(db, org.id, issuer),
        "is_issuer": issuer == org.id,
        "configured": issuer is not None,
        "ready": ready,
    }


def set_billing(db: Session, org_id, *, plan_name: str, price: str, period: str, next_invoice_on: str, actor: str):
    """Put a customer on a plan, or change it. A next invoice date starts automatic invoices."""
    from app.features.billing import service as billing

    org = get_organisation(db, org_id)
    if org.id == billing.issuer_org_id():
        raise AdminOperationError("biz-e's own organisation issues the invoices, so it isn't billed.")
    if len(plan_name) > 100:
        raise AdminOperationError("Enter a plan name of up to 100 characters.")
    try:
        amount = Decimal(price) if price else None
        if amount is not None and not amount.is_finite():
            raise InvalidOperation
    except InvalidOperation:
        raise AdminOperationError("Enter the price as a number, such as 250.00.") from None
    try:
        when = date.fromisoformat(next_invoice_on) if next_invoice_on else None
    except ValueError:
        raise AdminOperationError("Enter a valid date for the next invoice.") from None
    try:
        row = billing.set_plan(
            db, org.id, plan_name=plan_name or None, price=amount, period=period, next_invoice_on=when
        )
    except billing.BillingError as exc:
        db.rollback()
        raise AdminOperationError(str(exc)) from None
    _audit(
        org.id,
        "set_billing",
        "organisation",
        org.id,
        actor,
        plan=row.plan_name,
        price=str(row.price) if row.price is not None else None,
        period=row.period,
        next_invoice_on=when.isoformat() if when else None,
    )
    return row


def organisation_overview(db: Session, org_id) -> dict:
    """What support needs to see about an organisation before asking the customer anything."""
    # Imported here: Sales is an optional area and its models are not loaded by every caller.
    from app.features.crm.models.xero_tenant import XeroTenant

    org = get_organisation(db, org_id)
    with unscoped():
        sites = db.query(func.count(Site.id)).filter(Site.org_id == org.id).scalar()
        xero = (
            db.query(XeroTenant)
            .filter(XeroTenant.org_id == org.id, XeroTenant.is_connected.is_(True))
            .order_by(XeroTenant.connected_at.desc())
            .first()
        )
        last_sign_ins = dict(
            db.query(AuditLog.user_id, func.max(AuditLog.timestamp))
            .filter(AuditLog.org_id == org.id, AuditLog.action.in_(SIGN_IN_ACTIONS))
            .group_by(AuditLog.user_id)
            .all()
        )
        google_linked = {
            user_id for (user_id,) in db.query(UserIdentity.user_id).filter(UserIdentity.org_id == org.id).all()
        }
    return {
        "go_live_date": org.go_live_date,
        "sites": sites,
        "multiple_sites": bool(org.multiple_sites_enabled),
        "contract_materials": bool(org.contract_materials_enabled),
        "xero_name": (xero.xero_tenant_name or "Connected") if xero else None,
        "xero_last_sync": xero.last_successful_sync_at if xero else None,
        "last_sign_ins": last_sign_ins,
        "last_sign_in": max(last_sign_ins.values(), default=None),
        "google_linked": google_linked,
    }


def disconnect_xero(db: Session, org_id, *, actor: str) -> Organisation:
    """Drop an organisation's Xero connection when it is stuck, so the customer can connect
    again from Sales. The stored token is invalidated here; it is not revoked at Xero (that
    needs the token key, which the admin site is not given), so it simply lapses."""
    from app.features.crm.repositories.xero_tenant_repo import XeroTenantRepository
    from app.features.crm.repositories.xero_token_repo import XeroTokenRepository

    org = get_organisation(db, org_id)
    if organisation_overview(db, org.id)["xero_name"] is None:
        raise AdminOperationError(f"{org.name} is not connected to Xero.")
    with unscoped():
        XeroTokenRepository(db).invalidate(org.id)
        XeroTenantRepository(db).mark_disconnected(org.id)
        db.commit()
    _audit(org.id, "disconnect_xero", "organisation", org.id, actor)
    return org


def needs_attention(db: Session, *, limit: int = 25) -> dict:
    """People and organisations likely to need help, across the platform: who is locked out,
    whose invite or access has run out, and which organisations have no admin who can sign in.
    Each entry is ``(rows, total)``; rows are ``(user, organisation)`` or organisations."""
    now = datetime.now(UTC)

    def people(*conditions):
        query = (
            db.query(User, Organisation)
            .join(Organisation, Organisation.id == User.org_id)
            .filter(Organisation.status == OrganisationStatus.ACTIVE, *conditions)
        )
        return [(user, org) for user, org in query.order_by(User.email).limit(limit).all()], query.with_entities(
            User.id
        ).count()

    with unscoped():
        has_admin = (
            db.query(User.id)
            .filter(User.org_id == Organisation.id, User.role == UserRole.ADMIN, User.is_active.is_(True))
            .filter((User.access_expires_at.is_(None)) | (User.access_expires_at > now))
            .exists()
        )
        no_admin = db.query(Organisation).filter(Organisation.status == OrganisationStatus.ACTIVE, ~has_admin)
        return {
            "locked": people(User.account_locked_until > now),
            "invite_expired": people(
                User.is_active.is_(False), User.invite_token_hash.isnot(None), User.invite_expires_at < now
            ),
            "access_expired": people(User.is_active.is_(True), User.access_expires_at < now),
            "no_admin": (no_admin.order_by(Organisation.created_at.desc()).limit(limit).all(), no_admin.count()),
        }


def list_audit(
    db: Session, org_id, *, user_id=None, limit: int = PAGE_SIZE, offset: int = 0
) -> tuple[list[tuple], int]:
    """One page of an organisation's audit log, newest first: (entry, user email or None).
    With ``user_id``, only what that person did and what was done to their account."""
    org = get_organisation(db, org_id)
    scope = [AuditLog.org_id == org.id]
    if user_id is not None:
        person = parse_id(user_id, "user ID")
        scope.append((AuditLog.user_id == person) | ((AuditLog.entity == "user") & (AuditLog.entity_id == person)))
    with unscoped():
        total = db.query(func.count(AuditLog.id)).filter(*scope).scalar()
        rows = (
            db.query(AuditLog, User.email)
            .outerjoin(User, (User.id == AuditLog.user_id) & (User.org_id == AuditLog.org_id))
            .filter(*scope)
            .order_by(AuditLog.timestamp.desc(), AuditLog.id)
            .limit(limit)
            .offset(offset)
            .all()
        )
    return [(entry, email) for entry, email in rows], total


# ── Users ──────────────────────────────────────────────────────────────────────


def find_people(db: Session, search: str, *, limit: int = PAGE_SIZE) -> list[tuple[User, Organisation]]:
    """People in any organisation whose email contains ``search``. Support requests arrive
    as an email address, not an organisation."""
    search = (search or "").strip().lower()
    if len(search) < 3:
        return []
    literal = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    with unscoped():
        rows = (
            db.query(User, Organisation)
            .join(Organisation, Organisation.id == User.org_id)
            .filter(User.email.ilike(f"%{literal}%", escape="\\"))
            .order_by(User.email)
            .limit(limit)
            .all()
        )
    return [(user, org) for user, org in rows]


def get_user(db: Session, org_id, user_id) -> User:
    org = get_organisation(db, org_id)
    with unscoped():
        return _user_in_org(db, org, user_id=user_id)


def list_users(db: Session, org_id, *, active_only: bool = False) -> list[User]:
    org = get_organisation(db, org_id)
    with unscoped():
        users = UserRepository(db).list_users_for_org(org.id, active_only=active_only)
    return sorted(users, key=lambda user: user.email)


def _invite(db: Session, org_id: UUID, email: str, role: UserRole) -> tuple[User, str]:
    """An inactive account with an unusable password and a one-time setup token."""
    try:
        user = UserRepository(db).create_user(
            org_id=org_id,
            email=email,
            password_hash=AuthService.hash_password(secrets.token_urlsafe(48)),
            role=role,
            is_active=False,
        )
    except EmailConflictError:
        raise AdminOperationError(f"User with email '{email}' already exists") from None
    token = issue_invite(user)
    db.commit()
    return user, token


def create_user(
    db: Session, org_id, *, email: str, role="member", password: str | None = None, actor: str
) -> tuple[User, str | None]:
    """Add a person to an organisation: active with a password, or invited without one."""
    org = get_organisation(db, org_id)
    email, user_role = _clean_email(email), _role(role)
    with unscoped():
        user_repo = UserRepository(db)
        if user_repo.get_user_by_email(email):
            raise AdminOperationError(f"User with email '{email}' already exists")
        if password is None:
            user, token = _invite(db, org.id, email, user_role)
        else:
            _check_password(password)
            token = None
            try:
                user = user_repo.create_user(
                    org_id=org.id,
                    email=email,
                    password_hash=AuthService.hash_password(password),
                    role=user_role,
                    is_active=True,
                )
            except EmailConflictError:
                raise AdminOperationError(f"User with email '{email}' already exists") from None
    _audit(org.id, "create", "user", user.id, actor, email=email, role=user_role.value, invited=bool(token))
    return user, token


def _user_in_org(db: Session, org: Organisation, *, user_id=None, email: str | None = None) -> User:
    repo = UserRepository(db)
    if user_id is not None:
        user = repo.get_user_by_id(parse_id(user_id, "user ID"), org_id=org.id)
    else:
        user = repo.get_user_by_email(email or "", org_id=org.id)
    if user is None:
        raise AdminOperationError(f"No user '{email or user_id}' in organisation {org.id}")
    return user


def reissue_invite(db: Session, org_id, user_id, *, actor: str) -> tuple[User, str]:
    """A fresh setup link for someone who has not accepted yet; the old link stops working."""
    org = get_organisation(db, org_id)
    with unscoped():
        user = _user_in_org(db, org, user_id=user_id)
        if user.is_active or not user.invite_token_hash:
            raise AdminOperationError(f"{user.email} has already set up their account.")
        token = issue_invite(user)
        db.commit()
    _audit(org.id, "reissue_invite", "user", user.id, actor, email=user.email)
    return user, token


def _signin_state(db: Session, user: User) -> tuple[bool, bool]:
    if db.scalar(text("SELECT current_user")) in db_role.ROLES:
        password, totp = db.execute(
            text("SELECT * FROM public.admin_signin_state(:org, :person)"),
            {"org": user.org_id, "person": user.id},
        ).one()
        return password, totp
    return bool(user.password_hash), bool(user.totp_secret)


def _audit_reset(db: Session, user: User, actor: str, action: str) -> None:
    """The repository commit must persist both the reset and its audit record."""
    LOGGER.info("admin_operation", action=action, entity="user", org_id=str(user.org_id), actor=actor)
    db.add(
        AuditLog(
            org_id=user.org_id,
            entity="user",
            entity_id=user.id,
            action=f"platform_admin.{action}",
            meta_data={"platform_admin": actor, "email": user.email},
        )
    )


def reset_password(
    db: Session, org_id, *, email: str | None = None, user_id=None, password: str | None = None, actor: str
) -> tuple[User, str]:
    """Set a new password and clear any lockout. Without ``password`` a random one is
    generated; either way it is returned so the caller can pass it on once."""
    org = get_organisation(db, org_id)
    if password is None:
        password = secrets.token_urlsafe(18)
    else:
        _check_password(password)
    with unscoped():
        repo = UserRepository(db)
        user = _user_in_org(db, org, user_id=user_id, email=email)
        _audit_reset(db, user, actor, "reset_password")
        user = repo.update_user(user.id, org_id=org.id, password_hash=AuthService.hash_password(password))
        repo.reset_failed_login_attempts(user.id)
        repo.unlock_account(user.id)
        # The new password ended their sessions (GL-A02); their Pulse streams end too.
        cut_streams(db, user.id, user.org_id)
    return user, password


def unlock_user(db: Session, org_id, user_id, *, actor: str) -> User:
    """Clear a sign-in lockout without touching the password."""
    org = get_organisation(db, org_id)
    with unscoped():
        user = _user_in_org(db, org, user_id=user_id)
        UserRepository(db).unlock_account(user.id)
    _audit(org.id, "unlock", "user", user.id, actor, email=user.email)
    return user


def _keeps_an_admin(db: Session, org: Organisation, user: User) -> None:
    """Refuse a change that would leave the organisation with no one able to administer it."""
    admins = active_admins(UserRepository(db).list_users_for_org(org.id))
    if [admin.id for admin in admins] == [user.id]:
        raise AdminOperationError(f"{user.email} is the organisation's only admin. Make someone else an admin first.")


def set_user_role(db: Session, org_id, user_id, role, *, actor: str) -> User:
    org, new_role = get_organisation(db, org_id), _role(role)
    with unscoped():
        user = _user_in_org(db, org, user_id=user_id)
        if user.role == new_role:
            return user
        if user.role not in (UserRole.ADMIN, UserRole.MEMBER):
            raise AdminOperationError(f"{user.email} has the role {user.role.value}; change it in the app.")
        if new_role != UserRole.ADMIN:
            _keeps_an_admin(db, org, user)
        before = user.role
        user = UserRepository(db).update_user(user.id, org_id=org.id, role=new_role)
        # Sessions stay (permissions are read per request); streams re-ticket under the new role.
        cut_streams(db, user.id, user.org_id)
    _audit(org.id, "set_role", "user", user.id, actor, email=user.email, before=before.value, after=new_role.value)
    return user


def set_user_active(db: Session, org_id, user_id, active: bool, *, actor: str) -> User:
    """Deactivate someone (they can no longer sign in; nothing is deleted) or bring them back."""
    org = get_organisation(db, org_id)
    with unscoped():
        user = _user_in_org(db, org, user_id=user_id)
        if bool(user.is_active) == active:
            return user
        if active and user.invite_token_hash:
            raise AdminOperationError(f"{user.email} has not accepted their invite yet. Send them a new setup link.")
        if not active:
            _keeps_an_admin(db, org, user)
        user = UserRepository(db).update_user(user.id, org_id=org.id, is_active=active)
        if not active:
            end_user_sessions(db, user)  # and they stay ended if the person is brought back
    _audit(org.id, "reactivate" if active else "deactivate", "user", user.id, actor, email=user.email)
    return user


def change_user_email(db: Session, org_id, user_id, email: str, *, actor: str) -> User:
    org, email = get_organisation(db, org_id), _clean_email(email)
    with unscoped():
        user = _user_in_org(db, org, user_id=user_id)
        before = user.email
        if email == before:
            return user
        try:
            user = UserRepository(db).update_user(user.id, org_id=org.id, email=email)
        except EmailConflictError:
            raise AdminOperationError(f"User with email '{email}' already exists") from None
    _audit(org.id, "change_email", "user", user.id, actor, before=before, after=email)
    return user


def reset_two_factor(db: Session, org_id, user_id, *, actor: str) -> User:
    """Switch 2FA off for someone who has lost their authenticator, with everything tied to
    that enrolment: backup codes, remembered devices and passkeys. An admin is asked to enrol again
    the next time they sign in."""
    org = get_organisation(db, org_id)
    with unscoped():
        user = _user_in_org(db, org, user_id=user_id)
        db.refresh(user, with_for_update={"key_share": True})
        if not user.two_factor_enabled and not _signin_state(db, user)[1]:
            raise AdminOperationError(f"{user.email} does not have 2FA switched on.")
        db.query(TwoFactorBackupCode).filter(
            TwoFactorBackupCode.org_id == org.id, TwoFactorBackupCode.user_id == user.id
        ).delete(synchronize_session=False)
        TrustedDeviceRepository(db).delete_user_devices(user.id)
        # Passkeys belong to the same enrolment (wb AUTH-PASSKEYS): a person who lost their devices loses them too.
        PasskeyRepository(db).delete_all_for_user(org.id, user.id)
        _audit_reset(db, user, actor, "reset_two_factor")
        UserRepository(db).disable_two_factor(user.id)  # commits
        end_user_sessions(db, user)  # whoever holds the lost devices is signed out too
    return user


def role_names(db: Session, org_id: UUID) -> dict[str, str]:
    """Every role in the organisation, its own ones included, by the value ``role_value`` gives."""
    names = {role.value: label for role, label in ROLE_LABELS.items()}
    with unscoped():
        own = db.query(OrgRole.id, OrgRole.name).filter(OrgRole.org_id == org_id).all()
    return names | {f"{CUSTOM_PREFIX}{role_id}": name for role_id, name in own}


def set_access_expiry(db: Session, org_id, user_id, until, *, actor: str, page: dict | None = None) -> User:
    """Give someone's access an end date, or extend it: ``until`` is a date (YYYY-MM-DD, to
    the end of that day in New Zealand). Empty removes the limit, which an auditor cannot have.

    ``page`` is given for a change made on the site: its ``seen`` holds the role and end date the page showed, so it
    can't undo what somebody else set meanwhile (``role_edits.py``). The command line has no page to be out of date."""
    org = get_organisation(db, org_id)
    with unscoped():
        user = _user_in_org(db, org, user_id=user_id)
        # The organisation's own admins hold this row too when they change either.
        db.refresh(user, ["role", "custom_role_id", "access_expires_at"], with_for_update={"key_share": True})
        before = user.access_expires_at
        shown = ((page or {}).get("seen") or {}).get("access_expires_at")
        if shown and until == nz_day(datetime.fromisoformat(shown)):
            # The page shows only the day. Saving it untouched would move an earlier cutoff to the end of that day.
            db.commit()
            return user
        try:
            expires = parse_access_expiry(until, user.role)
            if page is not None:
                now = {"role": role_value(user), "access_expires_at": before}
                check_person_edit(now, {**page, "access_expires_at": until}, role_names(db, org.id), expires=expires)
        except (PeopleError, ChangedElsewhereError) as exc:
            raise AdminOperationError(str(exc)) from None
        user.access_expires_at = expires
        db.commit()
    _audit(
        org.id,
        "set_access_expiry",
        "user",
        user.id,
        actor,
        email=user.email,
        before=before.isoformat() if before else None,
        after=expires.isoformat() if expires else None,
    )
    return user


def unlink_google(db: Session, org_id, user_id, *, actor: str) -> User:
    """Remove someone's Google sign-in link, e.g. when they linked the wrong Google account.
    They must have a password to fall back on."""
    org = get_organisation(db, org_id)
    with unscoped():
        user = _user_in_org(db, org, user_id=user_id)
        linked = db.query(UserIdentity).filter(UserIdentity.org_id == org.id, UserIdentity.user_id == user.id)
        if linked.count() == 0:
            raise AdminOperationError(f"{user.email} has no Google account linked.")
        if not _signin_state(db, user)[0]:
            raise AdminOperationError(f"{user.email} signs in with Google only. Reset their password first.")
        linked.delete(synchronize_session=False)
        db.commit()
        end_user_sessions(db, user)  # sessions the wrong Google account signed in end
    _audit(org.id, "unlink_google", "user", user.id, actor, email=user.email)
    return user


def remembered_devices(db: Session, user: User) -> int:
    with unscoped():
        return (
            db.query(func.count(TrustedDevice.id))
            .filter(TrustedDevice.org_id == user.org_id, TrustedDevice.user_id == user.id)
            .scalar()
        )


def forget_devices(db: Session, org_id, user_id, *, actor: str) -> tuple[User, int]:
    """Forget every browser that may skip 2FA for this person, e.g. after a lost laptop.
    Their next sign-in anywhere asks for a code."""
    org = get_organisation(db, org_id)
    with unscoped():
        user = _user_in_org(db, org, user_id=user_id)
        removed = TrustedDeviceRepository(db).delete_user_devices(user.id)
        db.commit()
        end_user_sessions(db, user)  # a lost laptop's open session ends too, not only its 2FA skip
    _audit(org.id, "forget_devices", "user", user.id, actor, email=user.email, removed=removed)
    return user, removed


def is_locked(user: User) -> bool:
    return bool(user.account_locked_until and user.account_locked_until > datetime.now(UTC))


def get_backup_codes(db: Session, org_id, user_id, *, actor: str) -> tuple[User, list[tuple[str, bool]]]:
    """Someone's 2FA backup codes, decrypted, as (code, already used). For a person who is
    locked out and has lost both their authenticator and their own copy of the codes: read
    one unused code to them once you are sure who they are. Every look is audited."""
    from app.core.db.repositories.backup_code_repo import BackupCodeRepository
    from app.core.security.backup_code_encryption import BackupCodeEncryption

    org = get_organisation(db, org_id)
    with unscoped():
        user = _user_in_org(db, org, user_id=user_id)
        if not user.two_factor_enabled:
            raise AdminOperationError(f"{user.email} does not have 2FA switched on.")
        try:
            encryption = BackupCodeEncryption()
        except RuntimeError:
            raise AdminOperationError("This site has not been given the backup-code key.") from None
        restricted = db.scalar(text("SELECT current_user")) in db_role.ROLES
        if restricted:
            rows = db.execute(
                text("SELECT * FROM public.admin_recovery_codes(:org, :person, :actor)"),
                {"org": org.id, "person": user.id, "actor": actor},
            ).all()
            # Commit the access record before displaying any code.
            db.commit()
            LOGGER.info("admin_operation", action="view_backup_codes", entity="user", org_id=str(org.id), actor=actor)
        else:
            rows = BackupCodeRepository(db, encryption).get_all_codes_for_user(user.id)
        if not rows:
            raise AdminOperationError(f"{user.email} has no backup codes. Reset their 2FA instead.")
        try:
            codes = [(encryption.decrypt(row.encrypted_code), bool(row.consumed)) for row in rows]
        except Exception:
            raise AdminOperationError("The backup codes could not be decrypted with this site's key.") from None
    if not restricted:
        _audit(org.id, "view_backup_codes", "user", user.id, actor, email=user.email)
    return user, codes


# ── Notes and documents ────────────────────────────────────────────────────────
# Internal to biz-e: the organisation never sees these, so they are not written to its
# audit log. Each row carries who added it; removals go to the application log.


def list_notes(db: Session, org_id) -> list[AdminOrgNote]:
    org = get_organisation(db, org_id)
    with unscoped():
        return (
            db.query(AdminOrgNote)
            .filter(AdminOrgNote.org_id == org.id)
            .order_by(AdminOrgNote.created_at.desc(), AdminOrgNote.id)
            .limit(200)
            .all()
        )


def add_note(db: Session, org_id, body: str, *, actor: str) -> AdminOrgNote:
    org = get_organisation(db, org_id)
    body = (body or "").strip()
    if not body or len(body) > 10_000:
        raise AdminOperationError("Write a note of up to 10,000 characters.")
    with unscoped():
        note = AdminOrgNote(org_id=org.id, body=body, author_email=actor)
        db.add(note)
        db.commit()
    LOGGER.info("admin_note_added", org_id=str(org.id), note_id=str(note.id), actor=actor)
    return note


def delete_note(db: Session, org_id, note_id, *, actor: str) -> None:
    org = get_organisation(db, org_id)
    with unscoped():
        deleted = (
            db.query(AdminOrgNote)
            .filter(AdminOrgNote.org_id == org.id, AdminOrgNote.id == parse_id(note_id, "note ID"))
            .delete(synchronize_session=False)
        )
        db.commit()
    if not deleted:
        raise AdminOperationError("That note no longer exists.")
    LOGGER.info("admin_note_deleted", org_id=str(org.id), note_id=str(note_id), actor=actor)


def list_documents(db: Session, org_id) -> list[AdminOrgDocument]:
    org = get_organisation(db, org_id)
    with unscoped():
        return (
            db.query(AdminOrgDocument)
            .filter(AdminOrgDocument.org_id == org.id)
            .order_by(AdminOrgDocument.created_at.desc(), AdminOrgDocument.id)
            .limit(200)
            .all()
        )


def add_document(db: Session, org_id, stream, filename: str, *, title: str = "", actor: str) -> AdminOrgDocument:
    """Keep a file about an organisation, e.g. a signed contract."""
    org = get_organisation(db, org_id)
    filename = documents.clean_filename(filename)
    if not filename:
        raise AdminOperationError("Choose a file to upload.")
    title = (title or "").strip()[:255] or filename
    try:
        stored_name, size, sha256 = documents.store(org.id, stream, filename)
    except documents.DocumentError as exc:
        raise AdminOperationError(str(exc)) from None
    try:
        with unscoped():
            document = AdminOrgDocument(
                org_id=org.id,
                title=title,
                original_filename=filename,
                stored_name=stored_name,
                size_bytes=size,
                sha256=sha256,
                uploaded_by=actor,
            )
            db.add(document)
            db.commit()
    except Exception:
        db.rollback()
        documents.remove(org.id, stored_name)
        raise
    LOGGER.info("admin_document_added", org_id=str(org.id), document_id=str(document.id), size=size, actor=actor)
    return document


def get_document(db: Session, org_id, document_id):
    """(row, path on disk) for one of an organisation's documents."""
    org = get_organisation(db, org_id)
    with unscoped():
        document = (
            db.query(AdminOrgDocument)
            .filter(AdminOrgDocument.org_id == org.id, AdminOrgDocument.id == parse_id(document_id, "document ID"))
            .first()
        )
    if document is None:
        raise AdminOperationError("That document no longer exists.")
    try:
        path = documents.path_for(org.id, document.stored_name)
    except documents.DocumentError as exc:
        raise AdminOperationError(str(exc)) from None
    if path is None:
        raise AdminOperationError(f"The file for '{document.title}' is missing from storage.")
    return document, path


def delete_document(db: Session, org_id, document_id, *, actor: str) -> str:
    org = get_organisation(db, org_id)
    with unscoped():
        document = (
            db.query(AdminOrgDocument)
            .filter(AdminOrgDocument.org_id == org.id, AdminOrgDocument.id == parse_id(document_id, "document ID"))
            .first()
        )
        if document is None:
            raise AdminOperationError("That document no longer exists.")
        title, stored_name = document.title, document.stored_name
        db.delete(document)
        db.commit()
    try:
        documents.remove(org.id, stored_name)
    except documents.DocumentError:
        pass
    except OSError:  # the document is deleted all the same; only its file is left behind
        LOGGER.exception("admin_document_file_left", org_id=str(org.id), document_id=str(document_id))
    LOGGER.info(
        "admin_document_deleted", org_id=str(org.id), document_id=str(document_id), title=title[:80], actor=actor
    )
    return title


# ── Features ───────────────────────────────────────────────────────────────────


def _feature_key(value) -> str:
    key = (value or "").strip().lower() if isinstance(value, str) else ""
    if not key or len(key) > 80 or not key.replace("_", "").replace("-", "").isalnum():
        raise AdminOperationError("Enter a feature key (letters, digits, hyphens and underscores).")
    return key


def list_features(db: Session, org_id) -> list[FeatureSubscription]:
    org = get_organisation(db, org_id)
    with unscoped():
        return FeatureSubscriptionRepository(db).list_for_org(org.id)


def grant_feature(db: Session, org_id, feature: str, *, note: str | None = None, actor: str) -> FeatureSubscription:
    org, key = get_organisation(db, org_id), _feature_key(feature)
    with unscoped():
        row = FeatureSubscriptionRepository(db).grant(org.id, key, notes=note)
    _audit(org.id, "grant_feature", "feature_subscription", row.id, actor, feature=key)
    return row


def revoke_feature(db: Session, org_id, feature: str, *, actor: str) -> bool:
    """Returns False when the organisation never had the feature."""
    org, key = get_organisation(db, org_id), _feature_key(feature)
    with unscoped():
        changed = FeatureSubscriptionRepository(db).revoke(org.id, key)
    if changed:
        _audit(org.id, "revoke_feature", "feature_subscription", None, actor, feature=key)
    return changed


# ── System ─────────────────────────────────────────────────────────────────────


def system_status(db: Session) -> dict:
    """What the System page shows. A database that cannot be reached is reported, not raised."""
    try:
        with unscoped():
            return {
                "database": "reachable",
                "schema_version": db.execute(text("select version_num from alembic_version")).scalar(),
                "organisations": db.query(func.count(Organisation.id)).scalar(),
                "suspended": db.query(func.count(Organisation.id))
                .filter(Organisation.status == OrganisationStatus.SUSPENDED)
                .scalar(),
                "users": db.query(func.count(User.id)).scalar(),
            }
    except Exception as exc:
        db.rollback()
        LOGGER.warning("admin_system_status_failed", reason=type(exc).__name__)
        return {"database": "unreachable"}
