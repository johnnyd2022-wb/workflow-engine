"""CRMService — high-level CRM queries, notes, tasks, and product mapping."""

from datetime import UTC, date, timedelta
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import requests
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.core.backend.event_writer import EventWriter
from app.core.backend.tasks import TASK_FIELD_LABELS, board_lane, refuse_stale_task_edit
from app.core.db.models.inventory_item import InventoryItem, InventoryType
from app.core.db.models.step import Step
from app.core.services.product_identity import label_outputs, mapped_products, mapping_products
from app.features.crm.repositories.crm_task_repo import CRMNoteRepository, CRMTaskRepository
from app.features.crm.repositories.customer_link_repo import xero_id_in
from app.features.crm.repositories.product_mapping_repo import ProductMappingRepository
from app.features.crm.repositories.sales_traceability_repo import SalesTraceabilityConfigRepository
from app.features.crm.repositories.xero_contact_repo import XeroContactRepository
from app.features.crm.repositories.xero_invoice_repo import XeroInvoiceRepository
from app.features.crm.repositories.xero_sync_job_repo import XeroSyncJobRepository
from app.features.crm.repositories.xero_tenant_repo import XeroTenantRepository
from app.features.crm.repositories.xero_token_repo import XeroTokenRepository
from app.features.crm.sales_calendar import SALES_TZ, sales_today
from app.features.crm.services.mapping_rules import clashes_with, lock_mappings, refuse_clash, suggestions
from app.features.crm.services.sales_sources import stock_units
from app.features.crm.services.sales_traceability_service import SalesTraceabilityService
from app.features.crm.services.xero_oauth_service import XeroOAuthService, XeroTokenExpiredError
from app.observability import get_logger, start_span

logger = get_logger(__name__)


class MatchingModeChangeError(Exception):
    """Changing the matching mode needs inventory.adjust (SALES-PERM)."""

    def __init__(self, current: str, wanted: str):
        super().__init__(f"matching mode {current} -> {wanted} needs inventory.adjust")
        self.current, self.wanted = current, wanted


class MappingInUseError(Exception):
    """A product named on a biz-e invoice line or invoice item can be turned off, not deleted."""


