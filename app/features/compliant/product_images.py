"""Core's final-product photos for the products Compliance shows.

Compliance never stores or copies a photo. It names a product the way the Customs settings do,
by a workflow's final output, and asks Core for that workflow's photo: pages get Core's
authenticated image URL, and the PDF export reads the bytes through Core's repository and
embeds a small JPEG copy. Every lookup is keyed on the caller's organisation.
"""

from io import BytesIO
from uuid import UUID

from PIL import Image, UnidentifiedImageError
from sqlalchemy.orm import Session

from app.core.backend.go_live import workflow_outputs
from app.core.backend.product_image_routes import workflow_image_url
from app.core.db.repositories.product_image_repo import ProductImageRepository

# A thumbnail beside a product name in an A4 register: 240 px is sharp at 30 mm.
PDF_IMAGE_SIDE = 240
PDF_JPEG_QUALITY = 72


def final_products(session: Session, org_id: UUID) -> list[dict]:
    """Each workflow's final output, once per name, with the workflow that makes it."""
    return workflow_outputs(session, org_id)["final_outputs"]


def image_urls_by_name(session: Session, org_id: UUID, products: list[dict] | None = None) -> dict[str, str]:
    """Product name (casefolded) -> Core's URL for its workflow's photo, for products that have one."""
    products = final_products(session, org_id) if products is None else products
    process_ids = {UUID(p["process_id"]) for p in products}
    versions = ProductImageRepository(session).workflow_image_versions(org_id, process_ids)
    urls = {}
    for product in products:
        url = workflow_image_url(UUID(product["process_id"]), versions)
        if url:
            urls[product["name"].casefold()] = url
    return urls


def with_image_urls(rows: list[dict] | None, urls: dict[str, str], key: str = "product") -> list[dict]:
    """Copies of ``rows`` with ``product_image_url`` from each product name; ``None`` shows the placeholder.

    Copies, because a lodged period's rows are the stored snapshot's own dicts.
    """
    return [{**row, "product_image_url": urls.get(str(row.get(key) or "").casefold())} for row in rows or []]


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
    """The products section of an audit pack: name, workflow and photo URL (or ``None``)."""
    products = final_products(session, org_id)
    urls = image_urls_by_name(session, org_id, products)
    return [
        {
            "name": p["name"],
            "workflow": p["workflow"],
            "process_id": p["process_id"],
            "product_image_url": urls.get(p["name"].casefold()),
        }
        for p in products
    ]


def pdf_images(session: Session, org_id: UUID, products: list[dict]) -> dict[str, bytes]:
    """process_id -> embeddable JPEG, for the pack products that have a photo."""
    repo = ProductImageRepository(session)
    images = {}
    for product in products:
        if not product.get("product_image_url"):
            continue
        jpeg = pdf_image(repo.workflow_image(org_id, UUID(product["process_id"])))
        if jpeg:
            images[product["process_id"]] = jpeg
    return images
