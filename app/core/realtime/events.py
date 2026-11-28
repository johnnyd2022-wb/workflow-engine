"""``publish()``: a hint for Pulse, sent with Postgres NOTIFY in the caller's transaction.

The wire rules match ``services/pulse/internal/event/event.go``; keep the two in step.
Pulse re-checks every payload, so a mistake here is dropped there, never delivered.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from uuid import UUID

from sqlalchemy import text

CHANNEL = "pulse_events"
MAX_PAYLOAD_BYTES = 2048
MAX_IDS = 50

TOPIC_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}(:[A-Za-z0-9_-]{1,64}){1,4}\Z")
KIND_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}(\.[a-z][a-z0-9_]{0,31}){0,3}\Z")
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")
CURSOR_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}\Z")


def valid_topic(topic: object) -> bool:
    return isinstance(topic, str) and TOPIC_RE.match(topic) is not None


def _as_token(value: object, pattern: re.Pattern, what: str) -> str:
    if isinstance(value, bool) or not isinstance(value, str | int | UUID):
        raise ValueError(f"{what} must be a string, int or UUID")
    token = str(value)
    if not pattern.match(token):
        raise ValueError(f"{what} has characters a hint can't carry")
    return token


def build_payload(topic: str, kind: str, ids: Iterable[object] = (), cursor: object = None) -> str:
    """The NOTIFY payload for a hint, or ValueError if it breaks the wire rules.

    Only these four fields exist, so there is nowhere to put a message body or a name.
    """
    if not valid_topic(topic):
        raise ValueError("topic must look like 'user:<id>' or 'org:<org_id>:<channel>'")
    if not isinstance(kind, str) or not KIND_RE.match(kind):
        raise ValueError("kind must look like 'hub.message'")
    if isinstance(ids, str | bytes) or not isinstance(ids, Iterable):
        raise ValueError("ids must be a list of ids")
    id_list = [_as_token(i, ID_RE, "id") for i in ids]
    if len(id_list) > MAX_IDS:
        raise ValueError(f"at most {MAX_IDS} ids per hint")
    body: dict[str, object] = {"topic": topic, "kind": kind, "ids": id_list}
    if cursor is not None:
        body["cursor"] = _as_token(cursor, CURSOR_RE, "cursor")
    payload = json.dumps(body, separators=(",", ":"))
    if len(payload.encode()) > MAX_PAYLOAD_BYTES:
        raise ValueError("hint too large")
    return payload


def publish(topic: str, kind: str, ids: Iterable[object] = (), cursor: object = None, *, session=None) -> str:
    """Queue a hint in the current transaction. Postgres sends it only if the transaction commits.

    Call it next to the write it describes, before the commit. It does no I/O of its own
    (NOTIFY is part of the transaction), so it is safe inside the inventory quantity guard's
    transaction too. Returns the payload, for logging or tests.
    """
    payload = build_payload(topic, kind, ids, cursor)
    if session is None:
        from app.core.db import db_session as session
    session.execute(text("SELECT pg_notify(:channel, :payload)"), {"channel": CHANNEL, "payload": payload})
    return payload
