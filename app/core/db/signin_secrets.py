"""Who loads a person's password hash and TOTP secret along with the rest of their row (WB AUDIT-ADMIN-SECRETS).

``User`` leaves both columns out of its SELECT, because the staff admin site's database role may not read them
(``app/admin_site/db_role.py``). The customer app needs them wherever it checks a sign-in, often after the look-up
that was allowed to run without an organisation, when a second query would be refused. So everywhere except the admin
site this puts them back into the look-up itself.
"""

from __future__ import annotations

from flask import current_app, has_app_context
from sqlalchemy import event
from sqlalchemy.orm import Session, undefer
from sqlalchemy.orm.session import ORMExecuteState

from app.core.db.models.user import User

# Set in the admin site's Flask config.
WITHHELD = "SIGNIN_SECRETS_WITHHELD"


def _load_signin_secrets(state: ORMExecuteState) -> None:
    if not (state.is_select and state.is_orm_statement) or state.is_column_load:
        return
    if has_app_context() and current_app.config.get(WITHHELD):
        return
    if any(found["expr"] is User for found in state.statement.column_descriptions):
        state.statement = state.statement.options(undefer(User.password_hash), undefer(User.totp_secret))


def register_signin_secrets() -> None:
    """Idempotent, like the other Session guards."""
    if getattr(register_signin_secrets, "_registered", False):
        return
    event.listen(Session, "do_orm_execute", _load_signin_secrets, propagate=True)
    register_signin_secrets._registered = True  # type: ignore[attr-defined]
