from sqlalchemy import exists
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import undefer

from app.core.db.models.user import User
from app.features.session_revocation.models.revoked_admin_session import RevokedAdminSession
from app.features.session_revocation.models.revoked_session import RevokedSession


class RevokedSessionRepository:
    def __init__(self, db):
        self.db = db

    def revoke(self, org_id, user_id, session_id, now, expires_at):
        """Record a session as ended, and drop this org's rows whose cookies have expired anyway."""
        self.db.query(RevokedSession).filter(
            RevokedSession.org_id == org_id,
            RevokedSession.expires_at <= now,
        ).delete(synchronize_session=False)
        # Two tabs can sign the same session out at once: the second is a no-op, not an error.
        self.db.execute(
            insert(RevokedSession)
            .values(id=session_id, org_id=org_id, user_id=user_id, revoked_at=now, expires_at=expires_at)
            .on_conflict_do_nothing(index_elements=[RevokedSession.id])
        )

    def is_revoked(self, org_id, user_id, session_id) -> bool:
        return (
            self.db.query(RevokedSession.id)
            .filter(
                RevokedSession.id == session_id,
                RevokedSession.org_id == org_id,
                RevokedSession.user_id == user_id,
            )
            .first()
            is not None
        )

    def user_and_revoked(self, user_id, session_id):
        """The session's user and whether this session was signed out, in one query.

        Runs on every signed-in request, so it rides on the user lookup ``tenant_context`` makes
        anyway rather than adding a query. Before the org is known, like that lookup: the row is
        tied to the user's own org and id here, not to anything the request says.
        """
        revoked = exists().where(
            RevokedSession.id == session_id,
            RevokedSession.org_id == User.org_id,
            RevokedSession.user_id == User.id,
        )
        row = self.db.query(User, revoked).options(undefer(User.password_hash)).filter(User.id == user_id).first()
        return (row[0], bool(row[1])) if row is not None else (None, False)


class RevokedAdminSessionRepository:
    """The staff admin site's signed-out sessions. Global: staff sessions belong to no organisation."""

    def __init__(self, db):
        self.db = db

    def revoke(self, session_id, now, expires_at):
        """Record a session as ended, and drop rows whose sessions have expired anyway."""
        self.db.query(RevokedAdminSession).filter(RevokedAdminSession.expires_at <= now).delete(
            synchronize_session=False
        )
        # Two tabs can sign the same session out at once: the second is a no-op, not an error.
        self.db.execute(
            insert(RevokedAdminSession)
            .values(id=session_id, revoked_at=now, expires_at=expires_at)
            .on_conflict_do_nothing(index_elements=[RevokedAdminSession.id])
        )

    def is_revoked(self, session_id) -> bool:
        return self.db.query(exists().where(RevokedAdminSession.id == session_id)).scalar()
