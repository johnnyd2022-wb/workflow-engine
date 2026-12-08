"""The session id a signed-in cookie carries, and its revocation."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

from flask import current_app, session

from app.core.db.repositories.user_repo import UserRepository
from app.core.realtime.control import disconnect_streams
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
    """Record the signed-in session in this request's cookie as ended, and cut the person's open
    Pulse streams. The caller clears the cookie.

    Commits, so the revocation holds even if a request that was already in flight writes the old
    cookie back after this response.

    A Pulse stream is opened with a ticket, not the cookie, so refusing the cookie alone would leave
    an open stream delivering for up to ``PULSE_MAX_STREAM_AGE`` (15 minutes; PULSE-LOGOUT-REVOKE).
    The disconnect goes out in the same commit as the revocation, so a stream that is cut asks for
    a fresh ticket only once this session is refused. Pulse knows a stream's user and org, not its
    session, so the person's streams on other devices are cut too: their sessions are still valid,
    and they re-ticket and resume from their last event without missing one.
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
    disconnect_streams(user_id=user_id, org_id=org_id, session=db)
    db.commit()


def load_session_user(db, user_id: UUID):
    """The signed-in session's user, and whether this session is over.

    A session with no id predates session ids. Nothing on the server could ever sign it out: giving
    it an id now would protect only the browser's next copy, and every copy taken before (a stolen
    one, or one a request in flight writes back) would keep signing in, for up to
    ``PERMANENT_SESSION_LIFETIME``. So it ends, like an unstamped session (GL-A02): deploying this
    signs everyone out once. Call inside ``unscoped()``, as the user lookup it replaces is.
    """
    session_id = _parse(session.get(SESSION_ID_KEY))
    if session_id is None:
        return UserRepository(db).get_user_by_id(user_id), True
    return RevokedSessionRepository(db).user_and_revoked(user_id, session_id)
