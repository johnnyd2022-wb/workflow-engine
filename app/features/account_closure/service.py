"""Close, reopen and erase an organisation (ACCOUNT-CLOSE; spec: ``wb doc ACCOUNT-CLOSE spec``).

- ``close_org``: an admin, with a fresh second factor and the organisation's name typed, puts the
  organisation into CLOSING. Everyone is signed out and every outside connection is cut at once.
- ``reopen_org``: an admin who signed in during the grace period makes it ACTIVE again.
- ``erase_org``: after the grace period every row the organisation owns is deleted in one transaction, and
  the closure record keeps only ids, times and per-table row counts. Only the daily job calls it, and only
  when ``[account_closure] erase_enabled`` is on.
- ``mark_for_erasing``: staff, on written request, end the grace period early. The daily job does the rest,
  so the staff site needs no right to delete a customer's records.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.core.db.models.organisation import Organisation, OrganisationStatus
from app.core.db.models.trusted_device import TrustedDevice
from app.core.db.models.user import User, UserRole
from app.core.security.tenant_scope import tenant_scope, unscoped
from app.core.utils.time import utc_now
from app.features.account_closure.erase import delete_org
from app.features.account_closure.models import OrgClosure
from app.observability import get_logger
from app.utils.config_loader import config

logger = get_logger(__name__)

# D1 (founder default until told otherwise): 30 days between closing and erasing.
GRACE_PERIOD = timedelta(days=30)
CLOSED_MESSAGE = "This account is closed."


class ClosureError(Exception):
    """A refusal the caller turns into a response; ``message`` is safe to show."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message

    def body(self) -> dict:
        return {"error": self.message, "code": self.code}


@dataclass(frozen=True)
class CloseResult:
    closure: OrgClosure
    xero_revoked: bool
    grants_revoked: int


def open_closure(db: Session, org_id) -> OrgClosure | None:
    with unscoped():
        return db.query(OrgClosure).filter(OrgClosure.org_id == org_id, OrgClosure.status == "closing").one_or_none()


def names_match(typed: str | None, name: str) -> bool:
    """The typed name, trimmed, must equal the organisation's name exactly (spec AC2)."""
    return isinstance(typed, str) and typed.strip() == name


def can_close(user) -> bool:
    """Built-in admins only: a custom role never closes an account, whatever it holds."""
    return user is not None and user.role == UserRole.ADMIN and user.custom_role_id is None


def grace_over(closure: OrgClosure | None, now: datetime | None = None) -> bool:
    return closure is None or (now or utc_now()) >= closure.grace_until


def may_reopen(db: Session, user) -> bool:
    """D2: an administrator still gets in during the grace period, to reopen it or download the records."""
    return can_close(user) and not grace_over(open_closure(db, user.org_id))


# --- close -----------------------------------------------------------------------------------------


