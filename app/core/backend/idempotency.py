"""Retry-safe write routes (GL-U03).

A save can reach the server and still look failed: the connection drops on the way back, so the
page shows an error and the person presses Save again. With an ``Idempotency-Key`` header the
second request replays the first one's response instead of creating a second record.

How it holds:

1. the key is claimed first, as a pending row (``http_status`` 0); the unique (org, key)
   constraint means a parallel retry finds it rather than running the write again;
2. the view runs; a 2xx response is stored on the row, anything else releases the key so a
   corrected retry can run;
3. a retry with a stored response gets it back (``Idempotent-Replay: true``); one that finds the
   key still pending gets a 409 to try again; the same key with a different body, or for a different
   record (the route's own arguments, e.g. ``/invoices/<id>/approve``), is a 409;
4. a view that writes to another system (Xero) calls ``hold_receipt`` just before. If that write then
   fails in a way that leaves its outcome unknown (a timeout, a lost reply), the key is not released:
   the row is kept as ``HELD`` with the context the view gave. Only the identical request can run
   again, and the view reads ``held_context()`` to repeat the same write the same way (same system,
   same ``receipt_token()`` for that system's own idempotency key) rather than routing it anywhere
   new. A different body under the key stays a 409. The hold lifts only when a retry succeeds.

Requests without the header behave exactly as before, except on a route marked ``required=True``:
there a request without one is refused (400 ``idempotency_key_required``) before the view runs, because
a keyless retry of a write that may have landed elsewhere can't be told apart from a new request.
"""

from __future__ import annotations

import hashlib
import json
from functools import wraps

from flask import Response, g, jsonify, make_response, request
from sqlalchemy.exc import IntegrityError

from app.core.db import db_session
from app.core.db.models.api_idempotency_key import ApiIdempotencyKey

PENDING = 0
# The write may have landed in another system: kept, never released, re-run only as the same request.
HELD = -1


def hold_receipt(context: dict) -> None:
    """From here a failure may leave a write elsewhere in an unknown state: keep the key bound to
    ``context`` (e.g. ``{"destination": "xero"}``) unless the view calls ``release_hold``."""
    g._idempotency_hold = dict(context)


def release_hold() -> None:
    """The failure proved nothing was written elsewhere: release the key as usual."""
    if not getattr(g, "_idempotency_held", None):  # a held attempt's outcome stays unknown
        g._idempotency_hold = None


def held_context() -> dict | None:
    """On a retry of a held request, the context its first attempt was held with."""
    return getattr(g, "_idempotency_held", None)


def receipt_token() -> str | None:
    """A stable token for this keyed request (same on every retry of it), for another system's own
    idempotency key. ``None`` without an ``Idempotency-Key``."""
    return getattr(g, "_idempotency_token", None)


def _row(org_id, key):
    return (
        db_session.query(ApiIdempotencyKey)
        .filter(ApiIdempotencyKey.org_id == org_id, ApiIdempotencyKey.key == key)
        .one_or_none()
    )


# Scopes whose routes took a record argument before receipts were bound to it. A receipt saved there
# by the old code hashed the body alone; a client that saved before the deploy and retries after it
# must still get its stored answer back (overhead-rate and rule deletes reply ``{"deleted": true}``,
# which names no record, so nothing in the row can say which record it was for). New receipts on
# these scopes are bound like any other, so only rows written before the deploy take this path, and
# that set only shrinks. A scope added later must never join this list: none of its receipts can be
# body-only, and a body-only match there could replay one record's answer for another.
LEGACY_BODY_ONLY_SCOPES = frozenset(
    {
        "costing_lot_cost_put",
        "costing_lot_cost_delete",
        "costing_overhead_rate_update",
        "costing_overhead_rate_delete",
        "costing_purchase_record",
        "costing_purchase_link",
        "costing_purchase_refund",
        "costing_purchase_not-stock",
        "costing_purchase_skip",
        "costing_purchase_reopen",
        "costing_purchase_review",
        "costing_purchase_freight",
        "costing_purchase_remember",
        "costing_rule_update",
        "costing_rule_delete",
        "costing_stock_close",
        "np3_log",
    }
)


def _legacy_receipt(row, scope: str, route_args: dict) -> bool:
    """A receipt the pre-binding code saved for this scope: its hash is the body's alone. It keeps
    the contract it was saved under, so an identical retry replays it."""
    if not route_args or scope not in LEGACY_BODY_ONLY_SCOPES:
        return False
    return row.payload_hash == hashlib.sha256(request.get_data()).hexdigest()


