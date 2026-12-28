"""One recheck for every write to a site's stock (S2S-SITES-STAFF-NARROWED, docs/staff-site-role-foundations.md).

The middleware reads a person's sites and permissions as a request comes in. An admin can cut either back before that
request saves. This reads both again, for any route, just before the transaction commits. Routes open to a person
limited to some sites also check those sites themselves, earlier, to choose what the person may touch.

- What counts: SQL that writes a table belonging to a site or its stock (``site_tables``), by the ORM or by hand.
- A write that belongs to the whole business but needs the same care asks for it: ``recheck_this_save``.
- The lock: the person's own row and their role's, shared, for the instant it takes to commit. Changing a person's
  role or a role's sites updates one of those rows, so it either came first and is seen, or waits.
- Lock order: nothing is locked after these two, and they are taken once every stock row is already held. So the
  organisation, step and stock locks keep the order they had, and nothing slow or outside runs while these are held.
- With ``SELECTED_SITE_ROLES_ACTIVE`` off it runs no query and takes no lock.
"""

import re
from functools import cache

from flask import g, has_request_context, jsonify
from sqlalchemy import event, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.core.db.models.org_role import OrgRole
from app.core.db.models.user import User
from app.core.db.site_guard import SiteScopeError
from app.core.security import staff_site_roles
from app.core.security.access_policy import permissions_for, permissions_now
from app.core.security.staff_site_scope import load_staff_site_scope

_WRITTEN = re.compile(r'\b(?:insert\s+into|update|delete\s+from)\s+(?:only\s+)?(?:"?public"?\.)?"?(\w+)', re.IGNORECASE)
_KEY = "site_write"
_REFUSAL = "Your access changed. Reload the page and try again."
# What every other table hangs off. A role's own list of sites is who may work there, not what is there.
_ROOTS = frozenset({"sites", "inventory_items", "executions", "stock_locations"})
_NOT_STOCK = frozenset({"org_role_sites"})


class SiteAccessChangedError(SiteScopeError):
    """The person lost a site or a permission. Their transaction doesn't commit."""


@cache
def site_tables() -> frozenset[str]:
    """Tables that hold a site's stock or work: the roots and whatever refers to them, however far down. Worked out
    from the foreign keys, so a new table is covered without being listed here."""
    tables = User.metadata.tables.values()
    found = set(_ROOTS)
    while True:
        more = {
            table.name
            for table in tables
            if table.name not in found | _NOT_STOCK
            and any(key.column.table.name in found for key in table.foreign_keys)
        }
        if not more:
            return frozenset(found)
        found |= more


def _scope_let_in():
    """The scope this request came in with, when it is one to check again."""
    if not staff_site_roles.SELECTED_SITE_ROLES_ACTIVE or not has_request_context():
        return None
    scope = getattr(g, "staff_site_scope", None)
    return scope if scope is not None and scope.mode != "deny" else None


def _note_write(conn, _cursor, statement, _parameters, _context, _executemany):
    if _scope_let_in() is None or statement.lstrip()[:6].upper() == "SELECT":
        return
    if not site_tables().isdisjoint(name.lower() for name in _WRITTEN.findall(statement)):
        conn.info[_KEY] = conn.get_transaction()


def recheck_this_save(session) -> None:
    """Check this transaction too, though it writes no table about a site: call it before the change is saved."""
    if _scope_let_in() is not None:
        conn = session.connection()
        conn.info[_KEY] = conn.get_transaction()


def still_allowed(session, scope) -> bool:
    """Whether the person still has every site and permission they came in with, held so until this transaction ends."""
    role_id = session.execute(
        select(User.custom_role_id)
        .where(User.id == scope.user_id, User.org_id == scope.org_id)
        .with_for_update(read=True)
    ).scalar()
    if role_id is not None:
        session.execute(
            select(OrgRole.id).where(OrgRole.id == role_id, OrgRole.org_id == scope.org_id).with_for_update(read=True)
        )
    now = load_staff_site_scope(session, scope.org_id, scope.user_id)
    kept = now.mode == "all" or (now.mode == scope.mode == "selected" and scope.site_ids <= now.site_ids)
    if not kept:
        return False
    # Every permission they came in with, not only the route's own: some routes ask for a second one as they go.
    held = permissions_now(session, now)
    return held is not None and g.get("permissions_let_in", frozenset()) <= held


def _before_commit(session):
    scope = _scope_let_in()
    # A savepoint isn't the end: more locks can follow it, so the check waits for the commit itself.
    if scope is None or session.in_nested_transaction() or not session.in_transaction():
        return
    session.flush()  # what the commit is about to write counts too
    conn = session.connection()
    if conn.info.get(_KEY) is not conn.get_transaction() or still_allowed(session, scope):
        return
    g.site_access_changed = True
    raise SiteAccessChangedError(_REFUSAL)


def setup_staff_site_recheck(app):
    if not event.contains(Session, "before_commit", _before_commit):
        event.listen(Session, "before_commit", _before_commit, propagate=True)
        event.listen(Engine, "before_cursor_execute", _note_write)

    def body():
        return jsonify({"error": _REFUSAL, "code": "access_changed"})

    app.register_error_handler(SiteAccessChangedError, lambda _error: (body(), 403))

    @app.before_request
    def _remember_permissions():
        if _scope_let_in() is not None:
            g.permissions_let_in = permissions_for(g.current_user)

    @app.after_request
    def _say_so(response):
        """One answer, whatever the route made of the failed commit."""
        if g.pop("site_access_changed", False) and response.status_code != 403:
            response.status_code = 403
            response.set_data(body().get_data())
            response.mimetype = "application/json"
            for name in ("Location", "HX-Redirect", "Content-Disposition", "Content-Encoding", "ETag"):
                response.headers.pop(name, None)
        return response
