"""Tenant-scoped credit note upserts (Xero sync) and return-decision queries (Xero and biz-e notes)."""

import uuid
from datetime import date
from uuid import UUID

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.core.db.column_values import assign_changed
from app.core.utils.time import utc_now
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.xero_credit_note import XeroCreditNote
from app.features.crm.models.xero_credit_note_line import XeroCreditNoteLine

# The only credit notes a Xero sync may read or write (founder decision 1, 2026-12-16).
XERO = "xero"


class XeroCreditNoteRepository:
    def __init__(self, db: Session):
        self.db = db

    def upsert(
        self,
        org_id: UUID,
        xero_tenant_id: str,
        xero_credit_note_id: str,
        **fields,
    ) -> XeroCreditNote:
        # The Xero sync's write path: it only ever reads or updates a credit note that came from Xero
        # (founder decision 1). A biz-e note is never found here, so it is never overwritten.
        note = (
            self.db.query(XeroCreditNote)
            .filter(
                XeroCreditNote.org_id == org_id,
                XeroCreditNote.source == XERO,
                XeroCreditNote.xero_credit_note_id == xero_credit_note_id,
            )
            .first()
        )
        if note is None:
            note = XeroCreditNote(
                id=uuid.uuid4(),
                org_id=org_id,
                xero_credit_note_id=xero_credit_note_id,
                xero_tenant_id=xero_tenant_id,
                **fields,
            )
            self.db.add(note)
        elif assign_changed(note, {"xero_tenant_id": xero_tenant_id, **fields}):
            # Only a real change is written (spec xero_sync AC5).
            note.last_synced_at = utc_now()
            note.updated_at = utc_now()
        return note

    def upsert_lines(self, org_id: UUID, credit_note_id: UUID, line_values: list[dict]) -> bool:
        """Insert, update or retire the note's lines; True if anything was written."""
        existing = (
            self.db.query(XeroCreditNoteLine)
            .filter(XeroCreditNoteLine.org_id == org_id, XeroCreditNoteLine.credit_note_id == credit_note_id)
            .all()
        )
        by_key = {line.line_key: line for line in existing}
        seen: set[str] = set()
        changed = False
        for values in line_values:
            key = str(values["line_key"])
            seen.add(key)
            line = by_key.get(key)
            if line is None:
                line = XeroCreditNoteLine(
                    org_id=org_id,
                    credit_note_id=credit_note_id,
                    line_key=key,
                    **{k: v for k, v in values.items() if k != "line_key"},
                )
                self.db.add(line)
                changed = True
            else:
                updates = {k: v for k, v in values.items() if k != "line_key"}
                if (
                    "units_per_line" in updates
                    and line.units_per_line is not None
                    and updates.get("product_mapping_id") == line.product_mapping_id
                ):
                    # Still the same product: the pack size it was credited at stands, whatever the
                    # mapping says now, so a later pack-size edit can't change what comes back.
                    del updates["units_per_line"]
                if assign_changed(line, {**updates, "is_current": True}):
                    line.updated_at = utc_now()
                    changed = True
        # Keep a removed line and any user's no-return decision as durable history.
        for line in existing:
            if line.line_key not in seen and line.is_current:
                line.is_current = False
                line.updated_at = utc_now()
                changed = True
        return changed

    def missing_line_tax_snapshots(
        self, org_id: UUID, xero_tenant_id: str, *, limit: int = 500
    ) -> list[tuple[UUID, str]]:
        """This org's oldest notes from this Xero tenant that predate the per-line tax snapshot."""
        rows = (
            self.db.query(XeroCreditNote.id, XeroCreditNote.xero_credit_note_id)
            .filter(
                XeroCreditNote.org_id == org_id,
                XeroCreditNote.source == XERO,
                XeroCreditNote.xero_tenant_id == xero_tenant_id,
                ~XeroCreditNote.raw_fields.has_key("line_tax_amounts"),
            )
            .order_by(XeroCreditNote.created_at.asc(), XeroCreditNote.id.asc())
            .limit(limit)
            .all()
        )
        return [(note_id, xero_id) for note_id, xero_id in rows]

    def update_missing_line_tax_snapshot(self, org_id: UUID, note_id: UUID, raw_fields: dict) -> bool:
        """Write a backfilled snapshot only while this tenant's note still lacks it."""
        updated = (
            self.db.query(XeroCreditNote)
            .filter(
                XeroCreditNote.org_id == org_id,
                XeroCreditNote.source == XERO,
                XeroCreditNote.id == note_id,
                ~XeroCreditNote.raw_fields.has_key("line_tax_amounts"),
            )
            .update({XeroCreditNote.raw_fields: raw_fields}, synchronize_session=False)
        )
        return bool(updated)

    def mark_line_tax_unavailable(self, org_id: UUID, note_ids: list[UUID]) -> int:
        """Xero didn't return these: record an empty per-line snapshot so they aren't fetched again.
        Margins then treats a multi-line inclusive credit as untracked, as before, never guessed."""
        notes = (
            self.db.query(XeroCreditNote)
            .filter(
                XeroCreditNote.org_id == org_id,
                XeroCreditNote.source == XERO,
                XeroCreditNote.id.in_(note_ids),
                ~XeroCreditNote.raw_fields.has_key("line_tax_amounts"),
            )
            .all()
            if note_ids
            else []
        )
        for note in notes:
            note.raw_fields = {**(note.raw_fields or {}), "line_tax_amounts": {}}
        return len(notes)

    def mark_missing_as_deleted(self, org_id: UUID, xero_tenant_id: str, seen_ids: set[str]) -> int:
        """During a full sync, mark this tenant's credit notes Xero no longer lists as DELETED. Only
        notes that came from Xero: a biz-e credit note is never marked DELETED by a sync, or its credit
        would drop out of revenue and its pending returns (founder decision 1)."""
        query = self.db.query(XeroCreditNote).filter(
            XeroCreditNote.org_id == org_id,
            XeroCreditNote.source == XERO,
            XeroCreditNote.xero_tenant_id == xero_tenant_id,
            XeroCreditNote.status.in_(["DRAFT", "SUBMITTED", "AUTHORISED", "PAID"]),
        )
        if seen_ids:
            query = query.filter(~XeroCreditNote.xero_credit_note_id.in_(list(seen_ids)))
        now = utc_now()
        return int(
            query.update(
                {
                    XeroCreditNote.status: "DELETED",
                    XeroCreditNote.last_synced_at: now,
                    XeroCreditNote.updated_at: now,
                },
                synchronize_session=False,
            )
            or 0
        )

    def pending_returns(
        self, org_id: UUID, *, page: int = 1, page_size: int = 25, on_copies: dict | None = None
    ) -> tuple[list[tuple], int]:
        """``on_copies``: goods back against each line's copy in the other system (``returned_on_copies``)."""
        from app.features.crm.models.sales_return import SalesReturn

        covered = case(on_copies, value=XeroCreditNoteLine.id, else_=0) if on_copies else 0

        returned = (
            select(func.sum(SalesReturn.quantity))
            .where(SalesReturn.org_id == org_id, SalesReturn.credit_note_line_id == XeroCreditNoteLine.id)
            .correlate(XeroCreditNoteLine)
            .scalar_subquery()
        )
        query = (
            self.db.query(XeroCreditNoteLine, XeroCreditNote, ProductMapping)
            .join(
                XeroCreditNote,
                (XeroCreditNote.org_id == XeroCreditNoteLine.org_id)
                & (XeroCreditNote.id == XeroCreditNoteLine.credit_note_id),
            )
            .join(
                ProductMapping,
                (ProductMapping.org_id == XeroCreditNoteLine.org_id)
                & (ProductMapping.id == XeroCreditNoteLine.product_mapping_id),
            )
            .filter(
                XeroCreditNoteLine.org_id == org_id,
                XeroCreditNoteLine.is_current.is_(True),
                XeroCreditNoteLine.product_mapping_id.isnot(None),
                XeroCreditNoteLine.no_return_at.is_(None),
                XeroCreditNote.status.in_(["AUTHORISED", "PAID"]),
                XeroCreditNote.overlap.is_(None),
                # GL-P01b: a line stays pending until what came back covers what was credited, in
                # stock units: a credited case of three is pending until three bottles are back.
                # The line's own pack size, fixed when it was mapped: never the mapping's as edited since.
                func.coalesce(returned, 0) + covered
                < func.coalesce(func.abs(XeroCreditNoteLine.quantity), 1)
                * func.coalesce(XeroCreditNoteLine.units_per_line, ProductMapping.units_per_line, 1),
            )
        )
        total = query.with_entities(func.count(XeroCreditNoteLine.id)).scalar() or 0
        rows = (
            query.order_by(
                XeroCreditNote.date.asc().nulls_last(), XeroCreditNote.number.asc(), XeroCreditNoteLine.line_key
            )
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )
        return rows, int(total)

    def credit_total_for_period(self, org_id: UUID, start: date, end: date):
        return (
            self.db.query(func.coalesce(func.sum(XeroCreditNote.total), 0))
            .filter(
                XeroCreditNote.org_id == org_id,
                XeroCreditNote.status.in_(["AUTHORISED", "PAID"]),
                XeroCreditNote.overlap.is_(None),
                XeroCreditNote.date >= start,
                XeroCreditNote.date < end,
            )
            .scalar()
        )
