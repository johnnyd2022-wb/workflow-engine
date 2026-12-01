"""entity_events.seq allocation: one head read per (transaction, org), still gap-free and
commit-ordered.

``EventWriter.emit`` takes a per-org advisory lock held to COMMIT, so inside one transaction
nobody else can allocate for that org: the head (``MAX(seq)``) is read once and later events
take the next value from ``session.info``. These tests pin what that cache must never break:
no gap and no duplicate after commit, full rollback or savepoint rollback; a fresh read in
every new transaction; one counter per org; commit order == seq order under concurrency.
"""

from __future__ import annotations

import threading
import time
from uuid import uuid4

import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import IntegrityError

from app.core.backend.event_writer import EventWriter, _feed_cursor_lock_key
from app.core.db import SessionLocal, engine
from app.core.db.models.organisation import Organisation
from tests.factories import OrganisationFactory


@pytest.fixture
def orgs(db):
    made = [OrganisationFactory(), OrganisationFactory()]
    db.commit()
    yield made
    db.rollback()
    for org in made:
        params = {"o": str(org.id)}
        db.execute(text("DELETE FROM entity_event_summaries WHERE org_id = :o"), params)
        db.execute(text("DELETE FROM entity_events WHERE org_id = :o"), params)
        db.query(Organisation).filter_by(id=org.id).delete(synchronize_session=False)
    db.commit()


@pytest.fixture
def head_reads():
    """Counts the allocator's ``MAX(seq)`` head reads issued through the app engine."""
    seen: list[str] = []

    def _count(conn, cursor, statement, parameters, context, executemany):
        if "COALESCE(MAX(seq), 0) + 1 FROM entity_events" in statement:
            seen.append(statement)

    event.listen(engine, "before_cursor_execute", _count)
    yield seen
    event.remove(engine, "before_cursor_execute", _count)


def _emit(session, org_id, n=1) -> list[int]:
    writer = EventWriter(session, org_id)
    return [writer.emit("process.updated", "process", uuid4(), {"i": i}).seq for i in range(n)]


def _seqs(session, org_id) -> list[int]:
    session.rollback()  # a fresh snapshot
    rows = session.execute(text("SELECT seq FROM entity_events WHERE org_id = :o ORDER BY seq"), {"o": str(org_id)})
    return [r.seq for r in rows]


def _contiguous(seqs: list[int]) -> bool:
    return seqs == list(range(1, len(seqs) + 1))


def _holds_feed_lock(session, org_id) -> bool:
    key = _feed_cursor_lock_key(org_id) & 0xFFFFFFFFFFFFFFFF
    return bool(
        session.execute(
            text(
                "SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND granted AND pid = pg_backend_pid() "
                "AND classid = :hi AND objid = :lo AND objsubid = 1"
            ),
            {"hi": (key >> 32) & 0xFFFFFFFF, "lo": key & 0xFFFFFFFF},
        ).scalar()
    )


def test_one_transaction_reads_the_head_once_and_gets_consecutive_seqs(db, orgs, head_reads):
    org = orgs[0]
    assert _emit(db, org.id, 5) == [1, 2, 3, 4, 5]
    assert len(head_reads) == 1, "the head must be read once per (transaction, org), not per event"
    db.commit()


def test_next_transaction_reads_the_head_again_after_another_writer_commits(db, orgs, head_reads):
    """The cached counter must not survive the transaction: another session commits events
    between this session's two transactions, and the second must continue after them."""
    org = orgs[0]
    assert _emit(db, org.id, 2) == [1, 2]
    db.commit()

    other = SessionLocal()
    try:
        assert _emit(other, org.id, 3) == [3, 4, 5]
        other.commit()
    finally:
        other.close()

    assert _emit(db, org.id, 2) == [6, 7]
    db.commit()
    assert _contiguous(_seqs(db, org.id))
    assert len(head_reads) == 3


def test_the_request_scoped_session_proxy_shares_the_counter(db, orgs, head_reads):
    """Routes hand EventWriter the ``scoped_session`` proxy itself (``db_session``), not the
    Session it holds; both must share one counter and one head read."""
    from app.core.db import db_session

    org = orgs[0]
    assert db_session() is db
    assert _emit(db_session, org.id, 2) == [1, 2]
    assert _emit(db, org.id, 1) == [3]
    db_session.commit()
    assert _seqs(db, org.id) == [1, 2, 3]
    assert len(head_reads) == 1


def test_full_rollback_then_new_events_leaves_no_gap(db, orgs):
    org = orgs[0]
    assert _emit(db, org.id, 2) == [1, 2]
    db.commit()

    assert _emit(db, org.id, 3) == [3, 4, 5]
    db.rollback()

    assert _emit(db, org.id, 2) == [3, 4]
    db.commit()
    assert _seqs(db, org.id) == [1, 2, 3, 4]