class CRMService:
    def __init__(self, db: Session):
        self.db = db
        self.contact_repo = XeroContactRepository(db)
        self.invoice_repo = XeroInvoiceRepository(db)
        self.note_repo = CRMNoteRepository(db)
        self.task_repo = CRMTaskRepository(db)
        self.mapping_repo = ProductMappingRepository(db)
        self.traceability_repo = SalesTraceabilityConfigRepository(db)
        self.tenant_repo = XeroTenantRepository(db)
        self.token_repo = XeroTokenRepository(db)
        self.sync_job_repo = XeroSyncJobRepository(db)

    def _emit_event(
        self,
        *,
        org_id: UUID,
        event_type: str,
        entity_type: str,
        entity_id: UUID,
        payload: dict[str, Any],
        diff: dict[str, Any] | None = None,
        actor_id: UUID | None = None,
        actor_label: str | None = None,
    ) -> None:
        """Emit one CRM entity event in the current transaction."""
        EventWriter(self.db, org_id).emit(
            event_type=event_type,
            entity_type=entity_type,
            entity_id=entity_id,
            payload=payload,
            diff=diff,
            actor_id=actor_id,
            actor_label=actor_label,
        )

    def _log_access_denied(self, *, org_id: UUID, ref_kind: str, ref_id: UUID) -> None:
        """Log a rejected org-scoped lookup before the route turns it into a generic
        404/400. A rejected lookup here is a tenant-boundary probe (or a stale link) —
        without this it leaves no trace at all. Same `access_denied` event name as
        app/core/security/permissions.py and app/core/db/repositories/inventory_repo.py
        so one query covers all three.
        """
        logger.warning(
            "access_denied",
            reason=f"{ref_kind}_not_found_or_cross_org",
            feature="crm",
            org_id=str(org_id),
            ref_kind=ref_kind,
            ref_id=str(ref_id),
        )

    # ------------------------------------------------------------------
    # Connection status
    # ------------------------------------------------------------------

    def get_xero_status(self, org_id: UUID) -> dict:
        tenant = self.tenant_repo.get_connected(org_id)
        token = self.token_repo.get(org_id)
        latest_job = self.sync_job_repo.get_latest(org_id)

        from app.features.xero_sync.services.queue import sync_enabled, sync_status

        if not tenant:
            last = self.tenant_repo.latest(org_id)
            return {
                "connected": False,
                "is_connected": False,
                "last_tenant_name": last.xero_tenant_name if last else None,
            }

        sync = sync_status(
            self.db, org_id, connected=True, tenant_id=tenant.xero_tenant_id, connected_at=tenant.connected_at
        )
        if not token:
            return {"connected": False, "is_connected": False, "reconnect_required": True, "sync": sync}

        # While the Xero sync worker is switched off, keep refreshing a near-expiry token during normal CRM
        # use, as before, so an idle org's refresh token doesn't lapse (spec xero_sync R2-G7). Once it is on,
        # its hourly sync keeps tokens alive and this read never calls Xero.
        if not sync_enabled():
            try:
                XeroOAuthService(self.db).get_valid_token(org_id)
            except XeroTokenExpiredError:
                return {"connected": False, "is_connected": False, "reconnect_required": True, "sync": sync}
            except requests.RequestException as exc:  # Xero is down: still connected (spec R3)
                logger.warning("crm_xero_status_refresh_failed", org_id=str(org_id), error_type=type(exc).__name__)

        if sync["error_code"] == "reconnect_required":
            return {"connected": False, "is_connected": False, "reconnect_required": True, "sync": sync}

        return {
            "connected": True,
            "is_connected": True,
            "tenant_name": tenant.xero_tenant_name,
            "tenant_id": tenant.xero_tenant_id,
            "counts_from": tenant.counts_from.isoformat() if tenant.counts_from else None,
            "setup_finished": tenant.setup_finished_at is not None,
            "last_successful_sync_at": tenant.last_successful_sync_at.isoformat()
            if tenant.last_successful_sync_at
            else None,
            "connected_at": tenant.connected_at.isoformat() if tenant.connected_at else None,
            "contacts_count": self.contact_repo.count_for_org(org_id),
            "invoices_count": self.invoice_repo.count_for_org(org_id),
            "latest_sync": _serialise_sync_job(latest_job) if latest_job else None,
            "sync": sync,
        }

    # ------------------------------------------------------------------
    # Contacts
    # ------------------------------------------------------------------

    def list_customers(
        self,
        org_id: UUID,
        search: str | None = None,
        status: str | None = None,
        sort_by: str = "name",
        sort_dir: str = "asc",
        page: int = 1,
        page_size: int = 50,
        missing_contact: bool = False,
    ) -> dict:
        contacts, total = self.contact_repo.list_paginated(
            org_id=org_id,
            search=search,
            status=status,
            sort_by=sort_by,
            sort_dir=sort_dir,
            page=page,
            page_size=page_size,
            missing_contact=missing_contact,
        )
        last_contact = self.contact_repo.last_contact_for_org(org_id, [c.id for c in contacts]) if contacts else {}
        return {
            "customers": [
                {**_serialise_contact(c), **_serialise_last_contact(last_contact.get(c.id))} for c in contacts
            ],
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": max(1, (total + page_size - 1) // page_size),
        }

    def get_customer(self, contact_id: UUID, org_id: UUID) -> dict | None:
        contact = self.contact_repo.get_by_id(contact_id, org_id)
        if not contact:
            self._log_access_denied(org_id=org_id, ref_kind="contact_id", ref_id=contact_id)
            return None
        invoices, _ = self.invoice_repo.list_for_contact(contact_id, org_id, page_size=5)
        notes = self.note_repo.list_for_contact(contact_id, org_id)
        tasks = self.task_repo.list_for_org(org_id, contact_id=contact_id)
        mappings = self.mapping_repo.list_for_org(org_id)
        last_contact = self.contact_repo.last_contact_for_org(org_id, [contact.id])
        from app.features.crm.services.contact_service import ContactSyncService

        sync = ContactSyncService(self.db)
        return {
            "customer": {**_serialise_contact(contact), **_serialise_last_contact(last_contact.get(contact.id))},
            "xero_sync": {
                **sync.describe(contact),
                "default": sync.sync_default(org_id),
                # Xero is connected and doesn't have this customer: offer to link them (SALES-NX-IDENTITY).
                "needs_link": sync.needs_link(contact),
            },
            "xero_connection": sync.connection(org_id),
            "recent_invoices": [_serialise_invoice(i, with_line_items=True, db=self.db) for i in invoices],
            "notes": [_serialise_note(n) for n in notes],
            "tasks": [_serialise_task(t, db=self.db) for t in tasks],
            "product_mappings": [_serialise_mapping(m) for m in mappings],
        }

    # ------------------------------------------------------------------
    # Invoices
    # ------------------------------------------------------------------

    def get_customer_invoices(self, contact_id: UUID, org_id: UUID, page: int = 1, page_size: int = 25) -> dict:
        invoices, total = self.invoice_repo.list_for_contact(contact_id, org_id, page=page, page_size=page_size)
        return {
            "invoices": [_serialise_invoice(i, with_line_items=True, db=self.db) for i in invoices],
            "total": total,
            "page": page,
            "page_size": page_size,
        }

    def search_invoices(self, org_id: UUID, **filters) -> dict:
        """The Invoices page: biz-e and Xero invoices together, without their lines."""
        rows, total = self.invoice_repo.search_for_org(org_id, today=sales_today(), **filters)
        return {
            "invoices": [{**_serialise_invoice(inv), "contact_name": name} for inv, name in rows],
            "total": total,
            "page": filters["page"],
            "page_size": filters["page_size"],
        }

    def get_org_invoices(
        self,
        org_id: UUID,
        *,
        kind: str = "all",
        page: int = 1,
        page_size: int = 50,
    ) -> dict:
        start_date = None
        end_date = None
        outstanding_only = False
        if kind == "this_month":
            today = sales_today()
            start_date = today.replace(day=1)
            if start_date.month == 12:
                end_date = start_date.replace(year=start_date.year + 1, month=1)
            else:
                end_date = start_date.replace(month=start_date.month + 1)
        elif kind == "outstanding":
            outstanding_only = True

        invoices, total = self.invoice_repo.list_for_org(
            org_id,
            start_date=start_date,
            end_date=end_date,
            outstanding_only=outstanding_only,
            page=page,
            page_size=page_size,
        )
        from app.features.crm.models.xero_contact import XeroContact

        contact_ids = [inv.contact_id for inv in invoices if inv.contact_id]
        contact_name_map: dict[str, str] = {}
        if contact_ids:
            contact_rows = (
                self.db.query(XeroContact.id, XeroContact.name)
                .filter(XeroContact.org_id == org_id, XeroContact.id.in_(contact_ids))
                .all()
            )
            contact_name_map = {str(row.id): row.name for row in contact_rows}

        serialised = [_serialise_invoice(i, with_line_items=True, db=self.db) for i in invoices]
        for row in serialised:
            cid = row.get("contact_id")
            row["contact_name"] = contact_name_map.get(cid) if cid else None

        return {
            "invoices": serialised,
            "total": total,
            "total_count": total,
            "has_more": page * page_size < total,
            "totals": {
                "revenue": self.invoice_repo.list_revenue(
                    org_id, start_date=start_date, end_date=end_date, outstanding_only=outstanding_only
                )
            },
            "page": page,
            "page_size": page_size,
            "kind": kind,
        }

    def get_customer_analytics(
        self,
        contact_id: UUID,
        org_id: UUID,
        *,
        start_date=None,
        end_date=None,
    ) -> dict:
        monthly = self.invoice_repo.monthly_sales_totals_for_contact(
            contact_id=contact_id,
            org_id=org_id,
            start_date=start_date,
            end_date=end_date,
        )
        sales_rows = self.invoice_repo.top_products(
            contact_id=contact_id,
            org_id=org_id,
            limit=None,
            start_date=start_date,
            end_date=end_date,
        )
        products, unmapped = self._rank_product_rows(org_id, sales_rows)
        top_products = label_outputs(
            self.db, org_id, self._rank_product_totals(products + unmapped, True)[:8], "description"
        )
        total_revenue = sum(float(row.get("total") or 0) for row in monthly)
        total_invoices = sum(int(row.get("invoice_count") or 0) for row in monthly)
        return {
            "monthly_sales": monthly,
            "top_products": top_products,
            "total_revenue": total_revenue,
            "total_invoices": total_invoices,
        }

    def get_customer_line_item_options(self, contact_id: UUID, org_id: UUID) -> list[dict]:
        return self.invoice_repo.line_item_options_for_contact(contact_id, org_id)

    def get_org_line_item_options(self, org_id: UUID) -> list[dict]:
        return self.invoice_repo.line_item_options_for_org(org_id)

    def get_customer_line_item_pricing(
        self,
        contact_id: UUID,
        org_id: UUID,
        *,
        description: str | None = None,
        item_code: str | None = None,
    ) -> dict | None:
        return self.invoice_repo.line_item_pricing_for_contact(
            contact_id,
            org_id,
            description=description,
            item_code=item_code,
        )

    def suggest_invoice_due_date(
        self, contact_id: UUID, org_id: UUID, invoice_date, *, fetch_from_xero: bool = True
    ) -> date | None:
        """``fetch_from_xero=False`` (an assistant's read-only token) uses only the terms already
        stored: no Xero call, and nothing saved back (design review S2)."""
        contact = self.contact_repo.get_by_id(contact_id, org_id)
        if not contact:
            self._log_access_denied(org_id=org_id, ref_kind="contact_id", ref_id=contact_id)
            raise ValueError("Customer not found")
        terms = contact.payment_terms
        if not terms and contact.xero_contact_id and fetch_from_xero:
            try:
                from app.features.crm.services.xero_api_client import XeroAPIClient

                terms = XeroAPIClient(
                    self.db, org_id, expected_tenant_id=contact.xero_tenant_id
                ).get_contact_payment_terms(contact.xero_contact_id)
                if terms:
                    contact.payment_terms = terms
                    self.db.commit()
            except Exception:
                terms = None
        if terms and isinstance(terms, dict):
            sales = terms.get("sales") if isinstance(terms.get("sales"), dict) else None
            if sales:
                type_raw = str(sales.get("type") or "").upper()
                day_raw = sales.get("day")
                if ("MONTH" in type_raw or "FOLLOWINGMONTH" in type_raw) and not day_raw:
                    inferred_day = self.invoice_repo.inferred_due_day_for_contact(contact_id, org_id)
                    if inferred_day:
                        patched = dict(terms)
                        patched_sales = dict(sales)
                        patched_sales["day"] = inferred_day
                        patched["sales"] = patched_sales
                        terms = patched
        return _suggest_due_date_from_terms(invoice_date, terms)

    def get_traceability_config(self, org_id: UUID) -> dict:
        row = self.traceability_repo.get_for_org(org_id)
        if not row:
            return {
                "matching_strategy": "fifo",
                "matching_key": "batch_id",
                "manual_review_days": 7,
                "strict_mapping": True,
                "task_done_archive_days": 7,
                "revenue_baseline_target_mtd": None,
                "obfuscate_sales_figures": False,
            }
        return {
            "matching_strategy": row.matching_strategy,
            "matching_key": row.matching_key,
            "manual_review_days": row.manual_review_days,
            "strict_mapping": bool(row.strict_mapping),
            "task_done_archive_days": int(getattr(row, "task_done_archive_days", 7) or 7),
            "revenue_baseline_target_mtd": float(row.revenue_baseline_target_mtd)
            if getattr(row, "revenue_baseline_target_mtd", None) is not None
            else None,
            "obfuscate_sales_figures": bool(getattr(row, "obfuscate_sales_figures", False)),
        }

    def update_traceability_config(self, org_id: UUID, data: dict, *, may_change_mode: bool = True) -> dict:
        """Save the sales-traceability settings.

        ``may_change_mode`` is False for someone without inventory.adjust (SALES-PERM): the
        matching mode decides whether waiting sales take stock. It is checked here, against the
        mode as it is under the lock, in the same transaction that writes, so a change committed
        by someone else in between can't be overwritten by a request that may not change it.
        """
        self.traceability_repo.lock_for_update(org_id)
        before = self.get_traceability_config(org_id)
        # A save that leaves the mode out keeps it; it used to fall back to fifo silently.
        strategy = (data.get("matching_strategy") or before["matching_strategy"] or "fifo").strip().lower()
        if strategy not in {"fifo", "manual", "hybrid"}:
            raise ValueError("matching_strategy must be fifo, manual, or hybrid")
        if strategy != before["matching_strategy"] and not may_change_mode:
            raise MatchingModeChangeError(before["matching_strategy"], strategy)
        manual_review_days = int(data.get("manual_review_days") or 7)
        manual_review_days = min(90, max(1, manual_review_days))
        strict_mapping = bool(data.get("strict_mapping", True))
        task_done_archive_days = int(data.get("task_done_archive_days") or 7)
        task_done_archive_days = min(90, max(1, task_done_archive_days))
        revenue_baseline_target_mtd = data.get("revenue_baseline_target_mtd")
        if revenue_baseline_target_mtd in ("", None):
            revenue_baseline_target_mtd = None
        else:
            try:
                revenue_baseline_target_mtd = Decimal(str(revenue_baseline_target_mtd))
            except InvalidOperation:
                raise ValueError("Revenue target must be a number.") from None
            if not revenue_baseline_target_mtd.is_finite() or not 0 <= revenue_baseline_target_mtd < Decimal("1e10"):
                raise ValueError("Revenue target is outside the allowed range.")
            if revenue_baseline_target_mtd != revenue_baseline_target_mtd.quantize(Decimal("0.01")):
                raise ValueError("Revenue target can have at most two decimal places.")
        obfuscate_sales_figures = bool(data.get("obfuscate_sales_figures", before["obfuscate_sales_figures"]))
        row = self.traceability_repo.upsert(
            org_id=org_id,
            matching_strategy=strategy,
            matching_key="batch_id",
            manual_review_days=manual_review_days,
            strict_mapping=strict_mapping,
            task_done_archive_days=task_done_archive_days,
            revenue_baseline_target_mtd=revenue_baseline_target_mtd,
            obfuscate_sales_figures=obfuscate_sales_figures,
        )
        self.db.flush()  # populate row.id (client-side default) when upsert inserted a new row
        updated = {
            "matching_strategy": row.matching_strategy,
            "matching_key": row.matching_key,
            "manual_review_days": row.manual_review_days,
            "strict_mapping": bool(row.strict_mapping),
            "task_done_archive_days": int(getattr(row, "task_done_archive_days", 7) or 7),
            "revenue_baseline_target_mtd": float(row.revenue_baseline_target_mtd)
            if getattr(row, "revenue_baseline_target_mtd", None) is not None
            else None,
            "obfuscate_sales_figures": bool(getattr(row, "obfuscate_sales_figures", False)),
        }
        self._emit_event(
            org_id=org_id,
            event_type="crm_traceability_config.updated",
            entity_type="crm_traceability_config",
            entity_id=row.id,
            payload=updated,
            diff=_dict_diff(before, updated),
        )
        self.db.commit()
        return updated

    def create_customer_invoice(
        self,
        contact_id: UUID,
        org_id: UUID,
        data: dict,
        *,
        request_token: str | None = None,
        expected_tenant_id: str | None = None,
    ) -> dict:
        """``expected_tenant_id``: the Xero organisation this create belongs to. If another one is
        connected by the time it is sent, nothing is sent (``XeroConnectionChangedError``)."""
        from datetime import date

        rows = data.get("line_items") or []
        with start_span(
            "crm.invoice.create",
            attributes={
                "org_id": str(org_id),
                "contact_id": str(contact_id),
                "line_item_count": len(rows),
            },
        ):
            contact = self.contact_repo.get_by_id(contact_id, org_id)
            if not contact:
                self._log_access_denied(org_id=org_id, ref_kind="contact_id", ref_id=contact_id)
                raise ValueError("Customer not found")
            contact_xero_id = xero_id_in(self.db, contact, expected_tenant_id)
            if not contact_xero_id:
                raise ValueError("Customer is missing Xero contact id")

            invoice_date_raw = data.get("invoice_date")
            if not invoice_date_raw:
                raise ValueError("invoice_date is required")
            invoice_date = (
                date.fromisoformat(invoice_date_raw) if isinstance(invoice_date_raw, str) else invoice_date_raw
            )

            due_date = None
            if data.get("due_date"):
                due_date = (
                    date.fromisoformat(data["due_date"]) if isinstance(data["due_date"], str) else data["due_date"]
                )
            if due_date is None:
                due_date = _suggest_due_date_from_terms(invoice_date, contact.payment_terms)

            # biz-e only ever creates DRAFT invoices (founder, 2026-12-08): a person reviews and
            # approves them in Xero. A payload that asks for any other status is refused rather than
            # quietly drafted.
            requested_status = str(data.get("invoice_status") or "DRAFT").strip().upper()
            if requested_status != "DRAFT":
                raise ValueError("Invoices are created as drafts only. Approve them in Xero once checked.")

            if not rows:
                raise ValueError("At least one line item is required")

            line_items = []
            for idx, row in enumerate(rows):
                description = (row.get("description") or "").strip()
                item_code = (row.get("item_code") or "").strip() or None
                quantity = row.get("quantity")
                unit_amount = row.get("unit_amount")
                if not description:
                    raise ValueError(f"line_items[{idx}].description is required")
                if quantity is None or float(quantity) <= 0:
                    raise ValueError(f"line_items[{idx}].quantity must be > 0")
                if unit_amount is None:
                    raise ValueError(f"line_items[{idx}].unit_amount is required")
                line_items.append(
                    {
                        "description": description,
                        "item_code": item_code,
                        "quantity": float(quantity),
                        "unit_amount": float(unit_amount),
                        "tax_type": (row.get("tax_type") or "").strip() or None,
                        "account_code": (row.get("account_code") or "").strip() or None,
                    }
                )

            from app.features.crm.services.xero_api_client import XeroAPIClient
            from app.features.xero_sync.services.queue import enqueue_sync_quietly

            created = XeroAPIClient(self.db, org_id, expected_tenant_id=expected_tenant_id).create_invoice(
                contact_xero_id=contact_xero_id,
                invoice_date=invoice_date,
                due_date=due_date,
                line_items=line_items,
                request_token=request_token,
            )

            xero_invoice_id = str(getattr(created, "invoice_id", "") or "")
            event_entity_id = _safe_event_uuid(xero_invoice_id, fallback=org_id)
            event_payload = {
                "xero_invoice_id": xero_invoice_id,
                "invoice_number": getattr(created, "invoice_number", None),
                "status": getattr(created, "status", None),
                "invoice_date": created.date.isoformat() if getattr(created, "date", None) else None,
                "due_date": created.due_date.isoformat() if getattr(created, "due_date", None) else None,
                "total": float(getattr(created, "total", 0) or 0),
                "line_item_count": len(line_items),
                "contact_id": str(contact_id),
            }
            self._emit_event(
                org_id=org_id,
                event_type="crm_invoice.created",
                entity_type="crm_invoice",
                entity_id=event_entity_id,
                payload=event_payload,
            )
            # The Xero sync worker brings the new invoice (and its FIFO allocation) into biz-e; queued in the
            # same commit as the event, never run here (spec xero_sync: no request handler syncs).
            enqueue_sync_quietly(self.db, org_id, "incremental", triggered_by="crm_invoice_create")
            self.db.commit()

            return {
                "xero_invoice_id": xero_invoice_id,
                "invoice_number": getattr(created, "invoice_number", None),
                "status": getattr(created, "status", None),
                "date": created.date.isoformat() if getattr(created, "date", None) else None,
                "due_date": created.due_date.isoformat() if getattr(created, "due_date", None) else None,
                "total": float(getattr(created, "total", 0) or 0),
            }

    def get_invoice_pdf(self, invoice_id: UUID, org_id: UUID) -> tuple[bytes, str]:
        from app.features.crm.services.xero_api_client import XeroAPIClient

        inv = self.invoice_repo.get_by_id(invoice_id, org_id)
        if not inv:
            self._log_access_denied(org_id=org_id, ref_kind="invoice_id", ref_id=invoice_id)
            raise ValueError("Invoice not found")
        if inv.source == "bize":
            # The route draws a biz-e invoice's PDF itself (SALES-NX-PRINT) and never comes here with
            # one; Xero has never seen it, so never ask Xero.
            raise ValueError("This invoice was issued in biz-e and isn't in Xero.")
        if not inv.xero_invoice_id:
            raise ValueError("Invoice is missing Xero invoice id")
        status = (inv.status or "").strip().upper()
        if status == "DRAFT":
            raise ValueError(
                "Xero does not provide PDFs for draft invoices. Approve the invoice in Xero, then download."
            )
        if status and status not in {"AUTHORISED", "PAID", "SUBMITTED"}:
            raise ValueError(
                f"Invoice status '{status}' is not downloadable from Xero yet. "
                "Approve it in Xero or sync the latest status, then retry."
            )

        pdf_bytes = XeroAPIClient(self.db, org_id, expected_tenant_id=inv.xero_tenant_id).get_invoice_pdf(
            xero_invoice_id=inv.xero_invoice_id
        )
        filename_seed = (inv.invoice_number or str(inv.id)[:8] or "invoice").strip().replace("/", "-")
        return pdf_bytes, f"{filename_seed}.pdf"

    def get_invoice_view_url(self, invoice_id: UUID, org_id: UUID) -> str:
        from app.features.crm.services.xero_api_client import XeroAPIClient

        inv = self.invoice_repo.get_by_id(invoice_id, org_id)
        if not inv:
            self._log_access_denied(org_id=org_id, ref_kind="invoice_id", ref_id=invoice_id)
            raise ValueError("Invoice not found")
        if inv.source == "bize":
            # Issued in biz-e: its own print page (SALES-NX-PRINT). Xero has never seen it.
            return f"/crm/invoices/{inv.id}/print"
        if not inv.xero_invoice_id:
            raise ValueError("Invoice is missing Xero invoice id")
        status = (inv.status or "").strip().upper()
        if status == "DRAFT":
            return _xero_invoice_app_url(inv.xero_invoice_id, inv.invoice_type)

        try:
            return XeroAPIClient(self.db, org_id, expected_tenant_id=inv.xero_tenant_id).get_online_invoice_url(
                xero_invoice_id=inv.xero_invoice_id
            )
        except ValueError:
            # Some statuses/tenants do not expose OnlineInvoiceUrl; fallback to Xero app view.
            return _xero_invoice_app_url(inv.xero_invoice_id, inv.invoice_type)

    # ------------------------------------------------------------------
    # Notes
    # ------------------------------------------------------------------

    def create_note(self, org_id: UUID, contact_id: UUID, content: str, user_id: UUID | None) -> dict:
        if not self.contact_repo.get_by_id(contact_id, org_id):
            self._log_access_denied(org_id=org_id, ref_kind="contact_id", ref_id=contact_id)
            raise ValueError("Customer not found")
        note = self.note_repo.create(org_id, contact_id, content, user_id)
        self.db.flush()  # populate note.id (client-side default) before event emission
        self._emit_event(
            org_id=org_id,
            event_type="crm_note.created",
            entity_type="crm_note",
            entity_id=note.id,
            payload={
                "note_id": str(note.id),
                "contact_id": str(contact_id),
                "content_length": len(content),
            },
            actor_id=user_id,
        )
        self.db.commit()
        return _serialise_note(note)

    def update_note(self, note_id: UUID, org_id: UUID, content: str) -> dict | None:
        note = self.note_repo.get_by_id(note_id, org_id)
        if not note:
            self._log_access_denied(org_id=org_id, ref_kind="note_id", ref_id=note_id)
            return None
        before = {"content_length": len(note.content or "")}
        self.note_repo.update(note, content)
        after = {"content_length": len(note.content or "")}
        self._emit_event(
            org_id=org_id,
            event_type="crm_note.updated",
            entity_type="crm_note",
            entity_id=note.id,
            payload={
                "note_id": str(note.id),
                "contact_id": str(note.contact_id),
                "content_length": after["content_length"],
            },
            diff=_dict_diff(before, after),
        )
        self.db.commit()
        return _serialise_note(note)

    def delete_note(self, note_id: UUID, org_id: UUID) -> bool:
        note = self.note_repo.get_by_id(note_id, org_id)
        if not note:
            self._log_access_denied(org_id=org_id, ref_kind="note_id", ref_id=note_id)
            return False
        payload = {
            "note_id": str(note.id),
            "contact_id": str(note.contact_id),
            "content_length": len(note.content or ""),
        }
        self.note_repo.delete(note)
        self._emit_event(
            org_id=org_id,
            event_type="crm_note.deleted",
            entity_type="crm_note",
            entity_id=note.id,
            payload=payload,
        )
        self.db.commit()
        return True

    # ------------------------------------------------------------------
    # Tasks
    # ------------------------------------------------------------------

    def list_tasks(
        self, org_id: UUID, contact_id: UUID | None = None, status: str | None = None, assigned_to: UUID | None = None
    ) -> list[dict] | dict[str, list[dict]]:
        # Backward compatibility for older callsites/tests that pass filters as a dict:
        # list_tasks(org_id, {"status": "...", "contact_id": "...", "assigned_to": "..."})
        legacy_wrap = False
        if isinstance(contact_id, dict) and status is None and assigned_to is None:
            filters = contact_id
            legacy_wrap = True
            raw_contact = filters.get("contact_id")
            raw_status = filters.get("status")
            raw_assigned = filters.get("assigned_to")
            contact_id = UUID(raw_contact) if raw_contact else None
            status = raw_status or None
            assigned_to = UUID(raw_assigned) if raw_assigned else None

        tasks = self.task_repo.list_for_org(
            org_id, contact_id=contact_id, status=status, assigned_to_user_id=assigned_to
        )
        serialised = [_serialise_task(t, db=self.db) for t in tasks]
        if legacy_wrap:
            return {"tasks": serialised}
        return serialised

    def create_task(self, org_id: UUID, data: dict, user_id: UUID | None) -> dict:
        from datetime import date

        task_type = data.get("task_type", "general")
        if not isinstance(task_type, str) or task_type not in {"general", "call", "email"}:
            raise ValueError("Use the tasting task form for tasting details, or choose General, Call or Email")
        due_date_raw = data.get("due_date")
        due_date = None
        if due_date_raw:
            due_date = date.fromisoformat(due_date_raw) if isinstance(due_date_raw, str) else due_date_raw

        contact_raw = data.get("contact_id")
        if isinstance(contact_raw, str) and contact_raw.strip().lower() in {"", "null", "none"}:
            contact_raw = None
        contact_id = UUID(contact_raw) if contact_raw else None
        if contact_id and not self.contact_repo.get_by_id(contact_id, org_id):
            self._log_access_denied(org_id=org_id, ref_kind="contact_id", ref_id=contact_id)
            raise ValueError("Customer not found")
        assigned_raw = data.get("assigned_to_user_id")
        if isinstance(assigned_raw, str) and assigned_raw.strip().lower() in {"", "null", "none"}:
            assigned_raw = None
        task = self.task_repo.create(
            org_id=org_id,
            title=data["title"],
            contact_id=contact_id,
            description=data.get("description"),
            due_date=due_date,
            priority=data.get("priority", "medium"),
            task_type=task_type,
            assigned_to_user_id=_assignee(self.db, org_id, assigned_raw),
            created_by_user_id=user_id,
        )
        self.db.flush()  # populate task.id (client-side default) before event emission
        self._emit_event(
            org_id=org_id,
            event_type="crm_task.created",
            entity_type="crm_task",
            entity_id=task.id,
            payload={
                "task_id": str(task.id),
                "task_type": task.task_type,
                "title": task.title,
                "status": task.status,
                "priority": task.priority,
                "contact_id": str(task.contact_id) if task.contact_id else None,
                "assigned_to_user_id": str(task.assigned_to_user_id) if task.assigned_to_user_id else None,
            },
            actor_id=user_id,
        )
        self.db.commit()
        return _serialise_task(task, db=self.db)

    def update_task(self, task_id: UUID, org_id: UUID, data: dict) -> dict | None:
        task = self.task_repo.get_by_id(task_id, org_id, lock=True)
        if not task:
            self._log_access_denied(org_id=org_id, ref_kind="task_id", ref_id=task_id)
            return None
        self.task_repo.refuse_tasting(task)  # before a stale edit is told what the task holds now

        if "task_type" in data and (
            not isinstance(data["task_type"], str) or data["task_type"] not in {"general", "call", "email"}
        ):
            raise ValueError("A tasting type cannot be attached or removed through ordinary task editing")
        before = _task_event_snapshot(task)
        data = dict(data)
        refuse_stale_task_edit(
            self.db,
            org_id,
            {field: getattr(task, field) for field in TASK_FIELD_LABELS},
            data,
            data.pop("seen", None),
        )
        allowed = {
            "title",
            "description",
            "due_date",
            "status",
            "priority",
            "assigned_to_user_id",
            "contact_id",
            "task_type",
            "board_lane_id",
        }
        updates = {k: v for k, v in data.items() if k in allowed}

        if "due_date" in updates and isinstance(updates["due_date"], str):
            from datetime import date

            updates["due_date"] = date.fromisoformat(updates["due_date"])

        if "assigned_to_user_id" in updates:
            raw_assigned = updates["assigned_to_user_id"]
            if isinstance(raw_assigned, str) and raw_assigned.strip().lower() in {"", "null", "none"}:
                raw_assigned = None
            updates["assigned_to_user_id"] = _assignee(self.db, org_id, raw_assigned)
        if "contact_id" in updates:
            raw_contact = updates["contact_id"]
            if isinstance(raw_contact, str) and raw_contact.strip().lower() in {"", "null", "none"}:
                raw_contact = None
            if raw_contact:
                updates["contact_id"] = UUID(raw_contact)
                if not self.contact_repo.get_by_id(updates["contact_id"], org_id):
                    self._log_access_denied(org_id=org_id, ref_kind="contact_id", ref_id=updates["contact_id"])
                    raise ValueError("Customer not found")
            else:
                updates["contact_id"] = None

        if "board_lane_id" in updates:
            updates["board_lane_id"] = board_lane(self.db, org_id, "crm", updates["board_lane_id"])

        self.task_repo.update(task, **updates)
        after = _task_event_snapshot(task)
        if after != before or "board_lane_id" not in updates:  # arranging the board is not a change to the task
            self._emit_event(
                org_id=org_id,
                event_type="crm_task.updated",
                entity_type="crm_task",
                entity_id=task.id,
                payload=after,
                diff=_dict_diff(before, after),
            )
        self.db.commit()
        return _serialise_task(task, db=self.db)

    def delete_task(self, task_id: UUID, org_id: UUID) -> bool:
        task = self.task_repo.get_by_id(task_id, org_id)
        if not task:
            self._log_access_denied(org_id=org_id, ref_kind="task_id", ref_id=task_id)
            return False
        payload = _task_event_snapshot(task)
        self.task_repo.delete(task)
        self._emit_event(
            org_id=org_id,
            event_type="crm_task.deleted",
            entity_type="crm_task",
            entity_id=task.id,
            payload=payload,
        )
        self.db.commit()
        return True

    # ------------------------------------------------------------------
    # Analytics
    # ------------------------------------------------------------------

    def monthly_sales(self, org_id: UUID, months: int = 12) -> list[dict]:
        from app.features.crm.services.sales_trend import sales_monthly_trend

        return sales_monthly_trend(self.db, org_id, months=months, current_month=sales_today().strftime("%Y-%m"))

    def daily_sales_for_period(self, org_id: UUID, start_date: date, end_date: date) -> list[dict]:
        today = sales_today()
        if start_date == today.replace(day=1) and end_date == today + timedelta(days=1):
            # Home's month-to-date window: part of the figures get_dashboard_overview just read.
            from app.features.crm.services.home_sales import home_sales_figures

            return home_sales_figures.for_request(self.db, org_id, today=today)["daily_mtd"]
        return self.invoice_repo.daily_sales_totals_for_period(org_id, start_date, end_date)

    def customer_breakdown(self, org_id: UUID, top_n: int = 20) -> list[dict]:
        return self.invoice_repo.customer_sales_breakdown(org_id, top_n=top_n)

    def product_sales_by_store(self, org_id: UUID, start_date: date, end_date: date) -> dict:
        """Sales line quantities in mapped stock units, grouped both ways.

        Unmapped Xero lines cannot safely be mixed into bottle/unit rankings: a
        quantity of one may be a case. Keep their value visible for reconciliation.
        """
        config = self.traceability_repo.get_for_org(org_id)
        strict = True if config is None else bool(config.strict_mapping)
        mappings = self.mapping_repo.list_for_org(org_id)
        rows = self.invoice_repo.customer_product_breakdown(
            org_id, limit=None, start_date=start_date, end_date=end_date
        )
        identities = mapped_products(self.db, org_id, mappings)
        customers: dict[str, dict] = {}
        products: dict[str, dict] = {}
        unmapped_revenue = Decimal("0")
        unmapped_rows: list[dict] = []
        for row in rows:
            mapping = SalesTraceabilityService._find_mapping(
                SimpleNamespace(
                    description=row["description"],
                    item_code=row["item_code"],
                    product_mapping_id=row.get("product_mapping_id"),
                    source=row.get("source"),
                ),
                mappings,
                strict,
            )
            if mapping is None:
                unmapped_revenue += Decimal(str(row["total_revenue"]))
                unmapped_rows.append(
                    {
                        "contact_id": row["contact_id"],
                        "contact_name": row["contact_name"],
                        "item_code": row["item_code"],
                        "description": row["description"],
                        "xero_quantity": row["total_qty"],
                        "line_revenue": row["total_revenue"],
                    }
                )
                continue
            quantity = stock_units(row, mapping)
            revenue = Decimal(str(row["total_revenue"]))
            customer_id = row["contact_id"]
            # By identity (wb NAMEID-MARGINS): the mapping's workflow output, never its name.
            identity = identities[mapping.id]
            product_key = identity["key"]
            customer = customers.setdefault(
                customer_id,
                {
                    "contact_id": customer_id,
                    "contact_name": row["contact_name"],
                    "total_units": Decimal("0"),
                    "line_revenue": Decimal("0"),
                    "products": {},
                },
            )
            product = products.setdefault(
                product_key,
                {
                    "product_name": identity["label"],
                    "source_output_id": identity["source_output_id"],
                    "product_mapping_id": identity["product_mapping_id"],
                    "needs_output": identity["needs_output"],
                    "total_units": Decimal("0"),
                    "line_revenue": Decimal("0"),
                    "customers": {},
                },
            )
            customer["total_units"] += quantity
            customer["line_revenue"] += revenue
            product["total_units"] += quantity
            product["line_revenue"] += revenue
            customer_product = customer["products"].setdefault(
                product_key,
                {
                    "product_name": identity["label"],
                    "source_output_id": identity["source_output_id"],
                    "product_mapping_id": identity["product_mapping_id"],
                    "needs_output": identity["needs_output"],
                    "units": Decimal("0"),
                    "line_revenue": Decimal("0"),
                },
            )
            product_customer = product["customers"].setdefault(
                customer_id,
                {
                    "contact_id": customer_id,
                    "contact_name": row["contact_name"],
                    "units": Decimal("0"),
                    "line_revenue": Decimal("0"),
                },
            )
            for entry in (customer_product, product_customer):
                entry["units"] += quantity
                entry["line_revenue"] += revenue

        def serialise(entry: dict) -> dict:
            result = {
                key: float(value) if isinstance(value, Decimal) else value
                for key, value in entry.items()
                if key not in {"products", "customers"}
            }
            for child_key in ("products", "customers"):
                if child_key in entry:
                    result[child_key] = sorted(
                        (serialise(child) for child in entry[child_key].values()),
                        key=lambda child: (
                            -child["units"],
                            child.get("product_name", child.get("contact_name", "")).casefold(),
                        ),
                    )
            return result

        return {
            "customers": sorted(
                (serialise(row) for row in customers.values()),
                key=lambda row: (-row["total_units"], row["contact_name"].casefold()),
            ),
            "products": sorted(
                (serialise(row) for row in products.values()),
                key=lambda row: (-row["total_units"], row["product_name"].casefold()),
            ),
            "unmapped_xero_items": len(unmapped_rows),
            "unmapped_line_revenue": float(unmapped_revenue),
            # Line revenue is ex GST in the base currency (X1); what it couldn't add is counted here.
            "revenue": self.invoice_repo.revenue_basis(org_id, start_date, end_date),
            "unmapped": sorted(
                unmapped_rows, key=lambda row: (row["contact_name"].casefold(), (row["description"] or "").casefold())
            ),
        }

    def rankings(
        self,
        org_id: UUID,
        *,
        entity: str,
        direction: str,
        limit: int,
        start_date=None,
        end_date=None,
    ) -> list[dict]:
        descending = direction != "bottom"
        if entity == "customers_by_product":
            rows = self.invoice_repo.customer_product_breakdown(
                org_id, limit=None, start_date=start_date, end_date=end_date, include_invoice_ids=True
            )
            products, unmapped = self._rank_product_rows(org_id, rows, by_contact=True)
            ranked = self._rank_product_totals(products + unmapped, descending)[:limit]
            return label_outputs(self.db, org_id, ranked, "description")
        if entity == "products":
            products, _, _ = self._top_mapped_products(
                org_id,
                limit=limit,
                start_date=start_date,
                end_date=end_date,
                descending=descending,
            )
            return label_outputs(self.db, org_id, products, "description")
        return self.invoice_repo.customer_sales_breakdown(
            org_id,
            top_n=limit,
            start_date=start_date,
            end_date=end_date,
            descending=descending,
        )

    def churn_risk(self, org_id: UUID) -> list[dict]:
        return self.invoice_repo.churn_risk_data(org_id)

    def customer_contact(self, org_id: UUID) -> dict:
        """Each customer's last contact (latest sale or task), longest-silent first, with a summary."""
        contacts = self.contact_repo.list_customers_for_org(org_id)
        last_contact = self.contact_repo.last_contact_for_org(org_id)
        customers = [
            {"contact_id": str(c.id), "contact_name": c.name, **_serialise_last_contact(last_contact.get(c.id))}
            for c in contacts
        ]
        # Never contacted first, then the longest gap; names break ties.
        customers.sort(
            key=lambda row: (
                row["days_since_contact"] is not None,
                -(row["days_since_contact"] or 0),
                row["contact_name"].casefold(),
            )
        )
        days = [row["days_since_contact"] for row in customers]
        return {
            "customers": customers,
            "recent_days": RECENT_CONTACT_DAYS,
            "stale_days": STALE_CONTACT_DAYS,
            "summary": {
                "total": len(customers),
                "recent": sum(1 for d in days if d is not None and d <= RECENT_CONTACT_DAYS),
                "cooling": sum(1 for d in days if d is not None and RECENT_CONTACT_DAYS < d <= STALE_CONTACT_DAYS),
                "stale": sum(1 for d in days if d is not None and d > STALE_CONTACT_DAYS),
                "never": sum(1 for d in days if d is None),
            },
            "contact_completeness": self.contact_repo.contact_completeness_for_org(org_id),
        }

    def _top_mapped_products(
        self,
        org_id: UUID,
        *,
        limit: int | None,
        start_date: date | None = None,
        end_date: date | None = None,
        descending: bool = True,
        rules: tuple | None = None,
    ) -> tuple[list[dict], list[dict], int]:
        """Mapped products ranked by revenue, one per workflow output (wb NAMEID-MARGINS).

        Reads no workflows or stock (the Sales overview caches it): each product is labelled by its
        mapping's name, and callers relabel it live with ``product_identity.label_outputs``.
        ``rules``: ``_mapping_rules(org_id)`` when the caller already has it."""
        raw_rows = self.invoice_repo.top_products(org_id, limit=None, start_date=start_date, end_date=end_date)
        products, unmapped = self._rank_product_rows(org_id, raw_rows, rules=rules)
        ranked = self._rank_product_totals(products, descending)
        unmapped.sort(key=lambda item: item["total_revenue"], reverse=True)
        return ranked[:limit], unmapped[:20], len(unmapped)

    def _mapping_rules(self, org_id: UUID) -> tuple[bool, list]:
        """``(strict, active mappings)``: how Xero lines are matched to products."""
        config = self.traceability_repo.get_for_org(org_id)
        strict = True if config is None else bool(config.strict_mapping)
        return strict, self.mapping_repo.list_for_org(org_id)

    def _rank_product_rows(
        self, org_id: UUID, raw_rows: list[dict], *, by_contact: bool = False, rules: tuple | None = None
    ):
        strict, mappings = rules if rules is not None else self._mapping_rules(org_id)
        identities = mapping_products(mappings)
        products: dict[tuple[str | None, str], dict] = {}
        unmapped: list[dict] = []
        for row in raw_rows:
            match = SalesTraceabilityService._find_mapping(
                SimpleNamespace(
                    description=row["description"],
                    item_code=row["item_code"],
                    product_mapping_id=row.get("product_mapping_id"),
                    source=row.get("source"),
                ),
                mappings,
                strict,
            )
            entry = {
                "item_code": row["item_code"],
                "description": row["description"],
                "total_qty": row["total_qty"],
                "total_revenue": row["total_revenue"],
                "invoiced_inc_gst": row.get("invoiced_inc_gst", 0.0),
            }
            contact = {}
            if by_contact:
                contact = {"contact_id": row["contact_id"], "contact_name": row["contact_name"]}
            if match is None:
                if by_contact:
                    entry.update(contact, invoice_count=row.get("invoice_count", 0))
                unmapped.append(entry)
                continue

            # By identity (wb NAMEID-MARGINS): the mapping's workflow output, never its name.
            identity = identities[match.id]
            product = products.setdefault(
                (contact.get("contact_id"), identity["key"]),
                {
                    **contact,
                    "description": identity["label"],
                    "source_output_id": identity["source_output_id"],
                    "product_mapping_id": identity["product_mapping_id"],
                    "needs_output": identity["needs_output"],
                    "item_code": None,
                    "total_qty": Decimal("0"),
                    "total_revenue": Decimal("0"),
                    "invoiced_inc_gst": Decimal("0"),
                    "xero_items": [],
                    "_codes": set(),
                    "_invoices": set(),
                },
            )
            # A Xero line can represent a case while the mapped product is counted
            # in bottles. Keep grouped quantities in the product's stock units.
            product["total_qty"] += stock_units(row, match)
            product["total_revenue"] += Decimal(str(row["total_revenue"]))
            product["invoiced_inc_gst"] += Decimal(str(row.get("invoiced_inc_gst") or 0))
            product["xero_items"].append(entry)
            if by_contact:
                product["_invoices"].update(row.get("invoice_ids", ()))
            if row["item_code"]:
                product["_codes"].add(row["item_code"])

        for product in products.values():
            invoice_ids = product.pop("_invoices")
            if by_contact:
                product["invoice_count"] = len(invoice_ids)
            product["item_code"] = ", ".join(sorted(product.pop("_codes"), key=str.casefold)) or None
            product["total_qty"] = float(product["total_qty"])
            product["total_revenue"] = float(product["total_revenue"])
            product["invoiced_inc_gst"] = float(product["invoiced_inc_gst"])
            product["xero_items"].sort(
                key=lambda item: ((item["item_code"] or "").casefold(), (item["description"] or "").casefold())
            )
        return list(products.values()), unmapped

    @staticmethod
    def _rank_product_totals(products: list[dict], descending: bool) -> list[dict]:
        return sorted(
            products,
            key=lambda item: (item["total_revenue"], (item["description"] or "").casefold()),
            reverse=descending,
        )

    def _top_customers_by_product(self, org_id: UUID, *, limit: int, rules: tuple | None = None) -> list[dict]:
        rows = self.invoice_repo.customer_product_breakdown(org_id, limit=None)
        products, unmapped = self._rank_product_rows(org_id, rows, by_contact=True, rules=rules)
        winners: dict[tuple, dict] = {}
        for row in self._rank_product_totals(products + unmapped, True):
            output_id = row.get("source_output_id")
            mapping_id = row.get("product_mapping_id")
            key = (output_id, mapping_id) if output_id or mapping_id else (row["item_code"], row["description"])
            winners.setdefault(
                key,
                {
                    "item_code": row["item_code"],
                    "description": row["description"],
                    "source_output_id": output_id,
                    "product_mapping_id": mapping_id,
                    "needs_output": row.get("needs_output", False),
                    "top_customer_id": row["contact_id"],
                    "top_customer_name": row["contact_name"],
                    "top_customer_revenue": row["total_revenue"],
                    "total_qty": row["total_qty"],
                },
            )
        return list(winners.values())[:limit]

    def get_dashboard_overview(self, org_id: UUID) -> dict:
        """Home's live sales totals and open tasks, without Sales' analysis tables.

        No product rankings, customer breakdowns, contact enrichment or archived tasks
        belong on the initial Home request. Keep the full overview for Sales itself.

        The Xero figures read through be-cache (``home_sales_figures``, spec
        .agents/specs/be-cache.md); the caller has already checked ``sales.view``. Open tasks
        stay live.
        """
        from app.features.crm.services.home_sales import home_sales_figures

        figures = home_sales_figures.for_request(self.db, org_id, today=sales_today())
        # Ex GST in the base currency (X1); a float here because Home does arithmetic on it.
        current = float(figures["current_month_revenue"] or 0)
        previous = float(figures["previous_month_revenue"] or 0)
        return {
            "current_month_revenue": current,
            "outstanding_receivables": figures["outstanding_receivables"],
            "revenue_vs_last_month_pct": round(((current - previous) / previous) * 100, 1) if previous else None,
            "open_tasks": self.task_repo.dashboard_open_tasks(org_id),
        }

    def get_overview(self, org_id: UUID) -> dict:
        from datetime import timedelta

        from app.features.crm.services.sales_overview import sales_overview_analytics

        today = sales_today()
        trace_cfg = self.traceability_repo.get_for_org(org_id)
        completed_archive_days = int(getattr(trace_cfg, "task_done_archive_days", 7) or 7)
        completed_archive_days = min(90, max(1, completed_archive_days))
        # The Xero-derived analytics read through be-cache (cache audit 2026-11, item 3); tasks stay live.
        analytics = sales_overview_analytics(self.db, org_id, today=today)
        outstanding = analytics["outstanding"]

        tasks = self.task_repo.list_for_org(org_id)
        completed_cutoff = today - timedelta(days=completed_archive_days)
        open_tasks = [task for task in tasks if task.status in ("pending", "in_progress")]
        overview_tasks = [
            task
            for task in tasks
            if task.status in ("pending", "in_progress")
            or (
                task.status == "completed"
                and task.completed_at
                and task.completed_at.astimezone(SALES_TZ).date() >= completed_cutoff
            )
            or task.status == "cancelled"
        ]
        tasks_by_status = {
            "pending": sum(1 for task in tasks if task.status == "pending"),
            "in_progress": sum(1 for task in tasks if task.status == "in_progress"),
            "completed": sum(1 for task in tasks if task.status == "completed"),
            "cancelled": sum(1 for task in tasks if task.status == "cancelled"),
        }

        # Ex GST in the base currency (X1); floats because Home and the dashboard do arithmetic on them.
        current_total = float(analytics["current_month_revenue"] or 0)
        previous_total = float(analytics["previous_month_revenue"] or 0)
        revenue_vs_last_month_pct = None
        if previous_total:
            revenue_vs_last_month_pct = round(((current_total - previous_total) / previous_total) * 100, 1)

        top_products = analytics["top_products"]
        labelled_products = label_outputs(
            self.db, org_id, top_products + analytics["top_customers_by_product"], "description"
        )
        return {
            "current_month_revenue": current_total,
            "current_month_invoice_count": analytics["current_month_invoice_count"],
            "outstanding_receivables": outstanding["total"],
            "outstanding_invoice_count": outstanding["invoice_count"],
            "revenue_vs_last_month_pct": revenue_vs_last_month_pct,
            # Cached by output id; labelled live, so a renamed workflow output shows its new name.
            "top_products": labelled_products[: len(top_products)],
            "unmapped_products": analytics["unmapped_products"],
            "unmapped_products_count": analytics["unmapped_products_count"],
            "product_sales_summary": analytics["product_sales_summary"],
            "ranking_revenue": analytics["ranking_revenue"],
            "top_customers": analytics["top_customers"],
            "authorised_customer_count": analytics["authorised_customer_count"],
            "contact_completeness": analytics["contact_completeness"],
            "top_customers_by_product": labelled_products[len(top_products) :],
            "monthly_trend": analytics["monthly_trend"],
            "open_tasks": [_serialise_task(task, db=self.db) for task in open_tasks],
            "overview_tasks": [_serialise_task(task, db=self.db) for task in overview_tasks],
            "tasks_by_status": tasks_by_status,
        }

    # ------------------------------------------------------------------
    # Product mappings
    # ------------------------------------------------------------------

    def list_mappings(self, org_id: UUID) -> list[dict]:
        products = self.list_final_products(org_id)
        valid_source_output_ids = {row["source_output_id"] for row in products if row.get("source_output_id")}
        valid_names = {(row["name"] or "").strip().lower() for row in products if row.get("name")}
        item_codes = self._item_codes_by_mapping(org_id)
        return [
            {
                **_serialise_mapping(
                    m, valid_source_output_ids=valid_source_output_ids, valid_product_names=valid_names
                ),
                "invoice_item_codes": item_codes.get(m.id, []),
            }
            for m in self.mapping_repo.list_for_org(org_id, active_only=False)
        ]

    def _item_codes_by_mapping(self, org_id: UUID) -> dict[UUID, list[str]]:
        """The current invoice items whose product each mapping is: turning one off stops them selling."""
        from app.features.crm.models.sales_invoice_item import SalesInvoiceItem

        rows = (
            self.db.query(SalesInvoiceItem.product_mapping_id, SalesInvoiceItem.code)
            .filter(
                SalesInvoiceItem.org_id == org_id,
                SalesInvoiceItem.product_mapping_id.isnot(None),
                SalesInvoiceItem.archived_at.is_(None),
            )
            .order_by(func.lower(SalesInvoiceItem.code))
            .all()
        )
        codes: dict[UUID, list[str]] = {}
        for mapping_id, code in rows:
            codes.setdefault(mapping_id, []).append(code)
        return codes

    def mapping_suggestions(self, org_id: UUID) -> list[dict]:
        """Unmatched Xero codes that are also an invoice item's code, with the product that item is."""
        strict, _mappings = self._mapping_rules(org_id)
        go_live = SalesTraceabilityService(self.db)._go_live_date(org_id)
        return suggestions(self.db, org_id, strict=strict, go_live=go_live)

    def list_final_products(self, org_id: UUID) -> list[dict]:
        from app.core.db.repositories.inventory_repo import producer_stock_predicate

        rows = (
            self.db.query(InventoryItem)
            .filter(
                InventoryItem.org_id == org_id,
                InventoryItem.inventory_type == InventoryType.FINAL_PRODUCT.value,
                producer_stock_predicate(),
            )
            .order_by(InventoryItem.updated_at.desc().nulls_last(), InventoryItem.created_at.desc().nulls_last())
            .all()
        )
        options: list[dict] = []
        seen: set[tuple[str, str]] = set()
        for item in rows:
            source_output_id = str(item.source_output_id) if item.source_output_id else ""
            name = (item.name or "").strip()
            if not name:
                continue
            key = (source_output_id, name.lower())
            if key in seen:
                continue
            seen.add(key)
            options.append(
                {
                    "inventory_item_id": str(item.id),
                    "name": name,
                    "source_output_id": source_output_id or None,
                    "source_step_name": item.source_step_name,
                }
            )
        return options

    def _require_known_source_outputs(self, org_id: UUID, output_ids: set[UUID]) -> None:
        """Refuse a ``biz_e_source_output_id`` that is not one of this organisation's product outputs.

        It is ``steps.outputs[].id`` inside JSONB with no foreign key, so nothing in the schema
        stops a mapping naming another tenant's output, or one that exists nowhere (security audit
        F2). An output is the organisation's own if one of its workflow steps declares it, or stock
        it holds carries it: the Configuration picker lists the latter, and stock outlives edits to
        the recipe that made it.
        """
        if not output_ids:
            return
        held = {
            output_id
            for (output_id,) in self.db.query(InventoryItem.source_output_id).filter(
                InventoryItem.org_id == org_id, InventoryItem.source_output_id.in_(output_ids)
            )
        }
        unverified = output_ids - held
        if not unverified:
            return
        declared = {
            str(output.get("id"))
            for (outputs,) in self.db.query(Step.outputs).filter(
                Step.org_id == org_id,
                or_(*(Step.outputs.contains([{"id": str(output_id)}]) for output_id in unverified)),
            )
            for output in outputs or []
            if isinstance(output, dict)
        }
        for output_id in sorted(unverified, key=str):
            if str(output_id) not in declared:
                self._log_access_denied(org_id=org_id, ref_kind="biz_e_source_output_id", ref_id=output_id)
                raise ValueError("biz_e_source_output_id is not a product output in this organisation")

    def create_mapping(self, org_id: UUID, data: dict, user_id: UUID | None) -> dict:
        return self.create_mappings(org_id, [data], user_id)[0]

    def create_mappings(self, org_id: UUID, mappings_data: list[dict], user_id: UUID | None) -> list[dict]:
        """Create a reviewed set of product mappings in one transaction."""
        from app.features.crm.models.product_mapping import ProductMapping

        if not isinstance(mappings_data, list) or not mappings_data:
            raise ValueError("At least one mapping is required")
        if len(mappings_data) > 50:
            raise ValueError("A maximum of 50 mappings may be saved at once")

        prepared = [_prepare_mapping_data(data) for data in mappings_data]
        lock_mappings(self.db, org_id)
        self._require_known_source_outputs(
            org_id, {data["biz_e_source_output_id"] for data in prepared if data["biz_e_source_output_id"]}
        )
        keys = {
            (data["biz_e_product_name"].casefold(), data["xero_description_pattern"].casefold()) for data in prepared
        }
        if len(keys) != len(prepared):
            raise ValueError("The review list contains duplicate mappings")

        existing = self.db.query(ProductMapping).filter(ProductMapping.org_id == org_id).all()
        existing_keys = {
            (mapping.biz_e_product_name.casefold(), mapping.xero_description_pattern.casefold()) for mapping in existing
        }
        if keys & existing_keys:
            raise ValueError("This mapping already exists")

        mappings = [
            self.mapping_repo.create(
                org_id=org_id,
                biz_e_source_output_id=data["biz_e_source_output_id"],
                biz_e_product_name=data["biz_e_product_name"],
                xero_description_pattern=data["xero_description_pattern"],
                match_type=data["match_type"],
                notes=data["notes"],
                created_by_user_id=user_id,
                units_per_line=data["units_per_line"],
            )
            for data in prepared
        ]
        self.db.flush()
        for mapping in mappings:
            refuse_clash(mapping, [*existing, *mappings])
        for mapping in mappings:
            self._emit_event(
                org_id=org_id,
                event_type="crm_product_mapping.created",
                entity_type="crm_product_mapping",
                entity_id=mapping.id,
                payload=_mapping_event_snapshot(mapping),
                actor_id=user_id,
            )
        self.db.commit()
        return [_serialise_mapping(mapping) for mapping in mappings]

    def update_mapping(self, mapping_id: UUID, org_id: UUID, data: dict) -> dict | None:
        lock_mappings(self.db, org_id)
        m = self.mapping_repo.get_by_id(mapping_id, org_id)
        if not m:
            self._log_access_denied(org_id=org_id, ref_kind="product_mapping_id", ref_id=mapping_id)
            return None
        others = [o for o in self.mapping_repo.list_for_org(org_id) if o.id != m.id]
        clashing_before = {o.id for o in clashes_with(m, others)}
        before = _mapping_event_snapshot(m)
        allowed = {
            "biz_e_source_output_id",
            "biz_e_product_name",
            "xero_description_pattern",
            "match_type",
            "notes",
            "is_active",
            "units_per_line",
        }
        updates = {k: v for k, v in data.items() if k in allowed}
        if "units_per_line" in updates:
            updates["units_per_line"] = _parse_units_per_line(updates["units_per_line"])
        if "biz_e_source_output_id" in updates:
            updates["biz_e_source_output_id"] = _parse_source_output_id(updates["biz_e_source_output_id"])
            # Only a changed id is looked up: resending the current one (whose recipe and stock may
            # since be gone) must not block an unrelated edit.
            if updates["biz_e_source_output_id"] and updates["biz_e_source_output_id"] != m.biz_e_source_output_id:
                self._require_known_source_outputs(org_id, {updates["biz_e_source_output_id"]})
        self.mapping_repo.update(m, **updates)
        # A clash that was already there doesn't stop an edit; one this edit would make does.
        refuse_clash(m, [o for o in others if o.id not in clashing_before])
        after = _mapping_event_snapshot(m)
        self._emit_event(
            org_id=org_id,
            event_type="crm_product_mapping.updated",
            entity_type="crm_product_mapping",
            entity_id=m.id,
            payload=after,
            diff=_dict_diff(before, after),
        )
        self.db.commit()
        return _serialise_mapping(m)

    def delete_mapping(self, mapping_id: UUID, org_id: UUID) -> bool:
        m = self.mapping_repo.get_by_id(mapping_id, org_id)
        if not m:
            self._log_access_denied(org_id=org_id, ref_kind="product_mapping_id", ref_id=mapping_id)
            return False
        from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem

        on_invoice = (
            self.db.query(XeroInvoiceLineItem.id)
            .filter(XeroInvoiceLineItem.org_id == org_id, XeroInvoiceLineItem.product_mapping_id == m.id)
            .first()
        )
        if on_invoice is None:
            from app.features.crm.models.sales_invoice_item import SalesInvoiceItem

            on_invoice = (
                self.db.query(SalesInvoiceItem.id)
                .filter(SalesInvoiceItem.org_id == org_id, SalesInvoiceItem.product_mapping_id == m.id)
                .first()
            )
        if on_invoice is not None:
            raise MappingInUseError()
        payload = _mapping_event_snapshot(m)
        self.mapping_repo.delete(m)
        self._emit_event(
            org_id=org_id,
            event_type="crm_product_mapping.deleted",
            entity_type="crm_product_mapping",
            entity_id=m.id,
            payload=payload,
        )
        self.db.commit()
        return True


