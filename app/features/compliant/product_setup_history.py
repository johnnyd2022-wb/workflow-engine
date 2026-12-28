"""Who changed a product's Customs setup, when, and from what to what (WB EXCISE-SETUP-NO-HISTORY).

The setup works out the duty on every bottle, so an auditor can ask why a figure moved. Each change is an
``excise_setup.changed`` event, saved in the same transaction as the change: neither exists without the other.

It is recorded where ``AlcoholProductProfile`` is saved, not by the page, so every path that saves one is covered.
A bulk statement would skip that, so a session refuses a bulk update or insert of the table; bulk deletes and raw SQL
in our own code are refused by ``tests/test_excise_setup_history.py``. The "Not alcohol" mark isn't part of the
setup row, so ``not_alcohol`` records its own.

Changes from before this existed can't be recovered. A lodged entry keeps its own figures and is never read here.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import event, func, inspect
from sqlalchemy.orm import Session, scoped_session

from app.core.utils.seen_edits import plain
from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile

EVENT = "excise_setup.changed"
ENTITY = "excise_setup"
# Each saved value that decides which duty a product owes.
RECORDED = ("excise_category", "pack_volume_ml", "abv_percent", "customs_product_code", "is_active", "output_id")
_PENDING = "excise_setup_changes"


class SetupBulkWriteError(RuntimeError):
    """A bulk write would change duty with no record of who did it: load the row and change it instead."""


def record(session: Session, org_id: UUID, key: UUID, diff: dict[str, dict], user_id: UUID | None = None) -> None:
    """Write one change. ``key`` is the product: its output's id, or its setup's own id until it is linked."""
    from flask import has_request_context

    from app.core.backend.event_writer import EventWriter

    EventWriter(session, org_id).emit(
        EVENT, ENTITY, key, {}, diff, actor_id=user_id, actor_type="user" if has_request_context() else "system"
    )


# ── noticing a change ────────────────────────────────────────────────────────


def _keep_old_value(_target, _value, _old, _initiator) -> None:
    """Does nothing: listening with ``active_history`` makes SQLAlchemy load the old value before it is replaced."""


for _column in RECORDED:
    event.listen(getattr(AlcoholProductProfile, _column), "set", _keep_old_value, active_history=True)


def _changed(profile: AlcoholProductProfile, *, deleted: bool) -> dict[str, tuple[Any, Any]]:
    state, found = inspect(profile), {}
    for column in RECORDED:
        history = state.attrs[column].history
        if deleted:
            before, after = (history.deleted or history.unchanged or [None])[0], None
        elif history.added:
            before, after = (history.deleted or [None])[0], history.added[0]
        else:
            continue
        if plain(before) != plain(after):
            found[column] = (plain(before), plain(after))
    return found


@event.listens_for(Session, "after_flush")
def _notice(session: Session, _flush_context) -> None:
    for rows, new, deleted in (
        (session.new, True, False),
        (session.dirty, False, False),
        (session.deleted, False, True),
    ):
        for profile in rows:
            if not isinstance(profile, AlcoholProductProfile):
                continue
            changed = _changed(profile, deleted=deleted)
            if new or deleted:  # being linked and in use is what having a setup means, so neither is a change
                changed = {k: v for k, v in changed.items() if k not in ("is_active", "output_id")}
            if changed:
                made_in = session.get_nested_transaction() or session.get_transaction()
                product = (profile.org_id, profile.id, profile.output_id)
                session.info.setdefault(_PENDING, []).append((made_in, product, changed))


@event.listens_for(Session, "before_commit")
def _write(session: Session) -> None:
    if any(isinstance(row, AlcoholProductProfile) for row in (*session.new, *session.dirty, *session.deleted)):
        session.flush()  # the commit's own flush comes after this
    pending = session.info.pop(_PENDING, None)
    if not pending:
        return
    keys: dict[UUID, tuple[UUID, UUID]] = {}
    products: dict[UUID, dict] = defaultdict(dict)
    for _transaction, (org_id, profile_id, output_id), changed in pending:
        keys[profile_id] = (org_id, output_id or profile_id)
        merged = products[profile_id]
        for column, (before, after) in changed.items():
            merged[column] = (merged[column][0] if column in merged else before, after)
    for profile_id, merged in products.items():
        diff = {c: {"before": before, "after": after} for c, (before, after) in merged.items() if before != after}
        if diff:
            record(session, *keys[profile_id], diff)


@event.listens_for(Session, "after_soft_rollback")
def _forget(session: Session, previous_transaction) -> None:
    """What was rolled back didn't happen: a savepoint's own changes, or everything."""
    pending = session.info.pop(_PENDING, None)
    if pending and previous_transaction.parent is not None:
        kept = [change for change in pending if change[0] is not previous_transaction]
        if kept:
            session.info[_PENDING] = kept


@event.listens_for(Session, "do_orm_execute")
def _refuse_bulk_writes(state) -> None:
    if (state.is_update or state.is_insert) and state.statement.table.name == AlcoholProductProfile.__tablename__:
        raise SetupBulkWriteError("Load a product's Customs setup and change it, so that the change is recorded.")


# ── reading it back ──────────────────────────────────────────────────────────


def _words(column: str, before: Any, after: Any) -> str:
    from app.features.compliant.modules.nz_alcohol import product_setup_edits as edits

    if column == "not_alcohol":
        return "Marked as not alcohol" if after else "Not alcohol mark removed"
    if column == "is_active":
        return "Setup put back in use" if after else "Setup taken out of use"
    if column == "output_id":
        return "Linked to its workflow output" if after else "Link to its workflow output removed"
    field, label = next((f, label) for f, (c, label) in edits.FIELDS.items() if c == column)
    old, new = edits.words(field, before), edits.words(field, after)
    if old and new:
        return f"{label} changed from {old} to {new}"
    return f"{label} set to {new}" if new else f"{label} cleared (it was {old})"


def changes(session: Session | scoped_session, org_id: UUID, *, since: datetime | None = None) -> dict[UUID, list]:
    """``{product key: [{"at", "by", "changes"}, …]}``, newest first. ``by`` is None for something no person did."""
    from app.core.db.models.entity_event import EntityEvent
    from app.core.db.models.user import User

    name = func.nullif(func.trim(func.concat_ws(" ", User.first_name, User.last_name)), "")
    rows = (
        session.query(EntityEvent, func.coalesce(name, User.email, EntityEvent.actor_label))
        .outerjoin(User, User.id == EntityEvent.actor_id)
        .filter(EntityEvent.org_id == org_id, EntityEvent.event_type == EVENT)
        .order_by(EntityEvent.seq.desc())
    )
    if since is not None:
        rows = rows.filter(EntityEvent.created_at >= since)
    found = defaultdict(list)
    for change, who in rows:
        by = who or ("someone who has left" if change.actor_type == "user" else None)
        diff = change.diff or {}
        said = [_words(c, diff[c]["before"], diff[c]["after"]) for c in (*RECORDED, "not_alcohol") if c in diff]
        found[change.entity_id].append({"at": change.created_at.isoformat(), "by": by, "changes": said})
    return dict(found)
