"""Set up and reset the demo businesses (DEMO-RESET), from the admin site's Demo page.

A reset deletes an organisation, so:

- it is off unless ``[admin_site] demo_reset = on``, and never available in production (settings.py);
- it only deletes an organisation ``demo_organisations`` says this module built, never one found by name;
- the replacement is built first. The demo in use is deleted, and its name and sign-in handed over, in one
  transaction at the end, so a build that fails leaves the working demo as it was.
"""

from __future__ import annotations

import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.admin_site.db_role import ROLES
from app.admin_site.demo_companies import COMPANIES, DemoCompany
from app.admin_site.models import DemoOrganisation
from app.admin_site.operations import AdminOperationError, _audit
from app.core.db import SessionLocal
from app.core.db.models.organisation import Organisation
from app.core.db.models.user import User
from app.core.db.repositories.organisation_repo import OrganisationRepository
from app.core.db.repositories.user_repo import UserRepository
from app.core.security.tenant_scope import unscoped
from app.features.account_closure.erase import delete_org
from app.features.session_revocation.services.session_ids import cut_streams
from app.observability import get_logger

LOGGER = get_logger(__name__)

_LOCK = text("SELECT pg_try_advisory_xact_lock(hashtext('bize:demo-reset'))")
NO_ACCESS = (
    "Demos can't be reset from this site: its database login isn't allowed to delete or build organisations. "
    "Nothing was changed."
)
STALE = "This demo has already been reset since you opened the page. Check it below before resetting again."


@dataclass(frozen=True)
class DemoStatus:
    company: DemoCompany
    org_id: uuid.UUID | None
    built_at: datetime | None
    built_by: str | None


def _ready(db: Session, key: str) -> DemoOrganisation | None:
    return (
        db.query(DemoOrganisation)
        .filter(DemoOrganisation.company == key, DemoOrganisation.state == "ready")
        .populate_existing()
        .one_or_none()
    )


def can_reset(db: Session) -> bool:
    """Not on the site's restricted database login (db_role.py), which can't touch customers' records."""
    return db.scalar(text("SELECT current_user")) not in ROLES


def list_demos(db: Session) -> list[DemoStatus]:
    with unscoped():
        rows = {row.company: row for row in db.query(DemoOrganisation).filter(DemoOrganisation.state == "ready")}
    demos = []
    for key, company in COMPANIES.items():
        row = rows.get(key)
        demos.append(
            DemoStatus(company, row.org_id, row.created_at, row.built_by)
            if row
            else DemoStatus(company, None, None, None)
        )
    return demos


def reset_demo(db: Session, key: str, *, replaces: str, confirm_name: str, actor: str) -> tuple[DemoCompany, str]:
    """Build ``key``'s business afresh and delete the one it replaces. Returns it and its new password.

    ``replaces`` is the organisation the form was shown for ("" when there was none): a form sent twice, or
    from a page opened before another reset, is refused.
    """
    company = COMPANIES.get(key)
    if company is None:
        raise AdminOperationError("Choose one of the demo businesses.")
    if not can_reset(db):
        raise AdminOperationError(NO_ACCESS)
    # Held on a connection of its own: building commits as it goes, which would release it on ours.
    with SessionLocal() as lock:
        if not lock.execute(_LOCK).scalar():
            raise AdminOperationError("A demo is being built right now. Try again in a minute.")
        with unscoped():
            current = _ready(db, key)
            old_id = current.org_id if current else None
            if (str(old_id) if old_id else "") != replaces:
                raise AdminOperationError(STALE)
            if old_id and confirm_name.strip() != company.title:
                raise AdminOperationError(f"Type {company.title} exactly to reset it.")
            _refuse_if_taken(db, company, old_id)
            _clear_unfinished(db)
            password = secrets.token_urlsafe(12)
            try:
                org_id, user_id = _build(db, company, password, actor)
                _take_over(db, company, old_id, org_id, user_id)
            except Exception:
                LOGGER.exception("demo_reset_failed", company=key)
                db.rollback()
                _clear_unfinished(db)
                kept = "The demo you had is unchanged." if old_id else "Nothing was kept."
                raise AdminOperationError(f"{company.title} could not be built. {kept}") from None
    if old_id:
        cut_streams(db, None, old_id, event="pulse_org_disconnect_failed")
    _audit(org_id, "reset_demo", "organisation", org_id, actor, company=key, replaced=str(old_id) if old_id else None)
    return company, password


def _refuse_if_taken(db: Session, company: DemoCompany, old_id) -> None:
    """Before the slow part: the name or sign-in belongs to an organisation this module did not build."""
    named = OrganisationRepository(db).get_org_by_name(company.name)
    user = UserRepository(db).get_user_by_email(company.email)
    if any(owner not in (None, old_id) for owner in (named.id if named else None, user.org_id if user else None)):
        raise AdminOperationError(
            f"Another organisation already uses {company.title}'s name or sign-in, and it was not built here, "
            "so it was left alone. Rename or remove it first."
        )


def _clear_unfinished(db: Session) -> None:
    """Delete what a build that failed, or a server that stopped half way, left behind."""
    # Every organisation's on purpose: these rows are the list of demos.
    unfinished = [
        org_id for (org_id,) in db.query(DemoOrganisation.org_id).filter(DemoOrganisation.state == "building")
    ]
    for org_id in unfinished:
        delete_org(db, org_id)
    db.commit()


def _build(db: Session, company: DemoCompany, password: str, actor: str) -> tuple[uuid.UUID, uuid.UUID]:
    # Only here: the seeds are a script, and nothing else in the app needs them loaded.
    from scripts import demo_orgs

    run = uuid.uuid4().hex[:8]

    def mark(org):
        db.add(DemoOrganisation(org_id=org.id, company=company.key, state="building", built_by=actor))
        db.commit()  # at once: whatever fails next, the organisation can still be found and deleted

    org, user = demo_orgs.build(
        db, company.key, f"{company.name} {run}", f"demo-{run}@example.test", password, on_created=mark
    )
    return org.id, user.id


def _take_over(db: Session, company: DemoCompany, old_id, org_id, user_id) -> None:
    if old_id:
        # Asked again under lock: only an organisation still marked as this company's demo is deleted.
        held = db.query(DemoOrganisation).filter_by(org_id=old_id, company=company.key, state="ready")
        if held.with_for_update().populate_existing().one_or_none() is None:
            raise RuntimeError("the demo being replaced is no longer there")
        delete_org(db, old_id)
        db.expire_all()
    db.get(Organisation, org_id).name = company.name
    db.get(User, user_id).email = company.email
    db.get(DemoOrganisation, org_id).state = "ready"
    db.commit()
