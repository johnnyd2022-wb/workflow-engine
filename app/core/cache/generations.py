"""Generation tokens: the cache's invalidation, kept in Postgres. Spec: .agents/specs/be-cache.md.

Triggers on every dependency table (migration ``cache_generations_001``) bump an org's generation for
that table in the writer's own transaction, drawing from one global, never-reused sequence. A cached
read takes ``max(generation)`` over its tables for the org (and the nil-org row a TRUNCATE bumps)
*before* it computes, and keys its value by that number. So:

- a committed write changes the next reader's key: no message has to reach Valkey;
- a rolled-back write's number is never committed, so no other reader ever asks for that key;
- the read runs in the caller's own session, so a request that has written (and not yet committed)
  sees its own bump and keys its value privately, never under the committed generation. ``current``
  flushes first (the savepoint would anyway), so this holds inside ``no_autoflush`` blocks too.
"""

from __future__ import annotations

import threading
from uuid import UUID

from sqlalchemy import bindparam, text

from app.observability import get_logger

logger = get_logger(__name__)

NIL_ORG = UUID(int=0)

_QUERY = text(
    "SELECT COALESCE(MAX(generation), 0) FROM cache_generations "
    "WHERE org_id IN (:org_id, :nil_org) AND table_name IN :tables"
).bindparams(bindparam("tables", expanding=True))

_TABLE = "public.cache_generations"
_ready: bool | None = None
_ready_lock = threading.Lock()


class GenerationUnavailableError(Exception):
    pass


def _table_exists(session) -> bool:
    global _ready
    if _ready is None:
        with _ready_lock:
            if _ready is None:
                found = session.execute(text("SELECT to_regclass(:t) IS NOT NULL"), {"t": _TABLE}).scalar()
                _ready = bool(found)
                if not _ready:
                    logger.error("cache.generations_missing", detail="run alembic upgrade head; caching is off")
    return _ready


def reset() -> None:
    """Forget the table check (tests that drop/recreate the schema)."""
    global _ready
    _ready = None


def current(session, org_id: UUID, tables: tuple[str, ...]) -> int:
    """The token for ``tables`` as this session sees them now. Raises ``GenerationUnavailableError``."""
    try:
        session.flush()  # pending ORM writes fire their triggers before the token is read
        if not _table_exists(session):
            raise GenerationUnavailableError("cache_generations is missing")
        # A savepoint, so a failure here can never poison the request's transaction.
        with session.begin_nested():
            value = session.execute(
                _QUERY, {"org_id": str(org_id), "nil_org": str(NIL_ORG), "tables": list(tables)}
            ).scalar()
        return int(value or 0)
    except GenerationUnavailableError:
        raise
    except Exception as exc:
        raise GenerationUnavailableError(type(exc).__name__) from exc
