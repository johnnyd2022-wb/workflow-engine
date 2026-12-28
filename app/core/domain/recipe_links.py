"""Which links between a workflow's steps hold, decided once for every way of saving them.

A step's input can say which output it uses (``source_output_id``). In one workflow that output must be made by an
earlier step. An output made by another workflow is fine, whichever way round the two run.

A save is refused only for a problem it adds. A workflow saved with a bad link before these checks existed still opens,
runs and can be put right one save at a time.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Any
from uuid import UUID

# No recipe has outputs that share an id (scripts/broken_recipe_links.sql lists any), and no save can make one.
SHARED_ID = (
    "{output} can't be told apart from another output in your workflows, so {what}. Contact biz-e support and we'll "
    "put it right"
)


class RecipeLinkError(ValueError):
    """A save would break a link between steps. The message is for the person; ``field`` is what to change."""

    def __init__(self, field: str, message: str):
        super().__init__(message)
        self.field = field


@dataclass(frozen=True)
class StepLinks:
    """The parts of a step that links depend on, copied so a later edit can't change them."""

    id: Any
    name: str
    position: Any
    uses: tuple[tuple[str, str], ...]  # (output id, what the input is called)
    makes: dict[str, str]  # output id -> name
    output_ids: tuple[str, ...] = ()  # each output's id, so one listed twice is there twice


def _rows(value: Any) -> list[dict]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def as_uuid(value: Any) -> str | None:
    """An id as every UUID is saved, however this one was typed; None when it isn't one, so no lot can have it."""
    try:
        return str(UUID(str(value)))
    except ValueError:
        return None


def output_key(value: Any) -> str:
    """The one form output ids are compared in. ``output_key_sql`` in process_repo.py is the same rule in SQL."""
    return as_uuid(value) or str(value)


def with_output_keys(rows: Any, field: str) -> Any:
    """These inputs or outputs, as they should be saved: each output id in ``field`` in that one form."""
    if not isinstance(rows, list):
        return rows
    return [
        {**row, field: as_uuid(row[field]) or row[field]} if isinstance(row, dict) and row.get(field) else row
        for row in rows
    ]


def links_of(step: Any) -> StepLinks:
    return StepLinks(
        id=step.id,
        name=step.name,
        position=step.position,
        uses=tuple(
            (output_key(row["source_output_id"]), str(row.get("name") or "an output"))
            for row in _rows(step.inputs)
            if row.get("source_output_id")
        ),
        makes={
            output_key(row["id"]): str(row.get("name") or "an output") for row in _rows(step.outputs) if row.get("id")
        },
        output_ids=tuple(output_key(row["id"]) for row in _rows(step.outputs) if row.get("id")),
    )


def moved(steps: list[StepLinks], positions: dict[Any, Any]) -> list[StepLinks]:
    return [replace(step, position=positions.get(step.id, step.position)) for step in steps]


def _makers(steps: list[StepLinks]) -> dict[str, StepLinks]:
    """The first step to make each output."""
    makers: dict[str, StepLinks] = {}
    for step in sorted(steps, key=lambda step: step.position):
        for output_id in step.makes:
            makers.setdefault(output_id, step)
    return makers


def _waits_for(step: StepLinks, target: StepLinks, makers: dict[str, StepLinks]) -> bool:
    """Whether ``step`` needs something ``target`` makes, directly or through the steps between them."""
    waiting, seen = [step], set()
    while waiting:
        current = waiting.pop()
        if current.id in seen:
            continue
        seen.add(current.id)
        for output_id, _name in current.uses:
            maker = makers.get(output_id)
            if maker is not None and maker.id == target.id:
                return True
            if maker is not None:
                waiting.append(maker)
    return False


def problems(steps: list[StepLinks]) -> dict[tuple, str]:
    """What is wrong with each link, in words, keyed by the kind of problem, the step and the output."""
    makers = _makers(steps)
    found: dict[tuple, str] = {}
    for step in steps:
        for output_id, called in step.uses:
            maker = makers.get(output_id)
            if maker is None:
                found["missing", step.id, output_id] = (
                    f"{step.name} uses {called}, but no step makes it any more. Pick something else for {step.name}."
                )
                continue
            output = maker.makes[output_id]
            if maker.id == step.id:
                found["itself", step.id, output_id] = f"{step.name} can't use {output}, because it makes it itself."
                continue
            if _waits_for(maker, step, makers):
                found["circle", step.id, output_id] = (
                    f"{step.name} can't use {output}. {maker.name} makes it, but needs what {step.name} makes first."
                )
            if maker.position >= step.position:
                found["later", step.id, output_id] = (
                    f"{step.name} uses {output}, which {maker.name} makes. "
                    f"Keep {step.name} after {maker.name}, or change what {step.name} uses first."
                )
    return found


def added_problems(before: list[StepLinks], after: list[StepLinks], saving: Any = None) -> dict[tuple, str]:
    """The problems a change would add, the ones on the step being saved first."""
    already = problems(before)
    new = {key: words for key, words in problems(after).items() if key not in already}
    return dict(sorted(new.items(), key=lambda entry: entry[0][1] != saving))


def who_uses(names: Iterable[str]) -> str:
    """ "Blend uses", "Blend and Bottle use", "Blend, Bottle and Label use"."""
    *rest, last = list(dict.fromkeys(names))
    return f"{', '.join(rest)} and {last} use" if rest else f"{last} uses"
