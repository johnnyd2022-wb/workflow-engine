"""Process repository with tenancy enforcement"""

from collections import Counter
from decimal import Decimal
from uuid import UUID

from sqlalchemy import case, cast, func, literal, select, true
from sqlalchemy.dialects.postgresql import JSONB, array
from sqlalchemy.orm import Session, selectinload

from app.core.backend.event_writer import EventWriter
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.process import Process, ProcessCategory
from app.core.db.models.process_version import ProcessVersion
from app.core.db.models.step import Step
from app.core.domain.library_stock import library_output_id
from app.core.domain.recipe_links import (
    SHARED_ID,
    RecipeLinkError,
    StepLinks,
    added_problems,
    as_uuid,
    links_of,
    moved,
    output_key,
    who_uses,
    with_output_keys,
)
from app.observability import start_span

# Returned by the write methods below when an ``if_match`` token no longer matches the
# row's (locked) ``updated_at`` -- the caller maps it to HTTP 409 with the current state.
STALE_WRITE = "stale_write"


def _updated_at_iso(dt) -> str:
    """The exact string form the API serialises ``updated_at`` as (``_iso`` in backend.py),
    but "" rather than None so it is always safely comparable to a client's If-Match token.
    """
    return dt.isoformat() if dt else ""


STEP_TIMING_FIELDS = ("duration_minutes", "wait_minutes")


def _step_snapshot(step: Step) -> dict:
    snapshot = {
        "id": str(step.id),
        "step_number": step.step_number,
        "position": str(step.position) if step.position is not None else None,
        "name": step.name,
        "description": step.description,
        "inputs": step.inputs or [],
        "outputs": step.outputs or [],
        "execution_prompts": step.execution_prompts or [],
    }
    # Only when set, so versions recorded before step timing keep their fingerprints.
    for field in STEP_TIMING_FIELDS:
        if getattr(step, field, None) is not None:
            snapshot[field] = getattr(step, field)
    return snapshot


def _process_snapshot(process: Process, steps: list[Step]) -> dict:
    return {
        "id": str(process.id),
        "name": process.name,
        "description": process.description,
        "category": process.category.value if process.category else None,
        "is_draft": process.is_draft,
        "steps": [_step_snapshot(s) for s in sorted(steps, key=lambda s: s.step_number)],
    }


def _next_version_number(db: Session, process_id: UUID) -> int:
    row = (
        db.query(func.coalesce(func.max(ProcessVersion.version_number), 0))
        .filter(ProcessVersion.process_id == process_id)
        .scalar()
    )
    return (row or 0) + 1


def _insert_process_version(
    db: Session,
    org_id: UUID,
    process: Process,
    steps: list[Step],
    change_summary: str | None = None,
) -> ProcessVersion:
    version_number = _next_version_number(db, process.id)
    pv = ProcessVersion(
        org_id=org_id,
        process_id=process.id,
        version_number=version_number,
        snapshot=_process_snapshot(process, steps),
        change_summary=change_summary,
    )
    db.add(pv)
    db.flush()
    return pv


def _current_steps(db: Session, process_id: UUID) -> list[Step]:
    return db.query(Step).filter(Step.process_id == process_id).order_by(Step.step_number).all()


def _step_diff(before: Step, after: Step) -> dict:
    diff = {}
    for field in ("step_number", "name", "description", "inputs", "outputs", "execution_prompts"):
        old_val = getattr(before, field, None)
        new_val = getattr(after, field, None)
        if old_val != new_val:
            diff[field] = {"before": old_val, "after": new_val}
    return diff


def _output_ids(outputs) -> list[str]:
    return [output_key(row["id"]) for row in outputs or [] if isinstance(row, dict) and row.get("id")]


def _library_key(output_id: str) -> str | None:
    """The id that library stock from this output gets (app/core/domain/library_stock.py)."""
    return str(library_output_id(output_id)) if as_uuid(output_id) else None


def _claims(output_ids) -> Counter:
    """Every id these outputs' lots can have: each output's own, and its library stock's."""
    return Counter(key for oid in output_ids for key in (oid, _library_key(oid)) if key)