def test_savepoint_rollback_leaves_no_gap_and_no_duplicate(db, orgs):
    org = orgs[0]
    assert _emit(db, org.id, 2) == [1, 2]

    with pytest.raises(RuntimeError), db.begin_nested():
        assert _emit(db, org.id, 3) == [3, 4, 5]
        raise RuntimeError("roll the savepoint back")

    assert _emit(db, org.id, 2) == [3, 4]
    db.commit()
    assert _seqs(db, org.id) == [1, 2, 3, 4]


def test_savepoint_released_keeps_counting_without_a_new_head_read(db, orgs, head_reads):
    org = orgs[0]
    assert _emit(db, org.id, 1) == [1]
    with db.begin_nested():
        assert _emit(db, org.id, 2) == [2, 3]
    assert _emit(db, org.id, 1) == [4]
    db.commit()
    assert _seqs(db, org.id) == [1, 2, 3, 4]
    assert len(head_reads) == 1


def test_lock_first_taken_in_a_rolled_back_savepoint_is_taken_again(db, orgs):
    """Postgres releases an advisory xact lock taken after a savepoint when that savepoint
    rolls back. The next emit must lock again, or another transaction could allocate for
    the org while this one still writes events."""
    org = orgs[0]
    with pytest.raises(RuntimeError), db.begin_nested():
        _emit(db, org.id, 1)
        assert _holds_feed_lock(db, org.id)
        raise RuntimeError("roll the savepoint back")
    assert not _holds_feed_lock(db, org.id)

    assert _emit(db, org.id, 1) == [1]
    assert _holds_feed_lock(db, org.id)
    db.commit()


def test_two_orgs_in_one_transaction_each_get_their_own_counter(db, orgs, head_reads):
    a, b = orgs
    writer_a, writer_b = EventWriter(db, a.id), EventWriter(db, b.id)
    got = [
        (org, w.emit("process.updated", "process", uuid4(), {}).seq)
        for org, w in ((a, writer_a), (b, writer_b), (a, writer_a), (b, writer_b), (b, writer_b))
    ]
    db.commit()
    assert [s for o, s in got if o is a] == [1, 2]
    assert [s for o, s in got if o is b] == [1, 2, 3]
    assert len(head_reads) == 2
    assert _seqs(db, a.id) == [1, 2] and _seqs(db, b.id) == [1, 2, 3]


def test_a_raw_insert_that_bypasses_the_writer_still_fails_loudly(db, orgs):
    """A write that takes a seq behind EventWriter's back, inside the same transaction,
    collides with the cached counter on the unique (org_id, seq) index: a loud failure,
    never a silent renumber. (The old per-event head read quietly stepped over it; nothing
    in app/ writes entity_events except EventWriter, so failing loudly is the safer rule.)"""
    org = orgs[0]
    assert _emit(db, org.id, 1) == [1]
    db.execute(
        text(
            "INSERT INTO entity_events (id, org_id, seq, event_type, entity_type, entity_id, actor_type, payload) "
            "VALUES (gen_random_uuid(), :o, 2, 'process.updated', 'process', gen_random_uuid(), 'system', '{}'::jsonb)"
        ),
        {"o": str(org.id)},
    )
    with pytest.raises(IntegrityError):
        _emit(db, org.id, 1)
    db.rollback()


def test_concurrent_writers_interleave_gap_free_in_commit_order(db, orgs):
    """Two sessions on their own connections write batches for the same org while a reader
    polls. Every snapshot the reader sees must be gap-free 1..n (a hole would mean a later
    seq committed before an earlier one, which a feed poller would skip forever), each
    transaction's events form one contiguous block, and nothing is duplicated."""
    org = orgs[0]
    rounds, per_txn = 8, 4
    blocks: list[list[int]] = []
    errors: list[str] = []
    done = threading.Event()
    record = threading.Lock()

    def writer():
        s = SessionLocal()
        try:
            for _ in range(rounds):
                seqs = []
                for _ in range(per_txn):
                    seqs.extend(_emit(s, org.id, 1))
                    time.sleep(0.002)  # hold the transaction open so the other writer queues
                s.commit()
                with record:
                    blocks.append(seqs)
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(repr(exc))
        finally:
            s.close()

    def reader():
        s = SessionLocal()
        try:
            while not done.is_set():
                seen = _seqs(s, org.id)
                if not _contiguous(seen):
                    errors.append(f"reader saw a hole or duplicate: {seen}")
                    return
        finally:
            s.close()

    writers = [threading.Thread(target=writer) for _ in range(2)]
    poll = threading.Thread(target=reader)
    poll.start()
    for t in writers:
        t.start()
    for t in writers:
        t.join(timeout=60)
    done.set()
    poll.join(timeout=10)

    assert not errors, errors
    assert len(blocks) == 2 * rounds
    for seqs in blocks:
        assert seqs == list(range(seqs[0], seqs[0] + per_txn)), f"a transaction's seqs were split: {seqs}"
    assert _seqs(db, org.id) == list(range(1, 2 * rounds * per_txn + 1))