def close_org(db: Session, user: User, *, confirm_name: str | None, second_factor_ok: bool) -> CloseResult:
    """Close ``user``'s organisation. The caller has checked the second factor (``second_factor_ok``)."""
    if not can_close(user):
        raise ClosureError(403, "forbidden", "Only an administrator can close the account.")
    if not user.two_factor_enabled:
        raise ClosureError(403, "two_factor_required", "Turn on two-factor authentication before closing the account.")
    if not second_factor_ok:
        raise ClosureError(403, "second_factor_required", "Confirm it's you with your authenticator code or passkey.")
    org_id = user.org_id
    with unscoped():
        org = db.query(Organisation).filter(Organisation.id == org_id).populate_existing().with_for_update().one()
    if org.status == OrganisationStatus.CLOSING:
        db.rollback()
        raise ClosureError(409, "already_closing", "This account is already closed.")
    if org.status != OrganisationStatus.ACTIVE:
        db.rollback()
        raise ClosureError(409, "not_active", "This account can't be closed right now. Contact support.")
    if not names_match(confirm_name, org.name):
        db.rollback()
        raise ClosureError(400, "name_mismatch", "Type your organisation's name exactly as shown.")

    now = utc_now()
    closure = OrgClosure(
        org_id=org_id, status="closing", closed_by_user_id=user.id, closed_at=now, grace_until=now + GRACE_PERIOD
    )
    org.status = OrganisationStatus.CLOSING
    with unscoped():
        db.add(closure)
        # Every member's sessions end: tenant_context refuses a stamp from an earlier generation.
        db.execute(update(User).where(User.org_id == org_id).values(session_generation=User.session_generation + 1))
        # "Remember this device" would skip 2FA when an admin signs in to reopen: it goes too.
        db.query(TrustedDevice).filter(
            TrustedDevice.user_id.in_(db.query(User.id).filter(User.org_id == org_id))
        ).delete(synchronize_session=False)
        # Pending invitations can no longer be accepted.
        db.query(User).filter(User.org_id == org_id, User.invite_token_hash.isnot(None)).update(
            {"invite_token_hash": None, "invite_expires_at": None}, synchronize_session=False
        )
    with tenant_scope(org_id):
        grants_revoked = _revoke_mcp_grants(db, org_id, now)
        _revoke_portal_access(db, org_id, now)
        _cancel_audit_links(db, org_id, now)
    _audit(db, org_id, user.id, "account_closed", {"grace_until": closure.grace_until.isoformat()})
    db.commit()
    logger.info("account_closed", org_id=str(org_id), user_id=str(user.id))

    # After the commit: each of these is best effort and never undoes the closure.
    from app.features.session_revocation.services.session_ids import cut_streams

    cut_streams(db, None, org_id, event="pulse_account_close_disconnect_failed")
    xero_revoked = _disconnect_xero(db, org_id)
    return CloseResult(closure=closure, xero_revoked=xero_revoked, grants_revoked=grants_revoked)


def _revoke_mcp_grants(db: Session, org_id, now) -> int:
    from app.features.mcp_oauth.models import OAuthGrant
    from app.features.mcp_oauth.repositories.grant_repo import GrantRepository

    repo = GrantRepository(db)
    ids = [g.id for g in db.query(OAuthGrant.id).filter(OAuthGrant.org_id == org_id, OAuthGrant.revoked_at.is_(None))]
    return sum(1 for grant_id in ids if repo.revoke_grant(org_id, grant_id, "account_closed", now))


def _revoke_portal_access(db: Session, org_id, now) -> None:
    from app.features.contract_manufacturing.models.portal import PortalInvite, PortalSession

    db.query(PortalSession).filter(PortalSession.org_id == org_id, PortalSession.revoked_at.is_(None)).update(
        {"revoked_at": now}, synchronize_session=False
    )
    db.query(PortalInvite).filter(
        PortalInvite.org_id == org_id, PortalInvite.consumed_at.is_(None), PortalInvite.revoked_at.is_(None)
    ).update({"revoked_at": now}, synchronize_session=False)


def _cancel_audit_links(db: Session, org_id, now) -> None:
    from app.features.audit_pack.repositories.link_repo import EvidencePackLinkRepository

    EvidencePackLinkRepository(db).cancel_all(org_id, now)


def _disconnect_xero(db: Session, org_id) -> bool:
    """Revoke at Xero every refresh token biz-e holds (the active connection's and any pending first-time
    selection's), then delete both locally. True when there was either."""
    try:
        from app.features.crm.models.xero_oauth_token import XeroOAuthToken
        from app.features.crm.models.xero_pending_connection import XeroPendingConnection
        from app.features.crm.services.xero_oauth_service import XeroOAuthService
    except ImportError:  # Sales is an optional area
        return False
    try:
        with tenant_scope(org_id):
            had = any(
                db.query(model.id).filter(model.org_id == org_id).first() is not None
                for model in (XeroOAuthToken, XeroPendingConnection)
            )
            if not had:
                return False
            XeroOAuthService(db).disconnect(org_id)  # posts the revocation to Xero, then invalidates
            db.query(XeroOAuthToken).filter(XeroOAuthToken.org_id == org_id).delete(synchronize_session=False)
            db.commit()
        return True
    except Exception:
        db.rollback()
        logger.warning("account_close_xero_disconnect_failed", org_id=str(org_id), exc_info=True)
        return False


