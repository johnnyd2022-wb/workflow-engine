"""Core's final-product photos for the products Compliance shows (IMG-COMPLIANT).

Identity is always a key, never a name:
- a workflow's final output is its workflow's id (``process_id``), and its photo is that workflow's;
- a stock lot is its inventory item id, and Core resolves its photo through the lot's recorded batch;
- a Customs product profile is its workflow output (``output_id``, wb NAMEID-EXCISE) and shows that
  output's workflow's photo (``process_id``). An unlinked profile shows the placeholder until a
  person picks its "Workflow – Output"; it is never matched to a workflow by name.

Names are only shown. When two shown names collide, the label is disambiguated
(``"Workflow – Output"``), never resolved by picking one. Compliance never stores or copies a photo:
pages get Core's authenticated URL, and the PDF embeds a small JPEG read through Core's repository.
"""

from collections.abc import Iterable
from io import BytesIO
from uuid import UUID

from flask import url_for
from PIL import Image, UnidentifiedImageError
from sqlalchemy.orm import Session

from app.core.backend.go_live import final_outputs_by_workflow
from app.core.backend.product_image_routes import workflow_image_url
from app.core.db.models.inventory_item import InventoryItem, InventoryType
from app.core.db.repositories.product_image_repo import ProductImageRepository
from app.core.domain.library_stock import library_output_id

# A thumbnail beside a product name in an A4 register: 240 px is sharp at 30 mm.
PDF_IMAGE_SIDE = 240
PDF_JPEG_QUALITY = 72
DASH = " – "


def final_outputs(session: Session, org_id: UUID) -> list[dict]:
    """Every workflow's final outputs, one entry per (workflow id, output), with a display label."""
    entries = final_outputs_by_workflow(session, org_id)
    for entry, label in zip(entries, disambiguate(entries), strict=True):
        entry["label"] = label
        try:
            entry["output_id"] = UUID(str(entry["output_id"]))
        except ValueError:
            entry["output_id"] = None
    return entries


def customs_outputs(session: Session, org_id: UUID) -> list[dict]:
    """Current final outputs and retired outputs still represented by identified finished lots."""
    entries = final_outputs(session, org_id)
    known = {entry["output_id"] for entry in entries if entry["output_id"] is not None}
    stock = (
        session.query(InventoryItem.source_output_id, InventoryItem.name, InventoryItem.unit)
        .filter(
            InventoryItem.org_id == org_id,
            InventoryItem.inventory_type == InventoryType.FINAL_PRODUCT.value,
            InventoryItem.source_output_id.isnot(None),
            ~InventoryItem.extra_data.contains({"library_stock": True}) | InventoryItem.extra_data.is_(None),
        )
        .distinct(InventoryItem.source_output_id)
        .order_by(InventoryItem.source_output_id, InventoryItem.created_at.desc(), InventoryItem.id)
    ).all()
    library_ids = {library_output_id(output_id) for output_id in known | {row[0] for row in stock}}
    entries.extend(
        {
            "output_id": output_id,
            "name": name,
            "unit": unit,
            "workflow": None,
            "process_id": None,
        }
        for output_id, name, unit in stock
        if output_id not in known and output_id not in library_ids
    )
    for entry, label in zip(entries, disambiguate(entries), strict=True):
        entry["label"] = label
    return entries


def disambiguate(entries: list[dict]) -> list[str]:
    """Display labels for final outputs: the output's name, or more context when names collide.

    ``Output`` → ``Workflow – Output`` → ``Workflow – Output (final step)`` → a running number.
    Only labels change; identity stays each entry's workflow id.
    """

    def collisions(labels):
        counts: dict[str, int] = {}
        for label in labels:
            counts[label.casefold()] = counts.get(label.casefold(), 0) + 1
        return {key for key, n in counts.items() if n > 1}

    labels = [e["name"] for e in entries]
    for widen in (
        lambda e, label: f"{e['workflow'] or 'Historical stock'}{DASH}{e['name']}",
        lambda e, label: f"{label} ({e['step']})" if e.get("step") else label,
    ):
        clash = collisions(labels)
        if not clash:
            return labels
        labels = [
            widen(e, label) if label.casefold() in clash else label for e, label in zip(entries, labels, strict=True)
        ]
    clash = collisions(labels)
    reserved = {label.casefold() for label in labels}
    next_number: dict[str, int] = {}
    numbered = []
    for label in labels:
        key = label.casefold()
        if key in clash:
            number = next_number.get(key, 1)
            candidate = f"{label} · {number}"
            while candidate.casefold() in reserved:
                number += 1
                candidate = f"{label} · {number}"
            next_number[key] = number + 1
            reserved.add(candidate.casefold())
            label = candidate
        numbered.append(label)
    return numbered