# ------------------------------------------------------------------
# Serialisers
# ------------------------------------------------------------------


def _assignee(db: Session, org_id: UUID, raw) -> UUID | None:
    """The task's assignee: an active user of this organisation, as core tasks require."""
    from app.core.backend.tasks import _parse_optional_user

    return _parse_optional_user(db, org_id, raw)


def _safe_event_uuid(raw: str | None, *, fallback: UUID) -> UUID:
    if raw:
        try:
            return UUID(raw)
        except ValueError:
            return fallback
    return fallback


def _dict_diff(before: dict[str, Any], after: dict[str, Any]) -> dict[str, dict[str, Any]] | None:
    diff: dict[str, dict[str, Any]] = {}
    for key in sorted(set(before) | set(after)):
        if before.get(key) != after.get(key):
            diff[key] = {"before": before.get(key), "after": after.get(key)}
    return diff or None


def _task_event_snapshot(task) -> dict[str, Any]:
    return {
        "task_id": str(task.id),
        "task_type": task.task_type,
        "title": task.title,
        "status": task.status,
        "priority": task.priority,
        "contact_id": str(task.contact_id) if task.contact_id else None,
        "assigned_to_user_id": str(task.assigned_to_user_id) if task.assigned_to_user_id else None,
        "due_date": task.due_date.isoformat() if task.due_date else None,
        "description_length": len(task.description or ""),
    }


