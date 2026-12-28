"""Nothing may wait for a batch while it already holds one (WB STOCKTAKE-RETURN-STALE-LOT).

``InventoryRepository.lock_lots`` takes every batch a change needs in one order, by id. That only prevents deadlocks if
the transaction held no batch before it: one locked earlier, by a check or a first step, is out of order. So in tests
``lock_lots`` refuses to wait for a batch while the transaction holds any. Locking the same ones again waits for nobody
and is allowed, as is a batch the transaction made itself, which nobody else can see.

A batch is held by this transaction if another connection can't lock it and this one can. (Reading ``xmax`` and
``pg_locks`` isn't enough: PostgreSQL forgets a savepoint's id once it is released, though its locks stay.)

Looking takes the free batches for a moment. When a test runs two changes at once, their looks take turns, so that
neither is mistaken for somebody holding a batch.
"""

from threading import RLock

from sqlalchemy import bindparam, text

_ALL = text("SELECT id FROM inventory_items WHERE org_id = :org")
_FREE = text("SELECT id FROM inventory_items WHERE org_id = :org ORDER BY id FOR UPDATE SKIP LOCKED")
_OURS = text("SELECT id FROM inventory_items WHERE id IN :ids FOR UPDATE SKIP LOCKED").bindparams(
    bindparam("ids", expanding=True)
)
_looking = RLock()


class HeldLotError(AssertionError):
    """A batch is already locked, so waiting for another could deadlock."""


def _seen_by_others(session, org_id, statement) -> set:
    with session.get_bind().engine.connect() as outside:
        return set(outside.scalars(statement, {"org": org_id}))


def held_lots(session, org_id) -> set:
    """The batches this transaction has locked or changed, without those it made, which nobody else can see."""

    def locked() -> set:
        return _seen_by_others(session, org_id, _ALL) - _seen_by_others(session, org_id, _FREE)

    with _looking:
        held = locked()
        if not held:
            return held
        ours = session.connection()  # not the session's own savepoint, which would reload what the code under test read
        ours.exec_driver_sql("SAVEPOINT held_lots")
        held = set(ours.scalars(_OURS, {"ids": list(held)}))
        ours.exec_driver_sql("ROLLBACK TO SAVEPOINT held_lots")
        ours.exec_driver_sql("RELEASE SAVEPOINT held_lots")
        return held & locked()  # someone else may have let one go in between


def refuse_out_of_order(monkeypatch) -> None:
    from app.core.db.repositories.inventory_repo import InventoryRepository

    lock_lots, sell = InventoryRepository.lock_lots, InventoryRepository.consume_final_product_fifo
    selling = []

    # An invoice's lines each lock their own batches, holding the earlier lines'. A known clash, filed as
    # SALE-LINES-LOCK-ONE-BY-ONE: the change that fixes it takes this exception out.
    def excused(self, *args, **more):
        selling.append(True)
        try:
            return sell(self, *args, **more)
        finally:
            selling.pop()

    def checked(self, org_id, find, **options):
        self.db.flush()
        if options.get("wait", True) and not selling:
            held = held_lots(self.db, org_id)
            more = (set(find()) - held) & _seen_by_others(self.db, org_id, _ALL) if held else set()
            if more:
                raise HeldLotError(
                    f"holds {len(held)} batch(es) and would wait for {len(more)} more: lock them together"
                )
        return lock_lots(self, org_id, find, **options)

    monkeypatch.setattr(InventoryRepository, "lock_lots", checked)
    monkeypatch.setattr(InventoryRepository, "consume_final_product_fifo", excused)
