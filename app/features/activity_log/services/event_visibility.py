"""Which activity events a person may read, and what is taken out of the ones they may.

``entity_events`` records everything, so the route that reaches it (``production.view`` or
``inventory.view``) is not enough on its own. Every read that shows events to a person applies this: the
activity feed, an entity's story and summary, the historical (``as_of``) trace and Home's recent activity.

- Each kind of event needs the permission its own page needs (``_NEEDS``): sales records ``sales.view``,
  stock and suppliers ``inventory.view``, workflows, batches, tasks and cases ``production.view``.
- A stock movement or recall step stays, as history, but without ``sales.view`` it names no customer,
  invoice or reference. These are allowlists: a new field on a sale or recall payload stays hidden until it
  is added here.
- Account events (``user.*``: sign-ins and their IP addresses, security changes) need ``users.manage``,
  except your own.

The sourcemap's current-state trace and the recall pages show customers on purpose and do not use this. The
sourcemap is open to ``inventory.view`` and shows production steps, so its historical trace asks for a viewer
who may read production (``trace_viewer``).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from types import SimpleNamespace
from uuid import UUID

from flask import g
from sqlalchemy import or_

from app.core.db.models.entity_event import EntityEvent
from app.core.security.permissions import has_permission

# Event type prefixes, each with the Viewer answers that let it be read: any one is enough.
_NEEDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("crm_", ("sales",)),
    ("tasting.", ("sales",)),
    ("inventory_item.", ("inventory",)),
    ("supplier.", ("inventory",)),
    ("site_transfer.", ("inventory",)),
    # What went into a batch and what each step made: the recipe, so production's as well as stock's.
    ("inventory_item.consumed", ("production",)),
    ("inventory_item.produced", ("production",)),
    ("process.", ("production",)),
    ("process_templates.", ("production",)),
    ("execution.", ("production",)),
    ("core_task.", ("production",)),
    ("operational_case.", ("production",)),
    ("contract", ("production", "sales")),
    # A product's Customs setup: read on the Customs pages, which need compliance.view. In no feed here.
    ("excise_setup.", ()),
)
_ACCOUNT_EVENT_PREFIX = "user."
_SALE_FIELDS = frozenset(
    {
        "product_name",
        "action",
        "quantity_sold",
        "quantity_already_returned",
        "batch_number",
        "quantity_from_batch",
        "unit",
    }
)
_RECALL_FIELDS = frozenset({"recall_id", "contact_id", "channel", "recovered", "disposed", "unrecoverable"})


@dataclass(frozen=True)
class Viewer:
    """What decides what a person sees. The defaults are the most restricted reader."""

    user_id: UUID | None = None
    sales: bool = False
    people: bool = False
    production: bool = False
    inventory: bool = False

    def answers(self) -> frozenset[str]:
        held = (("sales", self.sales), ("production", self.production), ("inventory", self.inventory))
        return frozenset(name for name, yes in held if yes)


def current_viewer() -> Viewer:
    user = getattr(g, "current_user", None)
    return Viewer(
        user_id=getattr(user, "id", None),
        sales=has_permission(user, "sales.view"),
        people=has_permission(user, "users.manage"),
        production=has_permission(user, "production.view"),
        inventory=has_permission(user, "inventory.view"),
    )


def trace_viewer() -> Viewer:
    """The reader of the sourcemap, which shows production steps to everyone it is open to."""
    return replace(current_viewer(), production=True)


def visible_to(viewer: Viewer) -> tuple:
    """Query criteria leaving out the events ``viewer`` may not read at all.

    In SQL rather than after the fetch, so totals and pages count only what is shown.
    """
    held = viewer.answers()
    criteria = [
        ~EntityEvent.event_type.startswith(prefix, autoescape=True)
        for prefix, answers in _NEEDS
        if held.isdisjoint(answers)
    ]
    if not viewer.people:
        readable = ~EntityEvent.event_type.startswith(_ACCOUNT_EVENT_PREFIX, autoescape=True)
        if viewer.user_id is not None:
            readable = or_(readable, EntityEvent.entity_id == viewer.user_id)
        criteria.append(readable)
    return tuple(criteria)


def redacted(event, viewer: Viewer):
    """``event`` as ``viewer`` may read it: the event itself, or a detached copy with a smaller payload.

    The stored row is never touched.
    """
    if viewer.sales:
        return event
    payload = event.payload or {}
    if event.event_type.startswith("recall."):
        safe = {k: v for k, v in payload.items() if k in _RECALL_FIELDS}
    elif "sale" in payload or str(payload.get("reason") or "").startswith("sales_"):
        safe = {k: v for k, v in payload.items() if k not in ("sale", "reference")}
        if isinstance(payload.get("sale"), dict):
            safe["sale"] = {k: v for k, v in payload["sale"].items() if k in _SALE_FIELDS}
    else:
        return event
    return SimpleNamespace(
        id=event.id,
        event_type=event.event_type,
        entity_type=event.entity_type,
        entity_id=event.entity_id,
        created_at=event.created_at,
        actor_label=event.actor_label,
        actor_type=event.actor_type,
        causation_id=event.causation_id,
        diff=event.diff,
        payload=safe,
    )


_SUMMARY_NEEDS = {
    "inventory_item": "inventory",
    "execution": "production",
    "process": "production",
}


def may_read_summary(viewer: Viewer, entity_type: str, entity_id: UUID) -> bool:
    """A person's account summary holds their email, role and sign-in counts."""
    if entity_type == "user":
        return viewer.people or entity_id == viewer.user_id
    needs = _SUMMARY_NEEDS.get(entity_type)
    return needs is None or needs in viewer.answers()
