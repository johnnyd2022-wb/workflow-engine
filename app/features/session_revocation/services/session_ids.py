"""The session id a signed-in cookie carries, and its revocation."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

from flask import current_app, session

from app.core.security.tenant_scope import tenant_scope
from app.features.session_revocation.repositories.revoked_session_repo import RevokedSessionRepository
from app.observability import get_logger

logger = get_logger(__name__)

SESSION_ID_KEY = "sid"


def new_session_id() -> str:
    return str(uuid4())


def _parse(value) -> UUID | None:
    try:
        return UUID(str(value))
    except (TypeError, ValueError):
        return None


def revoke_current_session(db) -> None:
    """Record the signed-in session in this request's cookie as ended. The caller clears the cookie.

    Commits, so the revocation holds even if a request that was already in flight writes the old
    cookie back after this response.
    """
    session_id = _parse(session.get(SESSION_ID_KEY))
    user_id = _parse(session.get("user_id"))
    org_id = _parse(session.get("org_id"))
    if session_id is None or user_id is None or org_id is None:
        return
    now = datetime.now(UTC)
    with tenant_scope(org_id):
        RevokedSessionRepository(db).revoke(
            org_id, user_id, session_id, now, now + current_app.permanent_session_lifetime
        )
    db.commit()


def session_is_revoked(db, org_id: UUID, user_id: UUID) -> bool:
    """Whether this request's signed-in session has been ended.

    A session signed in before session ids existed has none: it is given one here, so it can be
    signed out properly from now on, rather than signing everyone out on deploy.
    """
    session_id = _parse(session.get(SESSION_ID_KEY))
    if session_id is None:
        session[SESSION_ID_KEY] = new_session_id()
        session.modified = True
        return False
    with tenant_scope(org_id):
        return RevokedSessionRepository(db).is_revoked(org_id, user_id, session_id)
