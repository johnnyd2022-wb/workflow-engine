"""Keyset paging on (created_at, id), newest first."""

from __future__ import annotations

import base64
from datetime import datetime
from uuid import UUID

from sqlalchemy import and_, or_

from app.features.hub.services.common import InvalidError


def encode(created_at: datetime, row_id) -> str:
    return base64.urlsafe_b64encode(f"{created_at.isoformat()}|{row_id}".encode()).decode().rstrip("=")


def decode(cursor: str | None):
    if not cursor:
        return None
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        stamp, row_id = raw.split("|", 1)
        return datetime.fromisoformat(stamp), UUID(row_id)
    except (ValueError, UnicodeDecodeError):
        raise InvalidError("That page link isn't valid.") from None


def older_than(query, model, cursor: str | None):
    point = decode(cursor)
    if point is None:
        return query
    stamp, row_id = point
    return query.filter(or_(model.created_at < stamp, and_(model.created_at == stamp, model.id < row_id)))


def page(rows: list, limit: int) -> tuple[list, str | None]:
    """Rows fetched with ``limit + 1``: the page, and the cursor for the next one."""
    more = len(rows) > limit
    rows = rows[:limit]
    return rows, (encode(rows[-1].created_at, rows[-1].id) if more and rows else None)
