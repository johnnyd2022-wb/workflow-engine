"""Generation tokens: the cache's invalidation, kept in Postgres. Spec: .agents/specs/be-cache.md.

Triggers on every dependency table (migration ``cache_generations_001``) bump the org's single counter
**at commit**, under that counter row's lock, from one never-reused sequence. Per org, counter values
therefore grow in commit order. A cached read takes the token *before* it computes and keys its value by it:

    token = <install incarnation> . max(generation of the org's row, generation of the nil-org row)

- A committed write moves the org's counter past every value any reader saw before that commit, so the
  next reader asks for a new key. No message has to reach Valkey.
- A value is never older than its token: the token is read first, and Read Committed gives each later
  statement a snapshot at least that new.
- **A transaction that has written anything (it holds a transaction id) never reads or fills the cache.**
  Its view includes uncommitted changes the counter does not show yet (the bump happens at its commit),
  so its public key would be wrong for it, and its value would be wrong for everyone else
  (``PrivateWritesError``; review B2 of MR !779).
- The incarnation is a random id written by the migration, so keys from an earlier install (before a
  downgrade and upgrade) are never asked for again (review M3).

Everything runs in the caller's session, inside a savepoint, so no failure here can poison the request's
transaction; the caller computes uncached instead.
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import text

from app.observability import get_logger

logger = get_logger(__name__)

NIL_ORG = UUID(int=0)

# Tables whose own monotonic per-org sequence covers inserts, so a hot append-only table pays no insert
# trigger. entity_events is written only by EventWriter, which allocates seq under a per-org advisory lock
# held to commit (seq has no default: a bypass insert fails), so seq order is commit order. Its rare
# UPDATE/DELETE statements (maintenance scripts) fire the deferred row trigger (cache_generations_002).
# scripts/cache_graph.py reads this name.
SEQUENCE_TOKEN_TABLES = ("entity_events",)

# The only functions allowed to INSERT into a sequence-token table, as "path:function". The token is the
# newest (seq, id), so it is right only if every insert takes seq from the per-org allocator; an insert that
# picks its own (a gap) seq would leave the token unchanged. scripts/cache_graph.py fails on any other
# inserter (review L4 of MR !782).
# - EventWriter.emit allocates seq as MAX+1 under pg_advisory_xact_lock(org) held to commit (the head is
#   read once per transaction and org, then counted on in memory; see event_writer._next_feed_seq).
# - perf_cache_baseline.seed numbers the events of the synthetic org it has just created (MAX+1 onwards),
#   single-process, before anything can read or cache that org.
SEQUENCE_TOKEN_INSERTERS = {
    "entity_events": ("app/core/backend/event_writer.py:EventWriter.emit", "scripts/perf_cache_baseline.py:seed_rows"),
}

_SEQ_QUERY = text("SELECT seq, id FROM entity_events WHERE org_id = :org_id ORDER BY seq DESC LIMIT 1")

_QUERY = text(
    "SELECT txid_current_if_assigned() AS xid, "
    "(SELECT incarnation FROM cache_meta WHERE id = 1) AS incarnation, "
    "(SELECT COALESCE(MAX(generation), 0) FROM cache_generations WHERE org_id IN (:org_id, :nil_org)) AS generation"
)


class GenerationUnavailableError(Exception):
    pass


class PrivateWritesError(Exception):
    """This transaction has written: its view is not the public one, so it must not use the cache."""


def reset() -> None:
    """Kept for tests and callers that reset module state; nothing is memoised any more."""


def current(session, org_id: UUID, tables: tuple[str, ...]) -> str:
    """The token for ``tables`` as this session sees them now.

    Raises ``PrivateWritesError`` when the session's transaction has written anything, and
    ``GenerationUnavailableError`` for any other failure (missing schema, a broken connection).
    """
    sequenced = any(t in SEQUENCE_TOKEN_TABLES for t in tables)
    try:
        session.flush()  # pending ORM writes become real (and assign a transaction id) before we look
        with session.begin_nested():  # a failure here can never poison the request's transaction
            row = session.execute(_QUERY, {"org_id": str(org_id), "nil_org": str(NIL_ORG)}).one()
            newest = session.execute(_SEQ_QUERY, {"org_id": str(org_id)}).first() if sequenced else None
    except Exception as exc:
        raise GenerationUnavailableError(type(exc).__name__) from exc
    if row.xid is not None:
        raise PrivateWritesError("the transaction has uncommitted writes")
    if row.incarnation is None:
        raise GenerationUnavailableError("cache_meta has no incarnation")
    token = f"{UUID(str(row.incarnation)).hex[:12]}.{int(row.generation or 0)}"
    if sequenced:
        # The newest event's seq *and* id: no private writes reach here, and the id keeps the token unique
        # even where a number could be reallocated.
        token += f".s{newest.seq}-{UUID(str(newest.id)).hex[:16]}" if newest else ".s0"
    return token
