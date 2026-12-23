"""Staff-only passkeys. Never issue a tenant session or query a customer identity."""

import hashlib
import secrets
import time
from pathlib import Path
from urllib.parse import urlsplit

from flask import Blueprint, abort, current_app, g, jsonify, render_template, send_from_directory, session, url_for
from flask_limiter.util import get_remote_address

from app.admin_site import access_log
from app.admin_site.auth import _start_session, current_admin, limiter, settings
from app.admin_site.identities import GENERATION_KEY, lock_identities, revoke_other_sessions, session_generation
from app.core.db import db_session
from app.features.passkeys import config
from app.features.passkeys.models.site_credentials import AdminPasskey
from app.features.passkeys.routes import site_ceremonies as keys
from app.features.session_revocation.services.session_ids import SESSION_ID_KEY, new_session_id
from app.observability import get_logger

bp = Blueprint("admin_keys", __name__, url_prefix="/passkeys")
logger = get_logger(__name__)
REALM = "admin"
CLIENT_DIR = Path(__file__).resolve().parents[1] / "features/passkeys/frontend/static"


def configure(app, redirect_uri):
    # The configured callback pins the trusted origin, regardless of request headers.
    try:
        url = urlsplit(redirect_uri)
        rp = config.validate(url.hostname, [f"{url.scheme}://{url.netloc}"], "biz-e admin")
    except ValueError:
        logger.warning("admin_passkeys_disabled")
        return
    config.apply(app.config, rp)


def script_nonce():
    if "admin_script_nonce" not in g:
        g.admin_script_nonce = secrets.token_urlsafe(24)
    return g.admin_script_nonce


def _handle(subject):
    return hashlib.sha256(b"admin:" + subject.encode()).digest()


def _credentials(db):
    return db.query(AdminPasskey).filter(
        AdminPasskey.subject == session["admin_sub"], AdminPasskey.email == g.admin_email
    )


def _fresh_google():
    return session.get("admin_google_login") is True and time.time() - session["signed_in_at"] < 600


@bp.get("/client.js")
def client():
    return send_from_directory(CLIENT_DIR, "passkeys.js")


@bp.get("")
def manage():
    if not config.relying_party(current_app.config):
        abort(404)
    return render_template(
        "admin/passkeys.html",
        fresh_google=_fresh_google(),
        keys=_credentials(db_session()).order_by(AdminPasskey.created_at).all(),
    )


@bp.post("/login/options")
@limiter.limit("30 per minute")
@keys.ceremony
def login_options(db, rp):
    return keys.login_options(db, rp, REALM)


@bp.post("/login")
@limiter.limit("10 per minute; 50 per hour")
@keys.ceremony
def login(db, rp):
    # What the access log says if the next check fails. It decides nothing.
    reason, email = "not_completed", None
    try:
        parsed, challenge = keys.assertion(db, REALM)
        lock_identities(db)
        key = db.query(AdminPasskey).filter(AdminPasskey.credential_id == parsed.raw_id).with_for_update().one_or_none()
        reason = "unknown_passkey"
        if key is None:
            raise keys.RejectedError
        reason, email = "not_on_list", key.email
        if not settings().permits(key.email):
            raise keys.RejectedError
        reason = "passkey_check_failed"
        if not keys.verified(rp, key, _handle(key.subject), parsed, challenge):
            raise keys.RejectedError
        reason, subject = "passkey_ended", key.subject
        generation = session_generation(db, email, subject)
        if generation is None:
            raise keys.RejectedError
    except keys.RejectedError:
        db.rollback()
        access_log.record(access_log.REFUSED, method=access_log.PASSKEY, email=email, reason=reason)
        raise
    db.commit()
    _start_session(email, subject, generation)
    logger.info("admin_signed_in", email=email, method="passkey", ip=get_remote_address())
    access_log.record(access_log.SIGNED_IN, method=access_log.PASSKEY, email=email)
    return jsonify(redirect=url_for("admin.organisations"))


@bp.post("/register/options")
@limiter.limit("10 per minute")
@keys.ceremony
def register_options(db, rp):
    if not _fresh_google():
        return jsonify(error="Sign in with Google again before adding a passkey."), 403
    return keys.registration_options(
        db, rp, REALM, session[SESSION_ID_KEY], _handle(session["admin_sub"]), g.admin_email, _credentials(db).all()
    )


@bp.post("/register")
@limiter.limit("10 per minute")
@keys.ceremony
def register(db, rp):
    if not _fresh_google():
        return jsonify(error="Sign in with Google again before adding a passkey."), 403
    fields = keys.registration(db, rp, REALM, session[SESSION_ID_KEY])
    lock_identities(db)
    if not current_admin():
        raise keys.RejectedError
    key = AdminPasskey(subject=session["admin_sub"], email=g.admin_email, **fields)
    keys.save(db, key)
    db.commit()
    logger.info("admin_passkey_added", email=g.admin_email)
    return jsonify(redirect=url_for("admin_keys.manage"))


@bp.post("/remove/<key_id>")
@limiter.limit("10 per minute")
@keys.ceremony
def remove(db, rp, key_id):
    from uuid import UUID

    if not _fresh_google():
        return jsonify(error="Sign in with Google again before removing a passkey."), 403
    try:
        key_id = UUID(key_id)
    except ValueError:
        abort(404)
    lock_identities(db)
    if not current_admin():
        raise keys.RejectedError
    if not _credentials(db).filter(AdminPasskey.id == key_id).delete(synchronize_session=False):
        abort(404)
    generation = revoke_other_sessions(db, g.admin_email, session["admin_sub"])
    db.commit()
    # A request with the old cookie may revoke its SID as it signs out.
    session.update({GENERATION_KEY: generation, SESSION_ID_KEY: new_session_id()})
    logger.info("admin_passkey_removed", email=g.admin_email)
    return jsonify(redirect=url_for("admin_keys.manage"))
