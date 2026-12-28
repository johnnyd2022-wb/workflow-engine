"""Which of a check's records still count, and which still need someone (SCOUT-20261226).

Records are never edited, so what a later one says about an earlier one is worked out here, for every check:

- A completed record past its review date is **replaced** by a newer completed one for the same thing: signing off
  again is what the review asked for. A log entry doesn't replace a sign-off, one person's certificate or one lot's
  approval doesn't replace another's, and nothing replaces a record of a different check or programme.
- An open or failed record, or a reading over its limit, stays open until a person **closes** it and says what was
  done. A later good record doesn't: that would hide a problem nobody dealt with. Closing clears that one record and
  nothing else, so a closed record never replaces a lapsed one.

Closing adds a record whose ``details["resolves"]`` is the id of the one it closes, so both stay in the history. It
holds what was done and the name of who closed it, so the name survives that person's account being removed.
"""

from dataclasses import dataclass, field
from datetime import date
from typing import Any

RESOLVES = "resolves"


@dataclass(frozen=True)
class Settled:
    open: list[Any] = field(default_factory=list)  # needs a person to close it
    lapsed: list[Any] = field(default_factory=list)  # past its review date, and nothing has replaced it
    current: list[Any] = field(default_factory=list)  # proof that counts today
    closed: dict[str, Any] = field(default_factory=dict)  # record id -> the record that closed it

    def closable(self, record: Any) -> bool:
        """Open ones, and a lapsed one about a person or a lot, which may never be renewed (they left, it's sold)."""
        return record in self.open or (record in self.lapsed and _kind(record)[0] in {"competency", "lot"})


def _details(record: Any) -> dict[str, Any]:
    return getattr(record, "details", None) or {}


def _id(record: Any) -> str:
    return str(getattr(record, "id", None))


def over_limit(record: Any) -> bool:
    measured, limit = getattr(record, "measured_value", None), getattr(record, "limit_value", None)
    return measured is not None and limit is not None and measured > limit


def _kind(record: Any) -> tuple:
    if (log := _details(record).get("np3_log_type")) is not None:
        return ("log", log)
    if getattr(record, "record_type", None) == "competency":
        # Whose it is, is in the title: the wine register's owner is whoever typed the record in.
        return ("competency", " ".join(record.title.split()).casefold())
    if lot := _details(record).get("lot_id"):
        return ("lot", str(lot))
    return ("proof",)


def _subject(record: Any) -> tuple:
    """What a record is proof of. Only another record with the same subject can replace it."""
    return (getattr(record, "framework_slug", None), getattr(record, "control_id", None), *_kind(record))


def is_closing(record: Any) -> bool:
    """A record that only says how another was closed: part of that one's history, not evidence of its own."""
    return bool(_details(record).get(RESOLVES))


def settle(records: list[Any], today: date) -> Settled:
    """``records`` are one check's, in any order."""
    closed = {str(_details(r)[RESOLVES]): r for r in records if r.status == "complete" and _details(r).get(RESOLVES)}
    own = [r for r in records if not is_closing(r) and r.status != "superseded"]
    still_open = [r for r in own if _id(r) not in closed and (r.status in {"open", "failed"} or over_limit(r))]
    # Closing finishes something left open. It doesn't turn a failure into proof.
    done = [
        r
        for r in own
        if not over_limit(r)
        and (r.status == "complete" and _id(r) not in closed or r.status == "open" and _id(r) in closed)
    ]

    def past(record: Any) -> bool:
        # The date on a log entry, or on anything closed, is when its follow-up was due, not when it stops being true.
        if "np3_log_type" in _details(record) or _id(record) in closed:
            return False
        return bool(record.due_date and record.due_date < today)

    def replaced(record: Any) -> bool:
        return any(
            other is not record
            and _id(other) not in closed
            and _subject(other) == _subject(record)
            and (other.created_at > record.created_at or (other.due_date and other.due_date >= today))
            for other in done
        )

    return Settled(
        open=still_open,
        lapsed=[r for r in done if past(r) and not replaced(r)],
        current=[r for r in done if not past(r)],
        closed=closed,
    )


def closing(settled: Settled, record: Any) -> dict[str, Any] | None:
    """When a record was closed, by whom and what was done."""
    by = settled.closed.get(_id(record))
    if by is None:
        return None
    return {
        "at": by.created_at,
        "by": _details(by).get("closed_by"),
        "note": _details(by).get("resolution"),
    }
