"""Instructions to Pulse itself, sent with Postgres NOTIFY on ``pulse_control``.

``disconnect_streams()`` ends open streams: every one, one user's or one organisation's. Each
gets ``pulse.reauth`` and the browser asks ``POST /api/realtime/ticket`` for a fresh ticket, which
Flask refuses when real time is switched off (``{"enabled": false}``) or the session is no longer
valid. That is how the kill switch reaches streams that are already open. Without it a stream
still ends within ``PULSE_MAX_STREAM_AGE`` (15 minutes) and re-tickets the same way.

Logout sends one for the signed-out user (``session_revocation.services.session_ids``), so a
signed-out page's stream stops at once instead of running on to its maximum age.

The wire format matches ``services/pulse/internal/bus/control.go``; keep the two in step.
"""

from __future__ import annotations

import json
from uuid import UUID

from sqlalchemy import text

CONTROL_CHANNEL = "pulse_control"


def control_payload(*, user_id: UUID | str | None = None, org_id: UUID | str | None = None) -> str:
    body: dict[str, str] = {"action": "disconnect"}
    if user_id is not None:
        body["user"] = str(UUID(str(user_id)))
    if org_id is not None:
        body["org"] = str(UUID(str(org_id)))
    return json.dumps(body, separators=(",", ":"))


def disconnect_streams(*, user_id: UUID | str | None = None, org_id: UUID | str | None = None, session=None) -> str:
    """Queue a disconnect in the current transaction; Pulse acts on it only once it commits.

    With neither ``user_id`` nor ``org_id`` it ends every open stream. Returns the payload.
    """
    payload = control_payload(user_id=user_id, org_id=org_id)
    if session is None:
        from app.core.db import db_session as session
    session.execute(text("SELECT pg_notify(:channel, :payload)"), {"channel": CONTROL_CHANNEL, "payload": payload})
    return payload
