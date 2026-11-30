"""JSON with explicit tags for the types money and dates need. Never pickle.

A cached value must come back as the same Python value the uncached reference returned: a Decimal
stays a Decimal (its exact digits and exponent: ``Decimal("1.10")`` is not ``Decimal("1.1")`` to a
formatter), a date stays a date, an aware datetime keeps its offset. Anything the codec does not know
(an ORM object, a request, a set, a float NaN) raises ``UncacheableError`` at fill time, so the caller
returns the computed value and simply does not store it.

Tagged forms are single-key dicts whose key starts with ``\\u0000``, which a JSON object from app data
never has; a dict that happens to use such a key is refused rather than misread.
"""

from __future__ import annotations

import json
import math
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

FORMAT = 1
_TAG = "\u0000"
_DEC, _DATE, _DT, _UUID, _TUPLE = (_TAG + t for t in ("d", "date", "dt", "uuid", "tuple"))


class UncacheableError(TypeError):
    """The value holds something the codec will not store."""


def _encode(value):
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            raise UncacheableError("non-finite float")
        return value
    if isinstance(value, Decimal):
        return {_DEC: str(value)}
    if isinstance(value, datetime):  # before date: datetime is a date subclass
        return {_DT: value.isoformat()}
    if isinstance(value, date):
        return {_DATE: value.isoformat()}
    if isinstance(value, UUID):
        return {_UUID: str(value)}
    if isinstance(value, list):
        return [_encode(v) for v in value]
    if isinstance(value, tuple):
        return {_TUPLE: [_encode(v) for v in value]}
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise UncacheableError(f"dict key {type(k).__name__}")
            if k.startswith(_TAG):
                raise UncacheableError("reserved key")
            out[k] = _encode(v)
        return out
    raise UncacheableError(type(value).__name__)


def _decode(value):
    if isinstance(value, list):
        return [_decode(v) for v in value]
    if isinstance(value, dict):
        if len(value) == 1:
            ((k, v),) = value.items()
            if k == _DEC:
                return Decimal(v)
            if k == _DATE:
                return date.fromisoformat(v)
            if k == _DT:
                return datetime.fromisoformat(v)
            if k == _UUID:
                return UUID(v)
            if k == _TUPLE:
                return tuple(_decode(x) for x in v)
        return {k: _decode(v) for k, v in value.items()}
    return value


def dumps(value) -> bytes:
    return json.dumps({"f": FORMAT, "v": _encode(value)}, separators=(",", ":"), allow_nan=False).encode()


def loads(raw: bytes):
    """The stored value, or raise ``ValueError`` for anything not written by this codec version."""
    envelope = json.loads(raw)
    if not isinstance(envelope, dict) or envelope.get("f") != FORMAT or "v" not in envelope:
        raise ValueError("unknown cache envelope")
    return _decode(envelope["v"])


def foreign_org_ids(value, org: str) -> set[str]:
    """Every ``org_id`` field in ``value`` (at any depth, in dicts, lists and tuples) that is not ``org``.

    A cached value is per organisation; one carrying another org's rows would leak them to everyone who
    reads the key, so core refuses to store it."""
    found: set[str] = set()
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            for k, v in item.items():
                if k == "org_id" and v is not None and str(v) != str(org):
                    found.add(str(v))
                stack.append(v)
        elif isinstance(item, (list, tuple)):
            stack.extend(item)
    return found
