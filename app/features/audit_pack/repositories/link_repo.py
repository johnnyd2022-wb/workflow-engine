"""Reads and writes of evidence pack links. Every method but ``find_live`` takes the organisation."""

from uuid import UUID

from sqlalchemy import and_, func, update
from sqlalchemy.orm import Session

from app.core.security.tenant_scope import unscoped
from app.features.audit_pack.models.evidence_pack_link import EvidencePackLink as Link


def _live(now):
    """The one rule for a link that works: shared, not cancelled, not past its end, and its copy still held."""
    return and_(
        Link.token_hash.isnot(None), Link.cancelled_at.is_(None), Link.expires_at > now, Link.content.isnot(None)
    )


class EvidencePackLinkRepository:
    def __init__(self, session: Session):
        self.session = session

    # ---- the business's side ----

    def find_link(self, org_id: UUID, link_id: UUID) -> Link | None:
        return (
            self.session.query(Link).populate_existing().filter(Link.org_id == org_id, Link.id == link_id).one_or_none()
        )

    def shared(self, org_id: UUID, limit: int) -> list[Link]:
        return (
            self.session.query(Link)
            .populate_existing()
            .filter(Link.org_id == org_id, Link.token_hash.isnot(None))
            .order_by(Link.shared_at.desc(), Link.id)
            .limit(limit)
            .all()
        )

    def live_count(self, org_id: UUID, now) -> int:
        return self.session.query(func.count(Link.id)).filter(Link.org_id == org_id, _live(now)).scalar()

    def tidy(self, org_id: UUID, now, drafts_before) -> None:
        """Drop the copies nobody can open any more: ended links keep their history, old unshared copies go."""
        self.session.query(Link).filter(Link.org_id == org_id, Link.expires_at <= now, Link.content.isnot(None)).update(
            {"content": None}, synchronize_session=False
        )
        self.session.query(Link).filter(
            Link.org_id == org_id, Link.token_hash.is_(None), Link.created_at < drafts_before
        ).delete(synchronize_session=False)

    def delete_drafts(self, org_id: UUID, user_id: UUID) -> None:
        self.session.query(Link).filter(
            Link.org_id == org_id, Link.token_hash.is_(None), Link.created_by == user_id
        ).delete(synchronize_session=False)

    def mark_reviewed(self, org_id: UUID, link_id: UUID, now) -> None:
        self.session.query(Link).filter(Link.org_id == org_id, Link.id == link_id, Link.reviewed_at.is_(None)).update(
            {"reviewed_at": now}, synchronize_session=False
        )

    def share(self, org_id: UUID, link_id: UUID, **values) -> bool:
        """Turn a reviewed copy into a link, once. False when it is already shared, or gone."""
        done = (
            self.session.query(Link)
            .filter(
                Link.org_id == org_id,
                Link.id == link_id,
                Link.token_hash.is_(None),
                Link.cancelled_at.is_(None),
                Link.reviewed_at.isnot(None),
            )
            .update(values, synchronize_session=False)
        )
        return done == 1

    def cancel(self, org_id: UUID, link_id: UUID, now) -> bool:
        done = (
            self.session.query(Link)
            .filter(Link.org_id == org_id, Link.id == link_id, Link.token_hash.isnot(None), Link.cancelled_at.is_(None))
            .update({"cancelled_at": now, "content": None}, synchronize_session=False)
        )
        return done == 1

    def cancel_all(self, org_id: UUID, now) -> int:
        """Every link of a business, and its unshared copies: for closing the account."""
        self.session.query(Link).filter(Link.org_id == org_id, Link.token_hash.is_(None)).delete(
            synchronize_session=False
        )
        return (
            self.session.query(Link)
            .filter(Link.org_id == org_id, Link.cancelled_at.is_(None))
            .update({"cancelled_at": now, "content": None}, synchronize_session=False)
        )

    # ---- the auditor's side ----

    def find_live(self, token_hash: str, now) -> Link | None:
        """The link a token opens. The business isn't known yet, so this one lookup is unscoped; the token's
        hash is unique across all of them."""
        with unscoped():
            return (
                self.session.query(Link)
                .populate_existing()
                .filter(Link.token_hash == token_hash, _live(now))
                .one_or_none()
            )

    def open_copy(self, org_id: UUID, link_id: UUID, now) -> bytes | None:
        """Count the opening and return the PDF in one statement, so a link cancelled a moment ago gives nothing."""
        return self.session.execute(
            update(Link)
            .where(Link.org_id == org_id, Link.id == link_id, _live(now))
            .values(
                open_count=Link.open_count + 1,
                first_opened_at=func.coalesce(Link.first_opened_at, now),
                last_opened_at=now,
            )
            .returning(Link.content)
            .execution_options(synchronize_session=False)
        ).scalar_one_or_none()