def customs_product_rows(outputs, profiles):
    """Customs products, by identity (wb NAMEID-EXCISE): ``(profile, output, choices)`` per row.

    One row per current or historical stock output, with that output's profile. Other profiles
    keep their own row. Profiles without an output get the unused outputs as choices.
    """
    by_output = {profile.output_id: profile for profile in profiles if profile.output_id is not None}
    shown = set()
    for output in outputs:
        profile = by_output.get(output["output_id"]) if output["output_id"] is not None else None
        if profile is not None:
            shown.add(profile.id)
        yield profile, output, []
    free = [o for o in outputs if o["output_id"] is not None and o["output_id"] not in by_output]
    for profile in profiles:
        if profile.id in shown:
            continue
        yield profile, None, free if profile.output_id is None else []


def workflow_image_urls(session: Session, org_id: UUID, process_ids: Iterable[UUID | None]) -> dict[UUID, str]:
    """Workflow id -> Core's URL for its photo, for the caller's workflows that have one."""
    ids = {pid for pid in process_ids if pid is not None}
    versions = ProductImageRepository(session).workflow_image_versions(org_id, ids)
    return {pid: workflow_image_url(pid, versions) for pid in versions}


def lot_images(session: Session, org_id: UUID, item_ids: Iterable[UUID | str | None]) -> dict[str, tuple[str, str]]:
    """Inventory item id -> (Core image id, Core URL), through each lot's recorded batch."""
    ids = set()
    for item_id in item_ids:
        try:
            ids.add(UUID(str(item_id)))
        except (TypeError, ValueError):
            continue
    found = ProductImageRepository(session).inventory_images(org_id, ids)
    return {
        str(item_id): (str(image_id), url_for("core.get_inventory_product_image", item_id=item_id, v=version))
        for item_id, (image_id, version) in found.items()
    }


def shared_image(item_ids: list, images: dict[str, tuple[str, str]]) -> str | None:
    """The URL when every lot resolves to one and the same photo; otherwise ``None`` (placeholder)."""
    resolved = [images.get(str(item_id)) for item_id in item_ids]
    if not resolved or any(image is None for image in resolved):
        return None
    return resolved[0][1] if len({image_id for image_id, _ in resolved}) == 1 else None


def pdf_image(content: bytes | None) -> bytes | None:
    """A small JPEG of a stored photo for the PDF, or ``None`` when it can't be read."""
    if not content:
        return None
    try:
        with Image.open(BytesIO(content)) as original:
            original.load()
            image = original.convert("RGBA")
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        return None
    image.thumbnail((PDF_IMAGE_SIDE, PDF_IMAGE_SIDE), Image.Resampling.LANCZOS)
    flat = Image.new("RGB", image.size, (255, 255, 255))
    flat.paste(image, mask=image.getchannel("A"))
    buffer = BytesIO()
    flat.save(buffer, "JPEG", quality=PDF_JPEG_QUALITY, optimize=True)
    return buffer.getvalue()


def pack_products(session: Session, org_id: UUID) -> list[dict]:
    """The products section of an audit pack: one entry per workflow final output.

    ``label`` is what people read; ``process_id`` is for the PDF builder and the frontend only.
    """
    outputs = final_outputs(session, org_id)
    urls = workflow_image_urls(session, org_id, (o["process_id"] for o in outputs))
    return [
        {
            "label": o["label"],
            "name": o["name"],
            "workflow": o["workflow"],
            "process_id": str(o["process_id"]),
            "product_image_url": urls.get(o["process_id"]),
        }
        for o in outputs
    ]


def pdf_images(session: Session, org_id: UUID, products: list[dict]) -> dict[str, bytes]:
    """process_id -> embeddable JPEG, for the pack products that have a photo."""
    repo = ProductImageRepository(session)
    images = {}
    for process_id in {p["process_id"] for p in products if p.get("product_image_url")}:
        jpeg = pdf_image(repo.workflow_image(org_id, UUID(process_id)))
        if jpeg:
            images[process_id] = jpeg
    return images