def _audit(db: Session, org_id, user_id, action: str, details: dict) -> None:
    from app.core.db.models.audit_log import AuditLog

    with tenant_scope(org_id):
        db.add(
            AuditLog(
                org_id=org_id,
                user_id=user_id,
                action=action,
                entity="organisation",
                entity_id=org_id,
                meta_data=details,
                timestamp=utc_now(),
            )
        )


# --- reopen ----------------------------------------------------------------------------------------


def reopen_org(db: Session, user: User) -> OrgClosure:
    if not can_close(user):
        raise ClosureError(403, "forbidden", "Only an administrator can reopen the account.")
    with unscoped():
        org = db.query(Organisation).filter(Organisation.id == user.org_id).populate_existing().with_for_update().one()
    closure = open_closure(db, org.id)
    if org.status != OrganisationStatus.CLOSING or closure is None:
        db.rollback()
        raise ClosureError(409, "not_closing", "This account is not closed.")
    if grace_over(closure):
        db.rollback()
        raise ClosureError(409, "grace_over", "The time to reopen this account has ended.")
    now = utc_now()
    org.status = OrganisationStatus.ACTIVE
    closure.status, closure.reopened_at, closure.reopened_by_user_id = "reopened", now, user.id
    _audit(db, org.id, user.id, "account_reopened", {})
    db.commit()
    logger.info("account_reopened", org_id=str(org.id), user_id=str(user.id))
    return closure


# --- staff ------------------------------------------------------------------------------------------


STALE_MESSAGE = "This closure has changed since the page was opened. Reload the page and check again."


def _same_closure(closure, closure_id) -> bool:
    """Staff act on the closure they were shown, never on whichever one is open by the time they submit."""
    try:
        return closure is not None and closure.id == UUID(str(closure_id))
    except (TypeError, ValueError):
        return False


def cancel_closure(db: Session, org_id, *, actor: str, closure_id) -> OrgClosure:
    with unscoped():
        org = (
            db.query(Organisation).filter(Organisation.id == org_id).populate_existing().with_for_update().one_or_none()
        )
        closure = open_closure(db, org_id)
        if org is None or org.status != OrganisationStatus.CLOSING or closure is None:
            db.rollback()
            raise ClosureError(409, "not_closing", "This organisation is not closing.")
        if not _same_closure(closure, closure_id):
            db.rollback()
            raise ClosureError(409, "stale_confirmation", STALE_MESSAGE)
        org.status = OrganisationStatus.ACTIVE
        closure.status, closure.cancelled_at, closure.cancelled_by = "cancelled", utc_now(), actor
        closure.erased_by = None  # it may have been marked for erasing
        db.commit()
    logger.info("account_closure_cancelled", org_id=str(org_id), actor=actor)
    return closure


def mark_for_erasing(db: Session, org_id, *, actor: str, closure_id, confirm_name: str | None) -> OrgClosure:
    """End the grace period now, on the customer's written request: the next daily run erases it.

    Staff must name the closure they were shown and type the organisation's name. Both are checked against the
    rows locked here, so a form for an earlier closure can never touch a later one."""
    with unscoped():
        org = (
            db.query(Organisation).filter(Organisation.id == org_id).populate_existing().with_for_update().one_or_none()
        )
        closure = open_closure(db, org_id)
        if org is None or org.status != OrganisationStatus.CLOSING or closure is None:
            db.rollback()
            raise ClosureError(409, "not_closing", "This organisation is not closing.")
        if not _same_closure(closure, closure_id) or (confirm_name or "").strip() != org.name:
            db.rollback()
            raise ClosureError(409, "stale_confirmation", STALE_MESSAGE)
        closure.grace_until, closure.erased_by = min(closure.grace_until, utc_now()), actor
        db.commit()
    logger.info("account_marked_for_erasing", org_id=str(org_id), actor=actor)
    return closure


def closing_orgs(db: Session) -> list[tuple[Organisation, OrgClosure]]:
    with unscoped():
        return (
            db.query(Organisation, OrgClosure)
            .join(OrgClosure, (OrgClosure.org_id == Organisation.id) & (OrgClosure.status == "closing"))
            .order_by(OrgClosure.grace_until)
            .all()
        )


# --- erase ------------------------------------------------------------------------------------------


