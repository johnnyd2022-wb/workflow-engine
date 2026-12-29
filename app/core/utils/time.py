"""Shared time helpers: the UTC instant to store, and that instant in words for a person.

`datetime.utcnow()` returns a naive datetime, which Postgres writes into
`TIMESTAMPTZ` columns using the session's local timezone rather than UTC.
`utc_now()` returns a timezone-aware UTC datetime so the stored instant is
always correct, and is used as the bare callable for Column `default=`/
`onupdate=` (a lambda would work but would be repeated across every model).
"""

from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

_NZ = ZoneInfo("Pacific/Auckland")


def utc_now() -> datetime:
    return datetime.now(UTC)


def nz_day(moment: datetime) -> str:
    """The New Zealand day of a stored instant, as a date field holds it: "2026-12-06"."""
    return moment.astimezone(_NZ).date().isoformat()


def nz_midnight(day: date) -> datetime:
    """The moment ``day`` begins in New Zealand."""
    return datetime.combine(day, time.min, tzinfo=_NZ)


def nz_date_words(moment: datetime, *, with_time: bool = False) -> str:
    """A stored instant as a person in New Zealand reads it: "6 Dec 2026", or "6 Dec 2026 at 9:30am".

    ``moment`` must be timezone-aware. Its UTC date is a day early until noon or 1pm in New Zealand.
    """
    local = moment.astimezone(_NZ)
    words = f"{local:%-d %b %Y}"
    if with_time:
        words += f" at {local.hour % 12 or 12}:{local:%M}{'am' if local.hour < 12 else 'pm'}"
    return words