def _mapping_event_snapshot(mapping) -> dict[str, Any]:
    return {
        "mapping_id": str(mapping.id),
        "biz_e_source_output_id": str(mapping.biz_e_source_output_id) if mapping.biz_e_source_output_id else None,
        "biz_e_product_name": mapping.biz_e_product_name,
        "xero_description_pattern": mapping.xero_description_pattern,
        "match_type": mapping.match_type,
        "is_active": bool(mapping.is_active),
        "notes_length": len(mapping.notes or ""),
        "units_per_line": int(getattr(mapping, "units_per_line", None) or 1),
    }


def _parse_units_per_line(value) -> int:
    """Pack size: stock units one invoice-line quantity takes (6 for "Case of 6")."""
    if value in (None, ""):
        return 1
    try:
        units = int(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError("Pack size must be a whole number of units, e.g. 6 for a case of 6") from None
    if units < 1 or units > 1000:
        raise ValueError("Pack size must be between 1 and 1000")
    return units


def _parse_source_output_id(value: Any) -> UUID | None:
    try:
        return UUID(str(value)) if value else None
    except (TypeError, ValueError) as exc:
        raise ValueError("biz_e_source_output_id must be a valid UUID") from exc


def _prepare_mapping_data(data: dict) -> dict:
    if not isinstance(data, dict):
        raise ValueError("Each mapping must be an object")
    biz_name = str(data.get("biz_e_product_name") or "").strip()
    xero_pattern = str(data.get("xero_description_pattern") or "").strip()
    if not biz_name or not xero_pattern:
        raise ValueError("biz_e_product_name and xero_description_pattern are required")
    if len(biz_name) > 500 or len(xero_pattern) > 500:
        raise ValueError("Product names and Xero match phrases must be 500 characters or fewer")

    match_type = str(data.get("match_type") or "exact").strip().lower()
    if match_type not in {"exact", "contains", "alias"}:
        raise ValueError("match_type must be exact, contains, or alias")

    source_output_id = _parse_source_output_id(data.get("biz_e_source_output_id"))
    notes = data.get("notes")
    return {
        "units_per_line": _parse_units_per_line(data.get("units_per_line", 1)),
        "biz_e_product_name": biz_name,
        "biz_e_source_output_id": source_output_id,
        "xero_description_pattern": xero_pattern,
        "match_type": match_type,
        "notes": str(notes).strip() if notes else None,
    }


# Contact within this many days is "recent"; beyond the second, a customer has gone quiet.
RECENT_CONTACT_DAYS = 30
STALE_CONTACT_DAYS = 90


def _serialise_last_contact(entry: dict | None) -> dict:
    if not entry:
        return {"last_contact_date": None, "last_contact_source": None, "days_since_contact": None}
    return {
        "last_contact_date": entry["date"].isoformat(),
        "last_contact_source": entry["source"],
        "days_since_contact": (sales_today() - entry["date"]).days,
    }


def _serialise_contact(c) -> dict:
    return {
        "id": str(c.id),
        "xero_contact_id": c.xero_contact_id,
        "name": c.name,
        "first_name": c.first_name,
        "last_name": c.last_name,
        "email_address": c.email_address,
        "phone_number": c.phone_number,
        "addresses": c.addresses,
        "payment_terms": c.payment_terms,
        "tax_number": c.tax_number,
        "account_number": c.account_number,
        "contact_status": c.contact_status,
        "is_customer": c.is_customer,
        "is_supplier": c.is_supplier,
        "last_synced_at": c.last_synced_at.isoformat() if c.last_synced_at else None,
        "xero_updated_at": c.xero_updated_at.isoformat() if c.xero_updated_at else None,
        "source": getattr(c, "source", None) or "xero",
        "in_xero": bool(c.xero_contact_id),
        "xero_push_status": getattr(c, "xero_push_status", None),
    }


def _serialise_invoice(inv, with_line_items: bool = False, db=None) -> dict:
    result = {
        "id": str(inv.id),
        "xero_invoice_id": inv.xero_invoice_id,
        "invoice_number": inv.invoice_number,
        "reference": inv.reference,
        "status": inv.status,
        "invoice_type": inv.invoice_type,
        "total": float(inv.total) if inv.total is not None else None,
        "sub_total": float(inv.sub_total) if inv.sub_total is not None else None,
        "total_tax": float(inv.total_tax) if inv.total_tax is not None else None,
        "amount_due": float(inv.amount_due) if inv.amount_due is not None else None,
        "amount_paid": float(inv.amount_paid) if inv.amount_paid is not None else None,
        "currency_code": inv.currency_code,
        "date": inv.date.isoformat() if inv.date else None,
        "due_date": inv.due_date.isoformat() if inv.due_date else None,
        "fully_paid_on_date": inv.fully_paid_on_date.isoformat() if inv.fully_paid_on_date else None,
        "contact_id": str(inv.contact_id) if inv.contact_id else None,
        "last_synced_at": inv.last_synced_at.isoformat() if inv.last_synced_at else None,
        # "xero" or "bize" (spec sales_without_xero): a biz-e invoice is never in Xero.
        "source": getattr(inv, "source", None) or "xero",
        # "pending" or "duplicate" while biz-e has the same sale and this one counts for nothing.
        "overlap": getattr(inv, "overlap", None),
        "authorised_at": inv.authorised_at.isoformat() if getattr(inv, "authorised_at", None) else None,
        "voided_at": inv.voided_at.isoformat() if getattr(inv, "voided_at", None) else None,
        "paid_marked_at": inv.paid_marked_at.isoformat() if getattr(inv, "paid_marked_at", None) else None,
        # Always UTC: a page compares it as text, and a row just written and one read back can differ in zone.
        "updated_at": inv.updated_at.astimezone(UTC).isoformat() if getattr(inv, "updated_at", None) else None,
        # Kept when a biz-e invoice is approved: an edit of it charges GST by this, not by today's setting.
        "issuer_gst_registered": getattr(inv, "issuer_gst_registered", None),
    }
    if with_line_items and db:
        from app.features.crm.repositories.xero_invoice_repo import XeroInvoiceRepository

        line_items = XeroInvoiceRepository(db).get_line_items(inv.id, inv.org_id)
        result["line_items"] = [_serialise_line_item(li) for li in line_items]
    return result


def _serialise_line_item(li) -> dict:
    return {
        "id": str(li.id),
        "description": li.description,
        "item_code": li.item_code,
        "quantity": float(li.quantity) if li.quantity is not None else None,
        "unit_amount": float(li.unit_amount) if li.unit_amount is not None else None,
        "line_amount": float(li.line_amount) if li.line_amount is not None else None,
        "account_code": li.account_code,
        "tax_type": li.tax_type,
        "tax_amount": float(li.tax_amount) if li.tax_amount is not None else None,
        "product_mapping_id": str(li.product_mapping_id) if getattr(li, "product_mapping_id", None) else None,
        "invoice_item_id": str(li.invoice_item_id) if getattr(li, "invoice_item_id", None) else None,
        "discount_rate": float(li.discount_rate) if li.discount_rate is not None else None,
        "tracking": li.tracking,
    }


def _serialise_note(n) -> dict:
    return {
        "id": str(n.id),
        "contact_id": str(n.contact_id),
        "content": n.content,
        "created_by_user_id": str(n.created_by_user_id) if n.created_by_user_id else None,
        "created_at": n.created_at.isoformat() if n.created_at else None,
        "updated_at": n.updated_at.isoformat() if n.updated_at else None,
    }


def _serialise_task(t, db=None) -> dict:
    customer = None
    if db is not None and getattr(t, "contact_id", None):
        from app.features.crm.models.xero_contact import XeroContact

        customer = db.query(XeroContact).filter(XeroContact.id == t.contact_id, XeroContact.org_id == t.org_id).first()
    return {
        "id": str(t.id),
        "contact_id": str(t.contact_id) if t.contact_id else None,
        "contact_name": customer.name if customer else None,
        "contact_email": customer.email_address if customer else None,
        "task_type": t.task_type or "general",
        "tasting_id": str(t.tasting[0].id) if t.tasting else None,
        "tasting_status": t.tasting[0].status if t.tasting else None,
        "tasting_kind": t.tasting[0].kind if t.tasting else None,
        "tasting_starts_at": t.tasting[0].starts_at.isoformat() if t.tasting else None,
        "tasting_venue": t.tasting[0].venue_name if t.tasting else None,
        "href": "/crm/tasks?task_id=" + str(t.id) if t.tasting else None,
        "editable": not bool(t.tasting),
        "contact_phone": customer.phone_number if customer else None,
        "title": t.title,
        "description": t.description,
        "due_date": t.due_date.isoformat() if t.due_date else None,
        "status": t.status,
        "priority": t.priority,
        "assigned_to_user_id": str(t.assigned_to_user_id) if t.assigned_to_user_id else None,
        "board_lane_id": str(t.board_lane_id) if t.board_lane_id else None,
        "created_by_user_id": str(t.created_by_user_id) if t.created_by_user_id else None,
        "completed_at": t.completed_at.isoformat() if t.completed_at else None,
        "created_at": t.created_at.isoformat() if t.created_at else None,
        "updated_at": t.updated_at.isoformat() if t.updated_at else None,
    }


def _serialise_mapping(
    m, *, valid_source_output_ids: set[str] | None = None, valid_product_names: set[str] | None = None
) -> dict:
    source_output_id = str(m.biz_e_source_output_id) if m.biz_e_source_output_id else None
    status = "active"
    if source_output_id and valid_source_output_ids is not None and source_output_id not in valid_source_output_ids:
        status = "stale"
    elif (
        not source_output_id
        and valid_product_names is not None
        and (m.biz_e_product_name or "").strip().lower() not in valid_product_names
    ):
        status = "stale"
    return {
        "id": str(m.id),
        "biz_e_source_output_id": source_output_id,
        "biz_e_product_name": m.biz_e_product_name,
        "xero_description_pattern": m.xero_description_pattern,
        "match_type": m.match_type,
        "mapping_status": status,
        "is_active": m.is_active,
        "notes": m.notes,
        "units_per_line": int(getattr(m, "units_per_line", None) or 1),
        "created_at": m.created_at.isoformat() if m.created_at else None,
    }


def _serialise_sync_job(j) -> dict:
    return {
        "id": str(j.id),
        "sync_type": j.sync_type,
        "status": j.status,
        "contacts_synced": j.contacts_synced,
        "invoices_synced": j.invoices_synced,
        "credit_notes_synced": j.credit_notes_synced,
        "started_at": j.started_at.isoformat() if j.started_at else None,
        "completed_at": j.completed_at.isoformat() if j.completed_at else None,
        # The job's error text can carry SQL or Xero data; the page shows sync["error"] (plain words) instead.
        "has_error": bool(j.error_message),
        "triggered_by": j.triggered_by,
    }


def _xero_invoice_app_url(xero_invoice_id: str, invoice_type: str | None) -> str:
    """Fallback URL to open the live invoice inside the Xero web app."""
    base = "https://go.xero.com"
    inv_type = (invoice_type or "").strip().upper()
    if inv_type == "ACCPAY":
        return f"{base}/AccountsPayable/View.aspx?InvoiceID={xero_invoice_id}"
    return f"{base}/AccountsReceivable/View.aspx?InvoiceID={xero_invoice_id}"


def _suggest_due_date_from_terms(invoice_date, payment_terms):
    from datetime import timedelta

    if not payment_terms or not isinstance(payment_terms, dict):
        return None
    sales = payment_terms.get("sales") or {}
    if not isinstance(sales, dict):
        return None

    day = int(sales.get("day") or 0) if sales.get("day") is not None else 0
    month_hint = int(sales.get("month") or 0) if sales.get("month") is not None else 0
    type_raw = str(sales.get("type") or "").upper()

    if "DAYSAFTER" in type_raw and day >= 0:
        return invoice_date + timedelta(days=day)

    month_offset = 0
    if "FOLLOWINGMONTH" in type_raw:
        month_offset = 1
    if "MONTHSAFTER" in type_raw:
        month_offset = month_hint if month_hint > 0 else 1

    if "MONTH" in type_raw or month_offset > 0:
        y = invoice_date.year
        m = invoice_date.month + month_offset
        while m > 12:
            y += 1
            m -= 12
        due_day = day if day > 0 else invoice_date.day
        from calendar import monthrange

        return invoice_date.replace(year=y, month=m, day=min(due_day, monthrange(y, m)[1]))

    if day > 0:
        from calendar import monthrange

        due = invoice_date.replace(day=min(day, monthrange(invoice_date.year, invoice_date.month)[1]))
        if due < invoice_date:
            y = due.year
            m = due.month + 1
            if m > 12:
                y += 1
                m = 1
            due = due.replace(year=y, month=m, day=min(day, monthrange(y, m)[1]))
        return due

    return None
