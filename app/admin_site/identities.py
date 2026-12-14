"""Persist staff identity pairings and invalidate their signed session cookies."""

from sqlalchemy import text

from app.features.passkeys.models.site_credentials import AdminIdentity, AdminPasskey

GENERATION_KEY = "admin_session_generation"


def lock_identities(db):
    # A Google subject can move between addresses. Serialize staff identity and
    # credential changes in one transaction, including signing in with a key.
    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('admin-site-identities', 0))"))


def session_generation(db, email, subject):
    row = (
        db.query(AdminIdentity.subject, AdminIdentity.session_generation)
        .filter(AdminIdentity.email == email)
        .one_or_none()
    )
    if row is None:
        return 0  # Existing staff cookies were issued before identity tracking.
    return row.session_generation if row.subject == subject else None


def _revoke_identity(db, identity):
    count = db.query(AdminPasskey).filter(AdminPasskey.email == identity.email).delete(synchronize_session=False)
    identity.subject = None
    identity.session_generation += 1
    return count


def bind_google_identity(db, email, subject):
    lock_identities(db)
    former_addresses = db.query(AdminIdentity).filter(AdminIdentity.subject == subject, AdminIdentity.email != email)
    for former in former_addresses:
        _revoke_identity(db, former)
    identity = db.get(AdminIdentity, email)
    if identity is None:
        identity = AdminIdentity(email=email, session_generation=0)
        db.add(identity)
    elif identity.subject is not None and identity.subject != subject:
        _revoke_identity(db, identity)
    identity.subject = subject
    return identity.session_generation


def revoke_other_sessions(db, email, subject):
    """Advance the cookie generation while holding the identity lock."""
    identity = db.get(AdminIdentity, email)
    if identity is None:
        identity = AdminIdentity(email=email, subject=subject, session_generation=0)
        db.add(identity)
    identity.session_generation += 1
    return identity.session_generation


def revoke_staff_access(db, email):
    lock_identities(db)
    identity = db.get(AdminIdentity, email)
    if identity is None:
        identity = AdminIdentity(email=email, session_generation=0)
        db.add(identity)
    return _revoke_identity(db, identity)
