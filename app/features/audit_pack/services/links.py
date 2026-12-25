"""Making, sharing, opening and cancelling evidence pack links.

The pack is a frozen copy. What the business checked is exactly what its auditor opens, and the public side
never reads a live record: it can only hand back bytes saved for that link.
"""

import hashlib
import re
import secrets
from datetime import timedelta
from io import BytesIO
from uuid import UUID

from pypdf import PdfReader
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.db.models.organisation import Organisation
from app.core.security.entitlements import org_has_feature
from app.core.security.org_access import org_is_open, org_status
from app.core.security.tenant_scope import tenant_scope
from app.core.utils.time import utc_now
from app.features.audit_pack.models.evidence_pack_link import EvidencePackLink
from app.features.audit_pack.repositories.link_repo import EvidencePackLinkRepository
from app.utils.config_loader import config

DEFAULT_DAYS = 14
MAX_DAYS = 90
MAX_LIVE_LINKS = 10  # each holds its own copy of the pack in the database
MAX_COPY_BYTES = 50 * 1024 * 1024
DRAFT_LIFETIME = timedelta(hours=24)  # a copy older than this has to be made again before it is shared
HISTORY = 20

_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


class LinkError(Exception):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def _hash(token) -> str | None:
    if not isinstance(token, str) or not _TOKEN.fullmatch(token):
        return None
    return hashlib.sha256(token.encode()).hexdigest()


def _one_at_a_time(db: Session, org_id: UUID) -> None:
    """Hold until commit, so two shares at once can't both take the last place."""
    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": f"evidence-pack:{org_id}"})


# ---- the business's side ----


def make_copy(db: Session, org_id: UUID, user_id: UUID, pdf: bytes) -> EvidencePackLink:
    """Save a private copy. Nobody outside the business can open it until ``share``. Replaces this
    person's last unshared copy."""
    if len(pdf) > MAX_COPY_BYTES:
        raise LinkError("This pack is too big to share by link. Download it and send the file instead.", 413)
    now = utc_now()
    repo = EvidencePackLinkRepository(db)
    repo.tidy(org_id, now, now - DRAFT_LIFETIME)
    repo.delete_drafts(org_id, user_id)
    row = EvidencePackLink(
        org_id=org_id,
        business_name=db.query(Organisation.name).filter(Organisation.id == org_id).scalar(),
        content=pdf,
        size_bytes=len(pdf),
        page_count=len(PdfReader(BytesIO(pdf)).pages),
        created_by=user_id,
        created_at=now,
        open_count=0,
    )
    db.add(row)
    db.commit()
    return row


def read_copy(db: Session, org_id: UUID, link_id: UUID) -> bytes | None:
    """The business opening its own copy, which is what lets it be shared. Not counted as an opening."""
    row = EvidencePackLinkRepository(db).find_link(org_id, link_id)
    content = row.content if row else None
    if content is not None:
        EvidencePackLinkRepository(db).mark_reviewed(org_id, link_id, utc_now())
        db.commit()
    return content


def share(db: Session, org_id: UUID, link_id: UUID, days: int, label: str | None) -> tuple[EvidencePackLink, str]:
    """Turn a checked copy into a link. The token is returned here and never again: only its hash is kept."""
    repo = EvidencePackLinkRepository(db)
    now = utc_now()
    _one_at_a_time(db, org_id)
    repo.tidy(org_id, now, now - DRAFT_LIFETIME)
    row = repo.find_link(org_id, link_id)
    if row is None or row.token_hash is not None:
        raise LinkError("That copy has gone or is already shared. Make a new one.")
    if row.reviewed_at is None:
        raise LinkError("Open the pack and check it before you share it.")
    if repo.live_count(org_id, now) >= MAX_LIVE_LINKS:
        raise LinkError(f"You already have {MAX_LIVE_LINKS} links working. Cancel one first.")
    token = secrets.token_urlsafe(32)
    if not repo.share(
        org_id,
        link_id,
        token_hash=_hash(token),
        shared_at=now,
        expires_at=now + timedelta(days=days),
        label=label or None,
    ):
        raise LinkError("That copy has gone or is already shared. Make a new one.")
    db.commit()
    db.refresh(row)
    return row, token


def cancel(db: Session, org_id: UUID, link_id: UUID) -> EvidencePackLink | None:
    """Stop a link now and wipe its copy. Cancelling twice is fine. None when there is no such link."""
    repo = EvidencePackLinkRepository(db)
    repo.cancel(org_id, link_id, utc_now())
    db.commit()
    row = repo.find_link(org_id, link_id)
    return row if row is not None and row.token_hash is not None else None


def history(db: Session, org_id: UUID) -> list[EvidencePackLink]:
    now = utc_now()
    repo = EvidencePackLinkRepository(db)
    repo.tidy(org_id, now, now - DRAFT_LIFETIME)
    db.commit()
    return repo.shared(org_id, HISTORY)


def state(row: EvidencePackLink) -> str:
    if row.token_hash is None:
        return "draft"
    if row.cancelled_at is not None:
        return "cancelled"
    return "ended" if row.expires_at <= utc_now() else "working"


# ---- the auditor's side ----


def _find(db: Session, token) -> EvidencePackLink | None:
    """The link this token opens, or None. Every reason to refuse gives the same None."""
    token_hash = _hash(token)
    row = EvidencePackLinkRepository(db).find_live(token_hash, utc_now()) if token_hash else None
    if row is None:
        return None
    if not config.compliant_enabled or not org_is_open(org_status(db, row.org_id)):
        return None
    with tenant_scope(row.org_id):
        return row if org_has_feature(db, row.org_id, "compliant") else None


def describe(db: Session, token) -> dict | None:
    row = _find(db, token)
    return auditor_view(row) if row else None


def auditor_view(row: EvidencePackLink) -> dict:
    """Everything the auditor's page is told. No ids, no names of people, nothing about other links."""
    return {
        "business_name": row.business_name,
        "copied_at": row.created_at.isoformat(),
        "expires_at": row.expires_at.isoformat() if row.expires_at else None,
        "pages": row.page_count,
        "size_bytes": row.size_bytes,
    }


def open_pack(db: Session, token) -> bytes | None:
    row = _find(db, token)
    if row is None:
        return None
    with tenant_scope(row.org_id):
        content = EvidencePackLinkRepository(db).open_copy(row.org_id, row.id, utc_now())
    db.commit()
    return content
