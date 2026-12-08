"""Turning the app's answers into tool results: row caps, cursors, clipped text.

* at most ``MAX_ROWS`` (50) rows in any result; more means a ``next_cursor`` and a message saying so;
* a cursor is opaque, bound to the tool that issued it, and carries either the app's own keyset
  cursor (a string) or an offset into a list the app returns whole (an integer);
* text people typed (names, notes) is passed through as data, but clipped so one giant note can't
  flood an assistant's context;
* unknown stays unknown: nothing here turns ``null`` into ``0``;
* one tool result is at most ``MAX_RESULT_BYTES`` (32 KB) of JSON (design review M3);
* an operation's compact shape (``x-bize.compact``) keeps the fields an assistant needs and drops the rest.
"""

from __future__ import annotations

import base64
import binascii
import json
from typing import Any

MAX_ROWS = 50
# Design review M3: about 8-10k tokens. Every tool fits its own result under this; ``server`` refuses anything over.
MAX_RESULT_BYTES = 32 * 1024
MAX_TEXT = 2000
MAX_NESTED = 50
TRUNCATED = " …[truncated]"
_CURSOR_VERSION = 1
_MAX_CURSOR = 1024


def encode_cursor(tool: str, value: int | str) -> str:
    raw = json.dumps({"v": _CURSOR_VERSION, "t": tool, "c": value}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(tool: str, token: str) -> int | str:
    """The value inside a cursor this tool issued; ``ValueError`` for anything else."""
    if not isinstance(token, str) or not token or len(token) > _MAX_CURSOR:
        raise ValueError("bad cursor")
    try:
        body = json.loads(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)))
    except (binascii.Error, ValueError, UnicodeDecodeError):
        raise ValueError("bad cursor") from None
    if not isinstance(body, dict) or body.get("v") != _CURSOR_VERSION or body.get("t") != tool:
        raise ValueError("bad cursor")
    value = body.get("c")
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError("bad cursor")
    if isinstance(value, int) and value < 0:
        raise ValueError("bad cursor")
    return value


def clip_text(text: str, limit: int = MAX_TEXT) -> str:
    return text if len(text) <= limit else text[:limit] + TRUNCATED


def clip(value: Any, limit: int = MAX_TEXT) -> Any:
    """Clip every long string inside ``value`` (lists and dicts included)."""
    if isinstance(value, str):
        return clip_text(value, limit)
    if isinstance(value, list):
        return [clip(item, limit) for item in value]
    if isinstance(value, dict):
        return {key: clip(item, limit) for key, item in value.items()}
    return value


def cap_nested(items: list, *, label: str) -> tuple[list, str | None]:
    """First ``MAX_NESTED`` of a list inside one record, and a note when some were left out."""
    if len(items) <= MAX_NESTED:
        return items, None
    return items[:MAX_NESTED], f"{label}: showing {MAX_NESTED} of {len(items)}."


def pick(record: dict, fields: tuple[str, ...]) -> dict:
    """The named fields that exist in ``record``, in order (an absent field is left out, never zeroed)."""
    return {name: record[name] for name in fields if name in record}


def page_message(count: int, has_more: bool, noun: str = "rows") -> str:
    if has_more:
        return f"Showing {count} {noun}. More are available: call this tool again with next_cursor to continue."
    if count == 0:
        return f"No {noun} found."
    return f"{count} {noun}."


def list_result(
    tool: str,
    rows: list,
    *,
    next_value: int | str | None = None,
    extra: dict | None = None,
    noun: str = "rows",
) -> dict:
    """The standard shape of a list tool's result."""
    rows = clip(rows[:MAX_ROWS])
    has_more = next_value is not None
    body: dict[str, Any] = {
        "rows": rows,
        "row_count": len(rows),
        "has_more": has_more,
        "next_cursor": encode_cursor(tool, next_value) if has_more else None,
        "message": page_message(len(rows), has_more, noun),
    }
    if extra:
        body.update(clip(extra))
    return body


def slice_page(rows: list, offset: int) -> tuple[list, int | None]:
    """One page of a list the app returned whole: the rows, and the next offset when more remain."""
    page = rows[offset : offset + MAX_ROWS]
    end = offset + MAX_ROWS
    return page, (end if end < len(rows) else None)


# A shape: field name -> ``None`` (keep the value whole) or a nested shape (keep only those fields inside it).
Shape = dict[str, "Shape | None"]


def parse_shape(value: Any, depth: int = 0) -> Shape | None:
    """``x-bize.compact`` as a shape, or ``None`` when it is absent or malformed (then results stay whole).

    The overlay writes a shape as a list whose entries are a field name, or a mapping from field names to a
    nested shape: ``[id, name, {steps: [step_number, name]}]``.
    """
    if not isinstance(value, list) or not value or depth > 6:
        return None
    shape: Shape = {}
    for entry in value:
        if isinstance(entry, str) and entry:
            shape[entry] = None
        elif isinstance(entry, dict) and entry:
            for name, inner in entry.items():
                nested = parse_shape(inner, depth + 1)
                if not isinstance(name, str) or nested is None:
                    return None
                shape[name] = nested
        else:
            return None
    return shape


def project(value: Any, shape: Shape) -> Any:
    """``value`` with only the fields ``shape`` names, applied to each element of a list.

    A field the value does not have stays absent: it is never added as ``null`` or ``0``. A value that is not
    an object or a list (``null``, a number) is returned as it is.
    """
    if isinstance(value, list):
        return [project(item, shape) for item in value]
    if not isinstance(value, dict):
        return value
    kept: dict[str, Any] = {}
    for name, inner in shape.items():
        if name in value:
            kept[name] = value[name] if inner is None else project(value[name], inner)
    return kept