def erase_enabled() -> bool:
    """Whether closed accounts are ever erased. Off unless the environment's ini file says otherwise."""
    return config.getboolean("account_closure", "erase_enabled", fallback=False)


def erase_org(db: Session, org_id) -> dict[str, int]:
    """Delete every row ``org_id`` owns, then the organisation. All or nothing: any failure rolls back,
    leaves the closure open and raises, so the next run retries.

    The only code path that deletes protected records (customer stock evidence, quality holds): it sets
    ``app.migration_mode`` for this transaction alone, which the delete guards honour, and only for an
    organisation that is CLOSING and past its grace period. The locked reads use ``populate_existing``: a
    lock alone leaves an object this session already loaded as it was.
    """
    org_id = UUID(str(org_id))
    with unscoped():
        closure = (
            db.query(OrgClosure)
            .filter(OrgClosure.org_id == org_id, OrgClosure.status == "closing")
            .populate_existing()
            .with_for_update()
            .one_or_none()
        )
        org = (
            db.query(Organisation).filter(Organisation.id == org_id).populate_existing().with_for_update().one_or_none()
        )
        if closure is None or org is None or org.status != OrganisationStatus.CLOSING:
            db.rollback()
            raise ClosureError(409, "not_closing", "Only a closing organisation can be erased.")
        if not grace_over(closure):
            db.rollback()
            raise ClosureError(409, "grace_not_over", "The grace period has not ended.")
        try:
            counts = delete_org(db, org_id)
            closure.status, closure.erased_at = "erased", utc_now()
            closure.erased_by = closure.erased_by or "scheduled"  # or the staff member who marked it
            closure.row_counts = counts
            db.commit()
        except Exception:
            db.rollback()
            logger.exception("account_erase_failed", org_id=str(org_id))
            raise
    logger.info("account_erased", org_id=str(org_id), rows=sum(counts.values()))
    return counts


def erase_due(db: Session, now: datetime | None = None) -> tuple[int, int]:
    """Erase every organisation whose grace period has ended. Returns (erased, failed). Does nothing while
    ``erase_enabled`` is off."""
    if not erase_enabled():
        return 0, 0
    now = now or utc_now()
    with unscoped():
        due = [
            org_id
            for (org_id,) in db.query(OrgClosure.org_id)
            .filter(OrgClosure.status == "closing", OrgClosure.grace_until <= now)
            .all()
        ]
    db.rollback()
    erased = failed = 0
    for org_id in due:
        try:
            erase_org(db, org_id)
            erased += 1
        except Exception:  # noqa: BLE001 -- one org must not stop the rest
            failed += 1
    return erased, failed + _retry_uploads(db)


def _remove_uploads(org_id: UUID) -> None:
    """Only trust the UUID from the closure, never stored paths or filenames."""
    import shutil

    from app.admin_site import documents
    from app.features.execution.evidence import evidence_storage
    from app.features.process_design.process_docs import process_docs_storage

    for root in (
        evidence_storage.get_storage_root(),
        process_docs_storage.get_storage_root(),
        documents.storage_root(),
    ):
        # A missing mount is a retry, an absent tenant under a mounted root is success.
        target = root / str(org_id)
        try:
            target.lstat()
        except FileNotFoundError:
            root.stat()
            continue
        shutil.rmtree(target)


def _retry_uploads(db: Session) -> int:
    """The erase commit queues cleanup. A crash before the second commit leaves it queued."""
    failed = 0
    with unscoped():
        pending = db.query(OrgClosure).filter(OrgClosure.status == "erased", OrgClosure.uploads_removed_at.is_(None))
        jobs = pending.with_entities(OrgClosure.id, OrgClosure.org_id).all()
        db.rollback()
        for job_id, org_id in jobs:
            try:
                job = pending.filter(OrgClosure.id == job_id).with_for_update(skip_locked=True).one_or_none()
                if job is not None:
                    if db.get(Organisation, org_id) is not None:
                        raise RuntimeError("Organisation still exists")
                    _remove_uploads(org_id)
                    job.uploads_removed_at = utc_now()
                db.commit()
            except Exception:  # noqa: BLE001 -- retry this closure independently
                db.rollback()
                failed += 1
                logger.exception("account_upload_cleanup_failed", org_id=str(org_id))
    return failed
