"""The record of staff admin-site access: sign-ins, refused sign-ins and sign-outs.

Writing is best effort and separate from signing in. ``record`` uses its own database session and never
raises: whether someone gets in is decided before it is called, so a failed write neither lets a refused
person in nor keeps staff out. It leaves a warning in the container log instead.

Anyone who reaches the sign-in page can cause a refusal, so what refusals can store is limited. The same
refusal (method, reason, address, IP) on the same day is one row with a count. After ``DAILY_REFUSALS``
different ones in 24 hours, the rest share one row, which still shows that it is happening and how often.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta

from flask_limiter.util import get_remote_address
from sqlalchemy import func, text
from sqlalchemy.dialects.postgresql import insert

from app.admin_site.models.admin_access_event import AdminAccessEvent
from app.core.db import SessionLocal
from app.observability import get_logger

logger = get_logger(__name__)

SIGNED_IN, REFUSED, SIGNED_OUT = "signed_in", "refused", "signed_out"
GOOGLE, PASSKEY = "google", "passkey"
DAILY_REFUSALS = 200
TOO_MANY = "too_many"
REASONS = {
    "not_on_list": "not on the staff list",
    "email_not_verified": "Google has not verified the address",
    "not_google_authority": "a personal Google account using a staff address",
    "not_completed": "sign-in was started but not completed",
    "unknown_passkey": "a passkey this site does not know",
    "passkey_check_failed": "the passkey check failed",
    "passkey_ended": "the passkey belongs to an earlier Google account",
    TOO_MANY: f"more than {DAILY_REFUSALS} different refusals in a day, counted together",
}


def record(event: str, *, method: str | None = None, email: str | None = None, reason: str | None = None) -> None:
    """Save one event for this request. Never raises."""
    try:
        _write(event, method, _clean(email, 255), reason, _clean(get_remote_address(), 45))
    except Exception as exc:
        logger.warning("admin_access_log_failed", access_event=event, reason=type(exc).__name__)


def _clean(value: str | None, length: int) -> str | None:
    """Text from outside, made safe to print in a terminal."""
    return "".join(ch for ch in str(value) if ch.isprintable())[:length] or None if value else None


def _write(event, method, email, reason, ip) -> None:
    now = datetime.now(UTC)
    row = {"event": event, "method": method, "email": email, "reason": reason, "ip": ip, "at": now, "last_at": now}
    with SessionLocal() as db:
        # Someone is waiting to be signed in: give up rather than hold them.
        db.execute(text("SET LOCAL statement_timeout = '2s'"))
        if event == REFUSED:
            row["refusal_key"] = _key(now, method, reason, email, ip)
            known = db.query(AdminAccessEvent.id).filter(AdminAccessEvent.refusal_key == row["refusal_key"]).first()
            if not known and _recent_refusals(db, now) >= DAILY_REFUSALS:
                row.update(method=None, email=None, ip=None, reason=TOO_MANY, refusal_key=_key(now, TOO_MANY))
        statement = insert(AdminAccessEvent).values(**row)
        db.execute(
            statement.on_conflict_do_update(
                index_elements=[AdminAccessEvent.refusal_key],
                set_={"attempts": AdminAccessEvent.attempts + 1, "last_at": statement.excluded.last_at},
            )
        )
        db.commit()


def _key(now: datetime, *parts) -> str:
    return hashlib.sha256(repr((now.date().isoformat(), *parts)).encode()).hexdigest()


def _recent_refusals(db, now) -> int:
    return (
        db.query(func.count(AdminAccessEvent.id))
        .filter(
            AdminAccessEvent.event == REFUSED,
            AdminAccessEvent.last_at > now - timedelta(days=1),
            AdminAccessEvent.reason != TOO_MANY,
        )
        .scalar()
    )


def recent(db, *, days: int, email: str | None = None, refused_only: bool = False, limit: int = 200):
    """Events of the last ``days`` days, newest first."""
    query = db.query(AdminAccessEvent).filter(AdminAccessEvent.last_at > datetime.now(UTC) - timedelta(days=days))
    if email:
        query = query.filter(func.lower(AdminAccessEvent.email) == email.strip().lower())
    if refused_only:
        query = query.filter(AdminAccessEvent.event == REFUSED)
    return query.order_by(AdminAccessEvent.last_at.desc(), AdminAccessEvent.id).limit(limit).all()
