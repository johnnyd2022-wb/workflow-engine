"""Audit logging utility"""

from uuid import UUID

from flask import g, has_app_context

from app.core.db import SessionLocal
from app.core.db.repositories.audit_repo import AuditRepository
from app.core.security.tenant_scope import tenant_scope
from app.observability import get_logger

LOGGER = get_logger(__name__)


def log_action(
    action: str,
    entity: str,
    entity_id: UUID | None = None,
    metadata: dict | None = None,
    org_id: UUID | None = None,
    user_id: UUID | None = None,
) -> None:
    """
    Log an action to the audit log.

    Automatically extracts org_id and user_id from Flask g if not provided.
    Note: Uses a separate session to avoid interfering with the request session.
    """
    # Get org_id and user_id from Flask g if not provided. Outside a request (the CLI) there is
    # no app context and touching `g` raises, so only read it when one exists.
    if has_app_context():
        if org_id is None and hasattr(g, "current_org_id") and g.current_org_id:
            org_id = g.current_org_id

        if user_id is None and hasattr(g, "current_user") and g.current_user:
            user_id = g.current_user.id

    # Only log if we have an org_id
    if not org_id:
        return

    # Use a truly separate DB session for audit logging.
    # IMPORTANT: do NOT use the scoped `db_session()` here, because within a request/thread
    # it may return the same session used by the handler; closing it would detach ORM objects
    # and can break request flows (e.g. execution completion).
    db = SessionLocal()
    try:
        audit_repo = AuditRepository(db)
        with tenant_scope(org_id):  # a sign-in is recorded before the request has an organisation
            audit_repo.write_log(
                org_id=org_id, user_id=user_id, action=action, entity=entity, entity_id=entity_id, metadata=metadata
            )
            db.commit()
    except Exception as e:
        # Log error but don't fail the operation
        LOGGER.warning("audit_write_failed", error=str(e), action=action, entity=entity)
        db.rollback()
    finally:
        db.close()
