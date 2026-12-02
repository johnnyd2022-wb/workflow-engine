"""A finished product's identity for tests (wb NAMEID-FIFO).

Sales draw stock by the workflow output it was made from (``steps.outputs[].id``), never by name.
A test that sells, assigns or returns finished stock declares the product as a workflow output,
then gives its lots (``source_output_id``) and its Xero mapping (``biz_e_source_output_id``) that id.
"""

from __future__ import annotations

from uuid import UUID, uuid4

from app.core.db.models.process import ProcessCategory
from app.core.db.repositories.process_repo import ProcessRepository


def declare_output(db, org_id: UUID, name: str, *, unit: str = "bottles", workflow: str | None = None) -> UUID:
    """A one-step workflow whose output is the product ``name``; returns the output's id."""
    output_id = uuid4()
    repo = ProcessRepository(db)
    process = repo.create_process(
        org_id, workflow or f"Make {name}", category=ProcessCategory.MANUFACTURING, is_draft=False
    )
    repo.add_step(
        process_id=process.id,
        org_id=org_id,
        step_number=1,
        position=1000,
        name="Bottle",
        inputs=[],
        outputs=[{"id": str(output_id), "name": name, "quantity": 1, "unit": unit}],
    )
    db.flush()
    return output_id


def output_for(db, org_id: UUID, name: str, **kwargs) -> UUID:
    """The output already declared for ``name`` in this org by :func:`declare_output`, or a new one.

    Lets a fixture that creates several lots and a mapping of one product share one identity.
    """
    from app.core.db.models.step import Step

    for (outputs,) in db.query(Step.outputs).filter(Step.org_id == org_id).all():
        for output in outputs or []:
            if isinstance(output, dict) and output.get("name") == name and output.get("id"):
                return UUID(str(output["id"]))
    return declare_output(db, org_id, name, **kwargs)


def link_product(db, org_id: UUID, name: str, **kwargs) -> UUID:
    """Declare ``name`` as a workflow output (or reuse it) and give the org's finished lots of that
    name with no output yet its id, as a batch would have. Returns the output id.

    For fixtures written before sales keyed on identity: they make lots by name, then map them.
    """
    from app.core.db.models.inventory_item import InventoryItem

    output_id = output_for(db, org_id, name, **kwargs)
    db.query(InventoryItem).filter(
        InventoryItem.org_id == org_id,
        InventoryItem.name == name,
        InventoryItem.inventory_type == "final_product",
        InventoryItem.source_output_id.is_(None),
    ).update({InventoryItem.source_output_id: output_id}, synchronize_session="fetch")
    db.flush()
    return output_id