def _answer(row, payload_hash, scope, route_args):
    if row.payload_hash != payload_hash and not _legacy_receipt(row, scope, route_args):
        return jsonify({"error": "This Idempotency-Key was already used for a different request"}), 409
    if row.http_status in (PENDING, HELD):
        return jsonify({"error": "That save is still in progress; try again in a moment"}), 409
    response = Response(row.response_json, status=row.http_status, mimetype="application/json")
    response.headers["Idempotent-Replay"] = "true"
    return response


def _payload_hash(route_args: dict) -> str:
    """The body, bound to the record the route acts on. Without it the same key sent to approve
    another invoice would replay the first invoice's answer and leave the second untouched. A route
    with no arguments hashes exactly as before."""
    body = request.get_data()
    if not route_args:
        return hashlib.sha256(body).hexdigest()
    target = "&".join(f"{name}={route_args[name]}" for name in sorted(route_args))
    return hashlib.sha256(target.encode() + b"\0" + body).hexdigest()


def _settle_failure(org_id, key) -> None:
    """A failed attempt releases its key, unless the view held it (its write elsewhere is unknown)."""
    hold = getattr(g, "_idempotency_hold", None)
    row = _row(org_id, key)
    if row is not None:
        if hold:
            row.http_status = HELD
            row.response_json = json.dumps({"held": hold})
        else:
            db_session.delete(row)
    db_session.commit()


IDEMPOTENCY_KEY_REQUIRED = "idempotency_key_required"


def idempotent_write(scope: str, *, required: bool = False):
    """Make a write route retry-safe under an ``Idempotency-Key`` header (see the module docstring).

    ``required``: refuse a request without the header (400 ``idempotency_key_required``) before the view
    runs, for a write whose keyless retry could repeat it somewhere else (a Xero create)."""

    def decorate(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            client_key = request.headers.get("Idempotency-Key")
            if not client_key:
                if required:
                    return jsonify(
                        {
                            "error": (
                                "Send an Idempotency-Key header: a unique value for this request, "
                                "and the same value on every retry of it."
                            ),
                            "code": IDEMPOTENCY_KEY_REQUIRED,
                        }
                    ), 400
                return view(*args, **kwargs)
            if not 1 <= len(client_key) <= 128:
                return jsonify({"error": "Idempotency-Key must be 1-128 characters"}), 400
            org_id = g.current_org_id
            who = getattr(getattr(g, "current_user", None), "id", "")
            key = scope + ":" + hashlib.sha256(f"{who}:{client_key}".encode()).hexdigest()
            payload_hash = _payload_hash(kwargs)

            g._idempotency_token = hashlib.sha256(key.encode()).hexdigest()[:48]
            g._idempotency_hold = None
            g._idempotency_held = None

            existing = _row(org_id, key)
            if existing is not None:
                if existing.http_status != HELD or existing.payload_hash != payload_hash:
                    return _answer(existing, payload_hash, scope, kwargs)
                # The identical request, whose first write may have landed elsewhere: run it again,
                # bound to how it ran then. Claim it so a parallel retry can't run it at the same time.
                claimed = (
                    db_session.query(ApiIdempotencyKey)
                    .filter(
                        ApiIdempotencyKey.id == existing.id,
                        ApiIdempotencyKey.http_status == HELD,
                    )
                    .update({"http_status": PENDING}, synchronize_session="fetch")
                )
                held = json.loads(existing.response_json or "{}").get("held") or {}
                db_session.commit()
                if claimed != 1:
                    return _answer(_row(org_id, key), payload_hash, scope, kwargs)
                g._idempotency_held = held
                g._idempotency_hold = dict(held)
            else:
                db_session.add(
                    ApiIdempotencyKey(
                        org_id=org_id, key=key, payload_hash=payload_hash, response_json="{}", http_status=PENDING
                    )
                )
                try:
                    db_session.commit()
                except IntegrityError:  # a parallel retry claimed it first
                    db_session.rollback()
                    return _answer(_row(org_id, key), payload_hash, scope, kwargs)

            try:
                response = make_response(view(*args, **kwargs))
            except Exception:
                db_session.rollback()
                _settle_failure(org_id, key)
                raise
            row = _row(org_id, key)
            if row is not None:
                if 200 <= response.status_code < 300:
                    row.response_json = response.get_data(as_text=True)
                    row.http_status = response.status_code
                    db_session.commit()
                else:
                    _settle_failure(org_id, key)
            return response

        return wrapped

    return decorate
