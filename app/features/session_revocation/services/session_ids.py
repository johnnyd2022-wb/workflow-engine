"""The session id a signed-in cookie carries, and its revocation."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from flask import current_app, session
from sqlalchemy import update

from app.core.db.models.user import User
from app.core.db.repositories.user_repo import UserRepository
from app.core.realtime.control import disconnect_streams
from app.core.security.tenant_scope import tenant_scope
from app.features.session_revocation.repositories.revoked_session_repo import (
    RevokedAdminSessionRepository,
    RevokedSessionRepository,
)
from app.observability import get_logger

logger = get_logger(__name__)

SESSION_ID_KEY = "sid"


def new_session_id() -> str:
    return str(uuid4())


def parse_session_id(value) -> UUID | None:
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
    The disconnect goes out only after the revocation has committed, so a stream that is cut asks
    for a fresh ticket only once this session is refused. It is best effort: if it fails (Pulse's
    queue full, say), the revocation still holds and logout still succeeds, and the stream ends at
    its maximum age instead. Pulse knows a stream's user and org, not its session, so the person's
    streams on other devices are cut too: their sessions are still valid, and they re-ticket and
    resume from their last event without missing one. Pulse also refuses, for a ticket's lifetime,
    a stream for this user and org whose ticket was minted before the cut.
    """
    session_id = parse_session_id(session.get(SESSION_ID_KEY))
    user_id = parse_session_id(session.get("user_id"))
    org_id = parse_session_id(session.get("org_id"))
    if session_id is None or user_id is None or org_id is None:
        return
    now = datetime.now(UTC)
    with tenant_scope(org_id):
        RevokedSessionRepository(db).revoke(
            org_id, user_id, session_id, now, now + current_app.permanent_session_lifetime
        )
    db.commit()
    cut_streams(db, user_id, org_id, event="pulse_logout_disconnect_failed")


def cut_streams(db, user_id, org_id, *, event: str = "pulse_disconnect_failed") -> None:
    """Cut the person's open Pulse streams in this org (``disconnect_streams``), best effort. With
    ``user_id`` None, every stream in the org (a suspension).

    Call after the change that makes their sessions invalid has committed, so a cut stream asks for a
    fresh ticket only once Flask would refuse or narrow it. Sent in its own commit: if the NOTIFY fails
    (Pulse's queue full, say) nothing is undone, and the stream ends at its maximum age instead.
    """
    try:
        disconnect_streams(user_id=user_id, org_id=org_id, session=db)
        db.commit()  # a NOTIFY is sent, or refused, at commit
    except Exception:
        db.rollback()
        logger.warning(event, user_id=str(user_id), org_id=str(org_id), exc_info=True)


def end_user_sessions(db, user, *, keep_current: bool = False) -> None:
    """End every signed-in session ``user`` holds, and cut their Pulse streams (SESSION-END-ON-ACCOUNT-CHANGE).

    There is no index of a person's sessions (each is a signed cookie), so this bumps
    ``users.session_generation``: ``session_stamp`` covers it, and ``tenant_context`` ends any session whose
    stamp is from an earlier generation, as it does after a password change (GL-A02). With ``keep_current``
    (the person changed their own credentials) this request's cookie is re-stamped and stays signed in;
    their other sessions end. Without it (an admin acted on them) every session ends.

    Call after the change itself has committed. Commits. The current device's stream is cut too when
    ``keep_current``: its session is still valid, so it re-tickets and resumes without missing an event.
    """
    db.execute(
        update(User)
        .where(User.id == user.id, User.org_id == user.org_id)
        .values(session_generation=User.session_generation + 1)
    )
    db.commit()
    db.refresh(user)
    if keep_current and str(session.get("user_id")) == str(user.id):
        from app.core.security.auth_service import session_stamp  # auth_service imports this module

        session["auth_stamp"] = session_stamp(user)
        session.modified = True
    cut_streams(db, user.id, user.org_id)


def load_session_user(db, user_id: UUID):
    """The signed-in session's user, and whether this session is over.

    A session with no id predates session ids. Nothing on the server could ever sign it out: giving
    it an id now would protect only the browser's next copy, and every copy taken before (a stolen
    one, or one a request in flight writes back) would keep signing in, for up to
    ``PERMANENT_SESSION_LIFETIME``. So it ends, like an unstamped session (GL-A02): deploying this
    signs everyone out once. Call inside ``unscoped()``, as the user lookup it replaces is.
    """
    session_id = parse_session_id(session.get(SESSION_ID_KEY))
    if session_id is None:
        return UserRepository(db).get_user_by_id(user_id), True
    return RevokedSessionRepository(db).user_and_revoked(user_id, session_id)


def revoke_admin_session(db, session_id, lifetime: timedelta) -> None:
    """Record a staff admin-site session as ended (``revoked_admin_sessions``). The caller clears the cookie.

    The admin site's counterpart of ``revoke_current_session``: staff are not users of any organisation,
    so the row carries only the id. ``lifetime`` is the longest the session could still be accepted.
    Commits, for the same reason ``revoke_current_session`` does.
    """
    session_id = parse_session_id(session_id)
    if session_id is None:
        return
    now = datetime.now(UTC)
    RevokedAdminSessionRepository(db).revoke(session_id, now, now + lifetime)
    db.commit()


def admin_session_ended(db, session_id) -> bool:
    """Whether a staff admin-site session is over: signed out, or from before session ids.

    A session with no id ends, for the reason ``load_session_user`` gives.
    """
    session_id = parse_session_id(session_id)
    return session_id is None or RevokedAdminSessionRepository(db).is_revoked(session_id)
