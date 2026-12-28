"""Save an edit without undoing what somebody else saved while the form was open.

A page sends only the fields the person changed, plus ``seen``: what those fields showed when it opened. The service
locks the row and calls ``refuse_if_changed`` before writing. If a field no longer holds what the person saw, nothing
is saved and the answer (409, ``changed_elsewhere``) says what it is now, so that saving again is a choice. The page
side is ``app/ui/shared/seen-edits.js``. ``seen`` is optional: a caller that leaves it out is not checked.
"""

from collections.abc import Callable, Mapping
from datetime import date
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Annotated, Any
from uuid import UUID

from flask import jsonify
from pydantic import Field, StringConstraints

from app.utils.request_validation import InvalidInputError

SeenText = Annotated[str, StringConstraints(max_length=20_000, pattern=r"^[^\x00]*$")]
SeenFields = Annotated[
    dict[Annotated[str, StringConstraints(max_length=64)], bool | int | SeenText | None], Field(max_length=20)
]
_SHORT = 60


class ChangedElsewhereError(InvalidInputError):
    """The record moved on while the form was open. ``now`` holds what the changed fields are."""

    def __init__(self, message: str, now: dict[str, Any], code: str = "changed_elsewhere"):
        super().__init__({"_body": message}, status=409)
        self.now, self.code = now, code

    def response(self):
        return jsonify(error=str(self), code=self.code, now=self.now), self.status


def plain(value: Any) -> Any:
    """A value as a form field holds it, so that None and "", or 10 and 10.0000, are the same."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return value
    if isinstance(value, Enum):
        value = value.value
    if isinstance(value, Decimal):
        return format(value.normalize(), "f")
    if isinstance(value, date | UUID | int):
        return str(value)
    return value.replace("\r\n", "\n").strip() if isinstance(value, str) else value


def _same(current: Any, other: Any) -> bool:
    if isinstance(current, Decimal):
        try:
            return current == Decimal(str(other))
        except InvalidOperation:
            return False
    return plain(current) == plain(other)


def refuse_if_changed(
    thing: str,
    labels: Mapping[str, str],
    current: Mapping[str, Any],
    data: Mapping[str, Any],
    seen: Mapping[str, Any] | None,
    show: Callable[[str, Any], str | None] = lambda field, value: None,
) -> None:
    """Refuse when a field being saved isn't what ``seen`` says, unless it already holds what is being saved.

    ``labels`` names the fields that are checked. ``show`` gives a value's words where the stored value isn't what a
    page shows, such as a status or a person.
    """
    if seen is None:
        return
    if not isinstance(seen, Mapping) or any(not isinstance(v, str | int | bool | None) for v in seen.values()):
        raise InvalidInputError({"seen": "Send what each field showed."})
    changed = [
        field
        for field in labels
        if field in data
        and field in seen
        and not _same(current[field], seen[field])
        and not _same(current[field], data[field])
    ]
    if not changed:
        return

    def words(field: str, value: Any) -> str:
        return show(field, value) or str(plain(value)) or "empty"

    facts = []
    for field in changed:
        now, was = words(field, current[field]), words(field, seen[field])
        short = len(now) <= _SHORT and len(was) <= _SHORT
        facts.append(
            f"{labels[field]} is now {now} (it was {was})." if short else f"{labels[field]} has different text."
        )
    raise ChangedElsewhereError(
        f"This {thing} was changed while you had it open. {' '.join(facts)} Nothing was saved.",
        {field: plain(current[field]) for field in changed},
    )


def refuse_blind_reopen(data: Mapping[str, Any], seen: Any, *, is_open: bool, opens: bool) -> None:
    """A page from before this check sends its whole form and no ``seen``. If that would reopen a finished task, it
    can't be told apart from someone who only fixed the title, so ask for a reload. A status sent alone is a choice."""
    if seen is None and opens and not is_open and len(data) > 1:
        raise ChangedElsewhereError(
            "This task is finished, and this page is out of date. Reload the page, then make your change. "
            "Nothing was saved.",
            {},
            "reload_needed",
        )