def _maybe_library_ids(output_ids) -> bool:
    """Whether any of these could be some output's library id. They are version 5; the page makes version 4."""
    return any(as_uuid(oid) and UUID(oid).version == 5 for oid in output_ids)


def output_key_sql(value):
    """``output_key`` for an id saved before every save wrote that one form."""
    bare = func.regexp_replace(func.lower(value), "urn:|uuid:|[{}-]", "", "g")
    as_uuid = func.regexp_replace(bare, "^(.{8})(.{4})(.{4})(.{4})(.{12})$", r"\1-\2-\3-\4-\5")
    return case((bare.op("~")("^[0-9a-f]{32}$"), as_uuid), else_=value)


def _lists(column, field: str, output_ids):
    """Whether a step's inputs or outputs name one of these ids in ``field``, however it was typed."""
    rows = case((func.jsonb_typeof(column) == "array", column), else_=cast(literal("[]"), JSONB))
    row = func.jsonb_array_elements(rows).table_valued("value", joins_implicitly=True).alias("listed")
    return (
        select(1)
        .select_from(row)
        .where(output_key_sql(cast(row.c.value, JSONB)[field].astext).in_(output_ids))
        .exists()
    )


class ProcessRepository:
    """Repository for process operations with automatic tenancy enforcement"""

    def __init__(self, db: Session):
        self.db = db

    # ── Links between steps (app/core/domain/recipe_links.py) ───────────────────────────────

    def _locked_links(self, process_id: UUID, org_id: UUID, inputs: list | None = None) -> list[StepLinks]:
        """Lock the workflow, then read its steps, so two saves can't make a bad link between them.

        ``inputs`` are the ones about to be saved. A workflow whose output they use is locked with this one, in id
        order, so that output can't be removed meanwhile. The lock doesn't hold up starting or recording a batch.
        """
        used = {
            output_key(row["source_output_id"])
            for row in inputs or []
            if isinstance(row, dict) and row.get("source_output_id")
        }
        makers = {maker_id for maker_id, _outputs in self._steps_making(org_id, used)}
        (
            self.db.query(Process.id)
            .filter(Process.org_id == org_id, Process.id.in_({process_id, *makers}))
            .order_by(Process.id)
            .with_for_update(key_share=True)
            .all()
        )
        steps = self.db.query(Step).filter(Step.process_id == process_id).populate_existing().all()
        return [links_of(step) for step in steps]

    def _steps_making(self, org_id: UUID, output_ids: set[str]) -> list[tuple[UUID, list]]:
        if not output_ids:
            return []
        return (
            self.db.query(Step.process_id, Step.outputs)
            .filter(Step.org_id == org_id, _lists(Step.outputs, "id", output_ids))
            .all()
        )

    @staticmethod
    def _may_clash(output_ids):
        """Finds the steps with an output whose lots could have the same id as one of these outputs' lots."""
        # Which output a library id came from can't be worked out in SQL, so for one of those, read them all.
        return true() if _maybe_library_ids(output_ids) else _lists(Step.outputs, "id", sorted(_claims(output_ids)))

    def _used_elsewhere(self, process_id: UUID, org_id: UUID, output_ids: set[str]) -> list[str]:
        """The steps of other workflows that use these outputs: "Blend in Gin"."""
        if not output_ids:
            return []
        rows = (
            self.db.query(Step.name, Process.name)
            .join(Process, Process.id == Step.process_id)
            .filter(Step.org_id == org_id, Step.process_id != process_id)
            .filter(_lists(Step.inputs, "source_output_id", output_ids))
            .order_by(Process.name, Step.position)
            .all()
        )
        return [f"{step} in {workflow}" for step, workflow in rows]

    def _check_links(
        self, process_id: UUID, org_id: UUID, before: list[StepLinks], after: list[StepLinks], saving=None
    ) -> None:
        """Raise RecipeLinkError for a problem this change would add. The workflow is locked."""
        self._refuse_shared_outputs(process_id, org_id, before, after)
        gone = {oid: name for step in before for oid, name in step.makes.items()}
        for step in after:
            for oid in step.makes:
                gone.pop(oid, None)
        added = added_problems(before, after, saving)
        missing = {oid for kind, _step, oid in added if kind == "missing"}
        elsewhere = {oid for _maker, outputs in self._steps_making(org_id, missing) for oid in _output_ids(outputs)}
        for oid, output in gone.items():
            users = [step.name for step in after if any(used == oid for used, _ in step.uses)]
            users += self._used_elsewhere(process_id, org_id, {oid})
            if users:
                raise RecipeLinkError(
                    "outputs",
                    f"{who_uses(users)} {output}. Pick something else there first, then remove {output}.",
                )
        had = {(step.id, oid) for step in before for oid, _called in step.uses}
        for (kind, step_id, oid), problem in added.items():
            if kind != "missing" or oid not in elsewhere:
                raise RecipeLinkError("position" if (step_id, oid) in had else "inputs", problem)

    def _refuse_copied_outputs(self, org_id: UUID, step: Step, before: list[StepLinks]) -> None:
        """An output's id is how links and lots find it, so a save can only add one that nothing has or had.

        That is: no other output in the business has it, neither has the other's library id, and no lot was made under
        it. One saved twice before this check existed can still be saved again as it is.
        """
        links = links_of(step)
        had = Counter(oid for old in before if old.id == step.id for oid in old.output_ids)
        for oid, times in Counter(links.output_ids).items():
            if times > max(1, had[oid]):
                raise RecipeLinkError(
                    "outputs",
                    f"{links.makes[oid]} is in {step.name} more than once. Keep one, then add another if you need it.",
                )
        new = sorted(set(links.output_ids) - set(had))
        if not new:
            return
        # Two people adding the same one, in any two workflows: the second waits here, then sees the first's.
        keys = array([f"{org_id}:{oid}" for oid in sorted(_claims(new))])
        self.db.query(func.pg_advisory_xact_lock(func.hashtextextended(func.unnest(keys), 0))).all()
        others = (
            self.db.query(Step.name, Process.name, Step.outputs)
            .join(Process, Process.id == Step.process_id)
            .filter(Step.org_id == org_id, Step.id != step.id, self._may_clash(new))
            .order_by(Process.name, Step.position)
            .all()
        )
        for maker, workflow, outputs in others:
            for oid in _output_ids(outputs):
                if oid in new:
                    called = links.makes[oid]
                    raise RecipeLinkError(
                        "outputs",
                        f"{called} is already an output of {maker} in {workflow}. If you have just saved this step, "
                        f"reload the page. If not, remove {called} here and add it again as a new output.",
                    )
        rows = [row for outputs in (step.outputs, *(outputs for *_names, outputs in others)) for row in outputs or []]
        for row in rows:
            for oid in _output_ids([row]):
                mine = next((mine for mine in new if mine == _library_key(oid) or oid == _library_key(mine)), None)
                if mine:
                    raise RecipeLinkError(
                        "outputs",
                        f"{links.makes[mine]} can't be added like this, because its stock couldn't be told apart from "
                        f"{row.get('name') or 'another output'}. Remove {links.makes[mine]} here and add it again as "
                        "a new output.",
                    )
        # A bottle kept as a reference sample has an id of its own, worked out from its output's.
        lots_of = {lot_id: oid for oid in new if as_uuid(oid) for lot_id in (UUID(oid), library_output_id(oid))}
        lot = (
            self.db.query(InventoryItem.source_output_id)
            .filter(InventoryItem.org_id == org_id, InventoryItem.source_output_id.in_(lots_of))
            .first()
        )
        if lot:
            called = links.makes[lots_of[lot.source_output_id]]
            raise RecipeLinkError(
                "outputs",
                f"{called} can't be added like this, because stock was already made as an output that has since been "
                f"removed. Remove {called} here and add it again as a new output.",
            )

    def _refuse_shared_outputs(
        self, process_id: UUID, org_id: UUID, before: list[StepLinks], after: list[StepLinks]
    ) -> None:
        """Leave outputs that already share an id as they are.

        Taking one away would make the id look like the other's, while lots made under it could be either's. So
        neither goes, and nothing new is linked to them, until support has put the lots right too.
        """
        had, left = (Counter(oid for step in steps for oid in step.output_ids) for steps in (before, after))
        gone = {oid for oid in had if left[oid] < had[oid]}
        used = {(step.id, oid) for step in before for oid, _called in step.uses}
        picked = {oid for step in after for oid, _called in step.uses if (step.id, oid) not in used}
        shared = self._shared(org_id, gone | picked, {process_id: had})
        for step in before:
            for oid, output in step.makes.items():
                if oid in shared & gone:
                    raise RecipeLinkError("outputs", SHARED_ID.format(output=output, what="it can't be removed here"))
        for step in after:
            for oid, called in step.uses:
                if oid in shared & picked:
                    raise RecipeLinkError("inputs", SHARED_ID.format(output=called, what="nothing can be linked to it"))

    def _shared(self, org_id: UUID, output_ids: set[str], known: dict[UUID, Counter] | None = None) -> set[str]:
        """Which of these ids lots of more than one output could have. ``known`` has a workflow's own, as read."""
        if not output_ids:
            return set()
        known = known or {}
        made = Counter()
        for counts in known.values():
            made.update(_claims(counts.elements()))
        makers = self.db.query(Step.process_id, Step.outputs).filter(Step.org_id == org_id, self._may_clash(output_ids))
        for maker, outputs in makers.all():
            if maker not in known:
                made.update(_claims(_output_ids(outputs)))
        return {oid for oid in output_ids if any(made[key] > 1 for key in _claims([oid]))}

    def refuse_recording_shared_outputs(self, org_id: UUID, step: Step) -> None:
        """A step that uses or makes one of them can't be recorded: nobody could say which output a lot is."""
        links = links_of(step)
        called = {**dict(links.uses), **links.makes}
        for oid in sorted(self._shared(org_id, set(called))):
            raise RecipeLinkError(
                "step", SHARED_ID.format(output=called[oid], what=f"{step.name} can't be recorded yet")
            )

    def _rename_where_used(self, step: Step, before: list[StepLinks]) -> list[str]:
        """An input keeps its link by id. Where it still shows the output's old name, show the new one."""
        old = next(links.makes for links in before if links.id == step.id)
        new = links_of(step).makes
        changed = []
        for other in _current_steps(self.db, step.process_id):
            if other.id == step.id or not isinstance(other.inputs, list):
                continue
            inputs = [
                {**row, "name": new[output_key(row.get("source_output_id"))]}
                if isinstance(row, dict)
                and output_key(row.get("source_output_id")) in new
                and row.get("name") == old.get(output_key(row["source_output_id"]))
                else row
                for row in other.inputs
            ]
            if inputs != other.inputs:
                other.inputs = inputs
                changed.append(str(other.id))
        return changed

    def create_process(
        self,
        org_id: UUID,
        name: str,
        description: str | None = None,
        category: ProcessCategory | None = None,
        is_draft: bool = False,
        settings: dict | None = None,
        *,
        commit: bool = True,
    ) -> Process:
        """Create a process. With commit=False the caller owns the transaction."""
        with start_span(
            "process.create",
            attributes={"org_id": str(org_id), "category": category.value if category else None},
        ):
            process = Process(
                org_id=org_id,
                name=name,
                description=description,
                category=category,
                is_draft=is_draft,
                settings=settings or {},
            )
            self.db.add(process)
            self.db.flush()
            _ = process.id

            pv = _insert_process_version(self.db, org_id, process, [], change_summary="Process created")

            ew = EventWriter(self.db, org_id)
            ew.emit(
                event_type="process.created",
                entity_type="process",
                entity_id=process.id,
                payload={
                    **_process_snapshot(process, []),
                    "process_version_id": str(pv.id),
                    "version_number": pv.version_number,
                },
            )
            if commit:
                self.db.commit()
            return process

    def get_process_by_id(self, process_id: UUID, org_id: UUID) -> Process | None:
        """Get process by ID (must be scoped to org)."""
        return self.db.query(Process).filter(Process.id == process_id, Process.org_id == org_id).first()

    def list_processes(self, org_id: UUID) -> list[Process]:
        """List all processes for an organisation"""
        return self.db.query(Process).filter(Process.org_id == org_id).order_by(Process.created_at.desc()).all()

    def list_process_names(self, org_id: UUID, limit: int | None = None) -> list[tuple[UUID, str]]:
        """(id, name) for an org's processes, newest first -- the minimal shape the /core
        hub needs to populate its Active Batches process picker without hydrating full
        rows. ``limit`` bounds the result for a payload that must stay small.
        """
        query = (
            self.db.query(Process.id, Process.name).filter(Process.org_id == org_id).order_by(Process.created_at.desc())
        )
        if limit is not None:
            query = query.limit(limit)
        return [(pid, name or "Untitled process") for pid, name in query.all()]

    def count_processes(self, org_id: UUID) -> int:
        """Count an org's processes without fetching the rows."""
        return self.db.query(func.count(Process.id)).filter(Process.org_id == org_id).scalar() or 0

    def update_process(
        self,
        process_id: UUID,
        org_id: UUID,
        name: str | None = None,
        description: str | None = None,
        category: ProcessCategory | None = None,
        is_draft: bool | None = None,
        settings: dict | None = None,
        if_match: str | None = None,
    ) -> Process | str | None:
        """Update process (must belong to org).

        ``if_match``: opt-in optimistic concurrency. When given, the row is locked
        ``FOR UPDATE`` and its current ``updated_at`` is compared to the token *inside the
        same transaction as the write* -- so two concurrent writers cannot both pass the
        check and both commit (the previous read-compare-then-write left that race open).
        Returns :data:`STALE_WRITE` on a token mismatch; ``None`` if the process is gone.
        """
        with start_span(
            "process.update",
            attributes={"org_id": str(org_id), "process_id": str(process_id)},
        ):
            process = self.get_process_by_id(process_id, org_id)
            if not process:
                return None

            if if_match is not None:
                locked = (
                    self.db.query(Process)
                    .filter(Process.id == process_id, Process.org_id == org_id)
                    .with_for_update()
                    .one_or_none()
                )
                if locked is None:
                    return None
                self.db.refresh(locked, ["updated_at"])
                if _updated_at_iso(locked.updated_at) != if_match:
                    return STALE_WRITE

            diff: dict = {}
            if name is not None and name != process.name:
                diff["name"] = {"before": process.name, "after": name}
                process.name = name
            if description is not None and description != process.description:
                diff["description"] = {"before": process.description, "after": description}
                process.description = description
            if category is not None and category != process.category:
                diff["category"] = {
                    "before": process.category.value if process.category else None,
                    "after": category.value if category else None,
                }
                process.category = category
            if is_draft is not None and is_draft != process.is_draft:
                diff["is_draft"] = {"before": process.is_draft, "after": is_draft}
                process.is_draft = is_draft
            if settings is not None:
                # Merge, not replace: a caller setting one toggle must not silently drop
                # another it doesn't know about.
                merged = {**(process.settings or {}), **settings}
                if merged != (process.settings or {}):
                    diff["settings"] = {"before": process.settings, "after": merged}
                    process.settings = merged

            if not diff:
                if if_match is not None:
                    self.db.rollback()  # nothing to persist -- release the FOR UPDATE lock now
                return process

            steps = _current_steps(self.db, process_id)
            pv = _insert_process_version(self.db, org_id, process, steps, change_summary="Process updated")

            ew = EventWriter(self.db, org_id)
            ew.emit(
                event_type="process.updated",
                entity_type="process",
                entity_id=process.id,
                payload={
                    **_process_snapshot(process, steps),
                    "process_version_id": str(pv.id),
                    "version_number": pv.version_number,
                    "change_summary": "Process updated",
                },
                diff=diff,
            )
            self.db.commit()
            self.db.expire(process, ["updated_at"])
            _ = process.updated_at
            return process

    def delete_process(self, process_id: UUID, org_id: UUID) -> bool:
        """Delete process (cascade deletes steps)"""
        with start_span(
            "process.delete",
            attributes={"org_id": str(org_id), "process_id": str(process_id)},
        ):
            process = self.get_process_by_id(process_id, org_id)
            if not process:
                return False

            before = self._locked_links(process_id, org_id)
            self._refuse_shared_outputs(process_id, org_id, before, [])
            users = self._used_elsewhere(process_id, org_id, {oid for step in before for oid in step.makes})
            if users:
                raise RecipeLinkError(
                    "process", f"{who_uses(users)} what this workflow makes. Pick something else there first."
                )
            steps = _current_steps(self.db, process_id)
            ew = EventWriter(self.db, org_id)
            ew.emit(
                event_type="process.deleted",
                entity_type="process",
                entity_id=process.id,
                payload=_process_snapshot(process, steps),
            )
            self.db.delete(process)
            self.db.commit()
            return True

    def add_step(
        self,
        process_id: UUID,
        org_id: UUID,
        step_number: int,
        name: str,
        position=None,
        description: str | None = None,
        inputs: list | None = None,
        outputs: list | None = None,
        execution_prompts: list | None = None,
        timing: dict | None = None,
        *,
        commit: bool = True,
    ) -> Step | None:
        """Add a step with optional timing fields. With commit=False the caller owns the transaction."""
        with start_span(
            "process.step_add",
            attributes={"org_id": str(org_id), "process_id": str(process_id), "step_number": step_number},
        ):
            process = self.get_process_by_id(process_id, org_id)
            if not process:
                return None

            inputs, outputs = with_output_keys(inputs, "source_output_id"), with_output_keys(outputs, "id")
            before = self._locked_links(process_id, org_id, inputs)
            step = Step(
                org_id=org_id,
                process_id=process_id,
                step_number=step_number,
                position=position,
                name=name,
                description=description,
                inputs=inputs or [],
                outputs=outputs or [],
                execution_prompts=execution_prompts or [],
                **(timing or {}),
            )
            self.db.add(step)
            self.db.flush()
            _ = step.id

            self._refuse_copied_outputs(org_id, step, before)
            all_steps = _current_steps(self.db, process_id)
            self._check_links(process_id, org_id, before, [links_of(s) for s in all_steps], saving=step.id)
            pv = _insert_process_version(self.db, org_id, process, all_steps, change_summary=f"Added step: {name}")

            ew = EventWriter(self.db, org_id)
            ew.emit(
                event_type="process.step_added",
                entity_type="process",
                entity_id=process.id,
                payload={
                    "step": _step_snapshot(step),
                    "process_version_id": str(pv.id),
                    "version_number": pv.version_number,
                    "change_summary": f"Added step: {name}",
                },
            )
            if commit:
                self.db.commit()
            return step

    def update_step(
        self,
        step_id: UUID,
        process_id: UUID,
        org_id: UUID,
        step_number: int | None = None,
        name: str | None = None,
        position=None,
        description: str | None = None,
        inputs: list | None = None,
        outputs: list | None = None,
        execution_prompts: list | None = None,
        timing: dict | None = None,
        if_match: str | None = None,
    ) -> Step | str | None:
        """Update a step.

        ``if_match``: see :meth:`update_process`. The step row is locked ``FOR UPDATE``
        and its ``updated_at`` re-checked in the write transaction; returns
        :data:`STALE_WRITE` on a token mismatch.
        """
        with start_span(
            "process.step_update",
            attributes={"org_id": str(org_id), "process_id": str(process_id), "step_id": str(step_id)},
        ):
            process = self.get_process_by_id(process_id, org_id)
            if not process:
                return None

            inputs, outputs = with_output_keys(inputs, "source_output_id"), with_output_keys(outputs, "id")
            links_before = self._locked_links(process_id, org_id, inputs)
            step = self.db.query(Step).filter(Step.id == step_id, Step.process_id == process_id).first()
            if not step:
                return None

            if if_match is not None:
                locked_step = (
                    self.db.query(Step)
                    .filter(Step.id == step_id, Step.process_id == process_id)
                    .with_for_update()
                    .one_or_none()
                )
                if locked_step is None:
                    return None
                self.db.refresh(locked_step, ["updated_at"])
                if _updated_at_iso(locked_step.updated_at) != if_match:
                    return STALE_WRITE

            # Capture before state for diff
            before = _step_snapshot(step)

            if step_number is not None:
                step.step_number = step_number
            if position is not None:
                step.position = position
            if name is not None:
                step.name = name
            if description is not None:
                step.description = description
            if inputs is not None:
                step.inputs = inputs
            if outputs is not None:
                step.outputs = outputs
            if execution_prompts is not None:
                step.execution_prompts = execution_prompts
            # A key that is present is set, including to None to clear it.
            for field, value in (timing or {}).items():
                setattr(step, field, value)

            after = _step_snapshot(step)
            diff = {
                k: {"before": before.get(k), "after": after.get(k)}
                for k in {**before, **after}
                if before.get(k) != after.get(k)
            }

            if not diff:
                if if_match is not None:
                    self.db.rollback()  # nothing to persist -- release the FOR UPDATE lock now
                return step

            self.db.flush()
            self._refuse_copied_outputs(org_id, step, links_before)
            all_steps = _current_steps(self.db, process_id)
            self._check_links(process_id, org_id, links_before, [links_of(s) for s in all_steps], saving=step.id)
            renamed_in = self._rename_where_used(step, links_before)
            pv = _insert_process_version(
                self.db, org_id, process, all_steps, change_summary=f"Updated step: {step.name}"
            )

            ew = EventWriter(self.db, org_id)
            ew.emit(
                event_type="process.step_updated",
                entity_type="process",
                entity_id=process.id,
                payload={
                    "step": after,
                    "process_version_id": str(pv.id),
                    "version_number": pv.version_number,
                    "change_summary": f"Updated step: {step.name}",
                    **({"inputs_renamed_in": renamed_in} if renamed_in else {}),
                },
                diff={"step": diff},
            )
            self.db.commit()
            self.db.expire(step, ["updated_at"])
            _ = step.updated_at
            return step

    def delete_step(self, step_id: UUID, process_id: UUID, org_id: UUID) -> bool:
        """Delete a step from a process"""
        return bool(self.delete_steps([step_id], process_id, org_id))

    def delete_steps(self, step_ids: list[UUID], process_id: UUID, org_id: UUID) -> list[str] | None:
        """Delete these steps together, or raise and delete none. Returns the names of the ones deleted.

        They are checked as one change, so a step may go with the one it uses, in any order. One that has already gone
        is left out, so a retry is safe. ``None`` when there is no such workflow.
        """
        with start_span(
            "process.step_delete",
            attributes={"org_id": str(org_id), "process_id": str(process_id), "steps": len(step_ids)},
        ):
            process = self.get_process_by_id(process_id, org_id)
            if not process:
                return None

            before = self._locked_links(process_id, org_id)
            steps = (
                self.db.query(Step)
                .filter(Step.id.in_(step_ids), Step.process_id == process_id)
                .order_by(Step.step_number)
                .all()
            )
            if not steps:
                return []

            deleted = [_step_snapshot(step) for step in steps]
            for step in steps:
                self.db.delete(step)
            self.db.flush()

            remaining_steps = _current_steps(self.db, process_id)
            self._check_links(process_id, org_id, before, [links_of(s) for s in remaining_steps])
            names = [step["name"] for step in deleted]
            summary = f"Deleted step{'s' if len(names) > 1 else ''}: {', '.join(names)}"[:500]
            pv = _insert_process_version(self.db, org_id, process, remaining_steps, change_summary=summary)

            ew = EventWriter(self.db, org_id)
            for step in deleted:
                ew.emit(
                    event_type="process.step_deleted",
                    entity_type="process",
                    entity_id=process.id,
                    payload={
                        "deleted_step": step,
                        "process_version_id": str(pv.id),
                        "version_number": pv.version_number,
                        "change_summary": f"Deleted step: {step['name']}",
                    },
                )
            self.db.commit()
            return names

    def reorder_steps(
        self,
        process_id: UUID,
        org_id: UUID,
        updates: list[tuple[UUID, Decimal]],
        if_match: str | None = None,
    ) -> str | None:
        """Batch-update step positions atomically, with the same ProcessVersion/event
        audit trail every other step mutation gets. Caller holds the transaction
        (typically `with sess.begin():` on a dedicated session) — this does not commit.

        Validates every step_id belongs to the process *before* applying any position
        update, so a validation failure can never leave a partial reorder applied
        (the previous inline implementation validated-and-applied in the same loop,
        which meant a mid-loop 404 still committed whatever positions had already
        been written on that same connection, since a `return` from inside a
        `with sess.begin():` block exits normally and commits rather than rolling back).

        Returns None on success, or one of 'process_not_found' | 'no_steps' |
        'step_not_found' | STALE_WRITE identifying which validation failed — the route
        maps that to the matching HTTP status/message. Raises RecipeLinkError when the new
        order would put a step before one whose output it uses.

        ``if_match``: opt-in optimistic concurrency. The structural-version token is the
        newest ``updated_at`` across the process's steps. It is compared here, *after*
        the ``FOR UPDATE`` lock is held and against the locked rows — so a second reorder
        racing the first blocks on the lock and then sees the bumped token, rather than
        both reorders passing a pre-lock check on the request session (as before) and the
        last commit silently winning.
        """
        with start_span(
            "process.step_reorder",
            attributes={"org_id": str(org_id), "process_id": str(process_id)},
        ):
            process = self.get_process_by_id(process_id, org_id)
            if not process:
                return "process_not_found"

            links = self._locked_links(process_id, org_id)
            # Lock all steps for this process to prevent concurrent reorder collisions.
            locked = (
                self.db.query(Step.id, Step.updated_at).filter(Step.process_id == process_id).with_for_update().all()
            )
            locked_ids = {row.id for row in locked}
            if not locked_ids:
                return "no_steps"

            if if_match is not None:
                token = max((row.updated_at for row in locked if row.updated_at), default=None)
                if _updated_at_iso(token) != if_match:
                    return STALE_WRITE

            for step_uuid, _position in updates:
                if step_uuid not in locked_ids:
                    return "step_not_found"

            # A step can't run before the one it uses.
            self._check_links(process_id, org_id, links, moved(links, dict(updates)))

            for step_uuid, position in updates:
                updated = (
                    self.db.query(Step)  # nosemgrep: sqlalchemy-query-in-for-loop — each step gets a distinct position
                    .filter(Step.id == step_uuid, Step.process_id == process_id)
                    .update({"position": position})
                )
                # Already validated + row-locked above, so this is unreachable outside a
                # concurrent delete racing past the lock — kept as a defensive guard.
                if updated != 1:
                    return "step_not_found"

            all_steps = _current_steps(self.db, process_id)
            pv = _insert_process_version(self.db, org_id, process, all_steps, change_summary="Reordered steps")

            ew = EventWriter(self.db, org_id)
            ew.emit(
                event_type="process.steps_reordered",
                entity_type="process",
                entity_id=process.id,
                payload={
                    "step": {"count": len(all_steps)},
                    "process_version_id": str(pv.id),
                    "version_number": pv.version_number,
                    "change_summary": "Reordered steps",
                },
            )
            return None

    def get_process_with_steps(self, process_id: UUID, org_id: UUID) -> Process | None:
        """Get process with all its steps loaded in a single query."""
        return (
            self.db.query(Process)
            .filter(Process.id == process_id, Process.org_id == org_id)
            .options(selectinload(Process.steps))
            .first()
        )

    def get_processes_with_steps(self, process_ids: list[UUID], org_id: UUID) -> dict[UUID, Process]:
        """Batch version of get_process_with_steps — one query for many process IDs, keyed by id."""
        if not process_ids:
            return {}
        processes = (
            self.db.query(Process)
            .filter(Process.id.in_(process_ids), Process.org_id == org_id)
            .options(selectinload(Process.steps))
            .all()
        )
        return {p.id: p for p in processes}

    def get_latest_process_version(self, process_id: UUID) -> ProcessVersion | None:
        """Return the latest ProcessVersion for this process (used when creating executions)."""
        return (
            self.db.query(ProcessVersion)
            .filter(ProcessVersion.process_id == process_id)
            .order_by(ProcessVersion.version_number.desc())
            .first()
        )
