"""Global read-side org_id enforcement: automatically scopes every ORM SELECT/UPDATE/DELETE
touching a ``TenantScoped`` model to the current tenant, instead of relying on each repository
method to remember its own ``.filter(Model.org_id == org_id)``.

Mechanism: SQLAlchemy's ``do_orm_execute`` event + ``with_loader_criteria`` — the documented
recipe for exactly this (row-level tenant filtering), not a novel approach. Verified against
this app's real SQLAlchemy 2.0.51 + Postgres test DB in ``tests/test_tenant_filter_spike.py``:
fires for the legacy ``Query`` API this codebase uses exclusively, covers bulk
``Query.update()``/``.delete()``, and covers lazy-loaded relationships (the last of these is
why ``Step``/``ExecutionStep`` — transitively tenant-scoped via a join today — get their own
denormalized ``org_id`` column rather than a correlated-subquery criteria: the spike also
proved ``with_loader_criteria``'s lambda-caching layer rejects a Session/Query object as a
closure variable, which a subquery approach would need).

Policy when no tenant context is set (``tenant_scope.get_current_org_id()`` is None):

- **In a web request that must have a tenant** (``tenant_scope.require_tenant``: every endpoint except
  the middleware's ``PUBLIC_ENDPOINTS``, where nobody is known yet), a statement on a tenant's table is
  refused with ``TenantContextMissingError`` when ``[security] tenant_filter_mode = raise``. With
  ``warn`` it runs and logs an error. A lookup that has to come before the tenant is known (whose
  session, invite or token is this?) says so with ``unscoped()``. The refusal can't see a table that only a
  ``joinedload()`` adds, ``select(...).from_statement(text(...))``, or a select of bare table columns
  (``Model.__table__.c``). The requirement ends in ``after_request``, so a body streamed after that reads
  unfiltered and must pass ``org_id`` itself, as the records export does.
- **Anywhere else** (workers, the CLI, tests) it runs unfiltered with a warning. Those paths pass
  ``org_id`` themselves and aren't all wrapped yet.

Known residual gap (empirically confirmed, not theoretical): ``Session.get()``/legacy
``Query.get()`` return an already-loaded instance straight from the identity map without
re-querying, bypassing this filter entirely for that call. Sessions here are per-request
(``scoped_session``, torn down in ``teardown_appcontext``), so this isn't a cross-request
leak — the exposure is a same-session ``unscoped()`` fetch followed by a scoped ``.get()`` of
that same row. ``tenant_flush_guard.py`` is the write-side backstop for this gap, not just
extra caution.
"""

from __future__ import annotations

from sqlalchemy import event, inspect
from sqlalchemy.orm import Session, with_loader_criteria
from sqlalchemy.orm.session import ORMExecuteState
from sqlalchemy.sql import visitors

from app.core.db.models.tenant_mixin import TenantScoped
from app.core.security.tenant_scope import get_current_org_id, is_bypassed, is_required
from app.observability import get_logger
from app.utils.config_loader import config

logger = get_logger(__name__)


class TenantContextMissingError(RuntimeError):
    """A web request read a tenant's table before its organisation was set."""


def _tenant_tables(statement) -> list[str]:
    """The tenants' tables this statement touches, joined and in subqueries included."""
    # Not Base.registry.mappers: it raises while another request is importing a model for the first time (that
    # class is registered before it is mapped), which failed whichever request ran just then with a 500.
    owned, classes = set(), TenantScoped.__subclasses__()
    while classes:
        cls = classes.pop()
        classes += cls.__subclasses__()
        if (mapper := inspect(cls, raiseerr=False)) is not None:
            owned.add(mapper.local_table.name)
    found = {element.name for element in visitors.iterate(statement) if element.__visit_name__ == "table"}
    return sorted(owned & found)


def _apply_tenant_filter(execute_state: ORMExecuteState) -> None:
    if is_bypassed():
        return
    if not (execute_state.is_select or execute_state.is_update or execute_state.is_delete):
        return
    # Only ORM-mapped statements carry loader criteria; a raw text()/Core statement executed
    # via session.execute() has no mapper to bind TenantScoped criteria to and would error if
    # with_loader_criteria were applied regardless. Raw SQL bypassing this filter entirely is
    # a known, separate gap — tracked in the global-wins findings index, not solved here.
    if not execute_state.is_orm_statement:
        return

    org_id = get_current_org_id()
    if org_id is None:
        kind = "select" if execute_state.is_select else "update" if execute_state.is_update else "delete"
        if is_required() and (tables := _tenant_tables(execute_state.statement)):
            logger.error("tenant_filter.refused", statement_type=kind, tables=tables, mode=config.tenant_filter_mode)
            if config.tenant_filter_mode == "raise":
                raise TenantContextMissingError(f"{kind} on {', '.join(tables)} with no organisation set")
            return
        logger.warning("tenant_filter.no_context", statement_type=kind)
        return

    execute_state.statement = execute_state.statement.options(
        with_loader_criteria(TenantScoped, lambda cls: cls.org_id == org_id, include_aliases=True)
    )


def register_tenant_filter() -> None:
    """Idempotently register the global tenant filter on the Session class. Mirrors the
    registration pattern in ``app/core/domain/inventory_quantity_guard.py`` — this codebase's
    existing precedent for a global, class-level Session event.
    """
    if getattr(register_tenant_filter, "_registered", False):
        return
    event.listen(Session, "do_orm_execute", _apply_tenant_filter, propagate=True)
    register_tenant_filter._registered = True  # type: ignore[attr-defined]
