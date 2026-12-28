"""XeroSyncService — orchestrates contact and invoice sync from Xero."""

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy.orm import Session

from app.core.backend.event_writer import EventWriter
from app.features.crm.repositories.customer_link_repo import CustomerLinkRepository
from app.features.crm.repositories.xero_contact_repo import XeroContactRepository
from app.features.crm.repositories.xero_credit_note_repo import XeroCreditNoteRepository
from app.features.crm.repositories.xero_invoice_repo import XeroInvoiceRepository
from app.features.crm.repositories.xero_sync_job_repo import XeroSyncJobRepository
from app.features.crm.repositories.xero_tenant_repo import XeroTenantRepository
from app.features.crm.services.contact_service import SYNCED_FIELDS
from app.features.crm.services.customer_identity import ADOPTED
from app.features.crm.services.xero_api_client import XeroAPIClient, XeroRateLimitedError
from app.features.crm.services.xero_oauth_service import XeroConnectionChangedError, XeroTokenExpiredError
from app.observability import get_logger, start_span

logger = get_logger(__name__)

MAX_CREDIT_NOTE_TAX_BACKFILL = 500

# An incremental sync asks Xero for records modified after the previous sync's start, less this
# margin for clock differences between us and Xero. Pulling a record twice is harmless: contact
# and invoice upserts and FIFO matching are idempotent. Missing one is not.
RESUME_OVERLAP = timedelta(minutes=5)

# Commit after this many records inside a phase, so a long sync never holds one transaction (and its row
# locks) for minutes (spec xero_sync, round 1 G3). Each record is already its own savepoint.
COMMIT_EVERY = 200

# What a matching run changed, among the counts it reports.
MATCHING_CHANGES = ("allocated", "reversed", "auto_confirmed", "size_recorded")


@dataclass
class SyncResult:
    contacts_synced: int = 0
    invoices_synced: int = 0
    credit_notes_synced: int = 0
    sales_allocated: int = 0
    sales_unmapped: int = 0
    sales_insufficient_stock: int = 0
    purchases_changed: int = 0
    purchases_synced: int = 0
    purchases_status: str | None = None  # live-cogs 8.1b: synced | not_enabled | needs_reconnect | failed
    sales_phases_ok: int = 0  # sales phases that finished without a phase-level exception
    matching_saved: bool = False  # matching stopped part way, with some of it saved
    records_changed: int = 0  # contacts, invoices and credit notes actually written (spec xero_sync AC5)
    errors: list[str] = field(default_factory=list)

    @property
    def success(self) -> bool:
        return not self.errors

    @property
    def partial(self) -> bool:
        return bool(self.errors) and (
            self.contacts_synced > 0
            or self.invoices_synced > 0
            or self.credit_notes_synced > 0
            or self.purchases_synced > 0
            or self.matching_saved  # nothing new from Xero, but sales already here were matched before it stopped
            # live-cogs 8.1b: sales phases finished (even with zero rows) but purchases failed
            or (self.purchases_status == "failed" and self.sales_phases_ok > 0)
        )


def _add_stats(*parts: dict) -> dict:
    out: dict = {}
    for part in parts:
        for key, value in part.items():
            out[key] = out.get(key, 0) + value
    return out


class PurchasesNeedReconnectError(Exception):
    """The connected Xero token can't read purchases (live-cogs 8.1c-2 historical runs)."""


class XeroSyncService:
    """Syncs Xero contacts and invoices into local CRM tables.

    Run only by the Xero sync worker (``app/features/xero_sync/services/runner.py``) and CLI commands,
    never by a request handler (``tests/test_xero_sync_import_guard.py``). No Flask context dependencies:
    only db and org_id. Commits per phase and every ``COMMIT_EVERY`` records; writes only rows that changed.
    """

    def __init__(self, db: Session):
        self.db = db
        self.contact_repo = XeroContactRepository(db)
        self.invoice_repo = XeroInvoiceRepository(db)
        self.credit_note_repo = XeroCreditNoteRepository(db)
        self.tenant_repo = XeroTenantRepository(db)
        self.sync_job_repo = XeroSyncJobRepository(db)

    def full_sync(self, org_id: UUID, triggered_by: str = "manual") -> SyncResult:
        """Run a full contacts + invoices sync."""
        with start_span(
            "xero.sync",
            attributes={"org_id": str(org_id), "sync_type": "full", "triggered_by": triggered_by},
        ):
            tenant = self.tenant_repo.get_connected(org_id)
            if not tenant:
                raise ValueError("No connected Xero tenant for this org.")

            started_at = datetime.now(UTC)
            job = self.sync_job_repo.create(org_id, tenant.xero_tenant_id, "full", triggered_by)
            self._anchor_purchases(org_id)
            self.db.commit()

            result = SyncResult()
            api_client = XeroAPIClient(self.db, org_id, expected_tenant_id=tenant.xero_tenant_id)

            try:
                with start_span(
                    "xero.sync.contacts",
                    attributes={"org_id": str(org_id), "sync_type": "full"},
                ):
                    contacts_result = self._sync_contacts(api_client, org_id, tenant.xero_tenant_id, incremental=False)
                result.contacts_synced = contacts_result.contacts_synced
                result.records_changed += contacts_result.records_changed
                self.db.commit()
                result.errors.extend(contacts_result.errors)
                result.sales_phases_ok += 0 if contacts_result.errors else 1
            except XeroConnectionChangedError:
                self._mark_job_failed(job.id, org_id, "Xero account changed; a new sync is needed")
                raise
            except XeroTokenExpiredError:
                self._fail_expired(job.id, org_id)
                raise
            except XeroRateLimitedError:
                self._fail_rate_limited(job.id, org_id)
                raise
            except Exception as e:
                self.db.rollback()
                logger.exception("xero_contact_sync_failed", org_id=str(org_id))
                result.errors.append(f"Contact sync error: {e}")

            try:
                with start_span(
                    "xero.sync.invoices",
                    attributes={"org_id": str(org_id), "sync_type": "full"},
                ):
                    invoices_result = self._sync_invoices(
                        api_client, org_id, tenant.xero_tenant_id, sync_job_id=job.id, incremental=False
                    )
                result.invoices_synced = invoices_result.invoices_synced
                result.records_changed += invoices_result.records_changed
                self.db.commit()
                result.sales_allocated = invoices_result.sales_allocated
                result.matching_saved = invoices_result.matching_saved
                result.sales_unmapped = invoices_result.sales_unmapped
                result.sales_insufficient_stock = invoices_result.sales_insufficient_stock
                result.errors.extend(invoices_result.errors)
                result.sales_phases_ok += 0 if invoices_result.errors else 1
            except XeroConnectionChangedError:
                self._mark_job_failed(job.id, org_id, "Xero account changed; a new sync is needed")
                raise
            except XeroTokenExpiredError:
                self._fail_expired(job.id, org_id)
                raise
            except XeroRateLimitedError:
                self._fail_rate_limited(job.id, org_id)
                raise
            except Exception as e:
                self.db.rollback()
                logger.exception("xero_invoice_sync_failed", org_id=str(org_id))
                result.errors.append(f"Invoice sync error: {e}")

            try:
                with start_span("xero.sync.credit_notes", attributes={"org_id": str(org_id), "sync_type": "full"}):
                    credit_result = self._sync_credit_notes(
                        api_client, org_id, tenant.xero_tenant_id, incremental=False
                    )
                result.credit_notes_synced = credit_result.credit_notes_synced
                result.records_changed += credit_result.records_changed
                self.db.commit()
                result.errors.extend(credit_result.errors)
                result.sales_phases_ok += 0 if credit_result.errors else 1
            except XeroConnectionChangedError:
                self._mark_job_failed(job.id, org_id, "Xero account changed; a new sync is needed")
                raise
            except XeroTokenExpiredError:
                self._fail_expired(job.id, org_id)
                raise
            except XeroRateLimitedError:
                self._fail_rate_limited(job.id, org_id)
                raise
            except Exception as e:
                self.db.rollback()
                logger.exception("xero_credit_note_sync_failed", org_id=str(org_id))
                result.errors.append(f"Credit note sync error: {e}")

            try:
                self._run_purchases(api_client, org_id, tenant.xero_tenant_id, result, started_at=started_at)
            except XeroConnectionChangedError:
                self._mark_job_failed(job.id, org_id, "Xero account changed; a new sync is needed")
                raise
            except XeroRateLimitedError:
                self._fail_rate_limited(job.id, org_id)
                raise
            self._record_purchases(job.id, org_id, result)
            self._take_month_end_snapshots(org_id)
            self._finalise_job(job.id, org_id, result, tenant_id=tenant.xero_tenant_id, started_at=started_at)
            return result

    def incremental_sync(self, org_id: UUID, triggered_by: str = "manual") -> SyncResult:
        """Sync only records modified since last successful sync."""
        with start_span(
            "xero.sync",
            attributes={"org_id": str(org_id), "sync_type": "incremental", "triggered_by": triggered_by},
        ):
            tenant = self.tenant_repo.get_connected(org_id)
            if not tenant:
                raise ValueError("No connected Xero tenant for this org.")

            modified_after = tenant.last_successful_sync_at
            started_at = datetime.now(UTC)
            job = self.sync_job_repo.create(org_id, tenant.xero_tenant_id, "incremental", triggered_by)
            self._anchor_purchases(org_id)
            self.db.commit()

            result = SyncResult()
            api_client = XeroAPIClient(self.db, org_id, expected_tenant_id=tenant.xero_tenant_id)

            try:
                with start_span(
                    "xero.sync.contacts",
                    attributes={"org_id": str(org_id), "sync_type": "incremental"},
                ):
                    r = self._sync_contacts(
                        api_client, org_id, tenant.xero_tenant_id, incremental=True, modified_after=modified_after
                    )
                result.contacts_synced = r.contacts_synced
                result.records_changed += r.records_changed
                self.db.commit()
                result.errors.extend(r.errors)
                result.sales_phases_ok += 0 if r.errors else 1
            except XeroConnectionChangedError:
                self._mark_job_failed(job.id, org_id, "Xero account changed; a new sync is needed")
                raise
            except XeroTokenExpiredError:
                self._fail_expired(job.id, org_id)
                raise
            except XeroRateLimitedError:
                self._fail_rate_limited(job.id, org_id)
                raise
            except Exception as e:
                self.db.rollback()
                logger.exception("xero_incremental_contact_sync_failed", org_id=str(org_id))
                result.errors.append(str(e))

            try:
                with start_span(
                    "xero.sync.credit_notes", attributes={"org_id": str(org_id), "sync_type": "incremental"}
                ):
                    r = self._sync_credit_notes(
                        api_client,
                        org_id,
                        tenant.xero_tenant_id,
                        incremental=True,
                        modified_after=modified_after,
                    )
                result.credit_notes_synced = r.credit_notes_synced
                result.records_changed += r.records_changed
                self.db.commit()
                result.errors.extend(r.errors)
                result.sales_phases_ok += 0 if r.errors else 1
            except XeroConnectionChangedError:
                self._mark_job_failed(job.id, org_id, "Xero account changed; a new sync is needed")
                raise
            except XeroTokenExpiredError:
                self._fail_expired(job.id, org_id)
                raise
            except XeroRateLimitedError:
                self._fail_rate_limited(job.id, org_id)
                raise
            except Exception as e:
                self.db.rollback()
                logger.exception("xero_incremental_credit_note_sync_failed", org_id=str(org_id))
                result.errors.append(str(e))

            try:
                with start_span(
                    "xero.sync.invoices",
                    attributes={"org_id": str(org_id), "sync_type": "incremental"},
                ):
                    r = self._sync_invoices(
                        api_client,
                        org_id,
                        tenant.xero_tenant_id,
                        sync_job_id=job.id,
                        incremental=True,
                        modified_after=modified_after,
                    )
                result.invoices_synced = r.invoices_synced
                result.records_changed += r.records_changed
                self.db.commit()
                result.sales_allocated = r.sales_allocated
                result.matching_saved = r.matching_saved
                result.sales_unmapped = r.sales_unmapped
                result.sales_insufficient_stock = r.sales_insufficient_stock
                result.errors.extend(r.errors)
                result.sales_phases_ok += 0 if r.errors else 1
            except XeroConnectionChangedError:
                self._mark_job_failed(job.id, org_id, "Xero account changed; a new sync is needed")
                raise
            except XeroTokenExpiredError:
                self._fail_expired(job.id, org_id)
                raise
            except XeroRateLimitedError:
                self._fail_rate_limited(job.id, org_id)
                raise
            except Exception as e:
                self.db.rollback()
                logger.exception("xero_incremental_invoice_sync_failed", org_id=str(org_id))
                result.errors.append(str(e))

            try:
                self._run_purchases(api_client, org_id, tenant.xero_tenant_id, result, started_at=started_at)
            except XeroConnectionChangedError:
                self._mark_job_failed(job.id, org_id, "Xero account changed; a new sync is needed")
                raise
            except XeroRateLimitedError:
                self._fail_rate_limited(job.id, org_id)
                raise
            self._record_purchases(job.id, org_id, result)
            self._take_month_end_snapshots(org_id)
            self._finalise_job(job.id, org_id, result, tenant_id=tenant.xero_tenant_id, started_at=started_at)
            return result

    # ------------------------------------------------------------------
    # Internal: contacts
    # ------------------------------------------------------------------

    def _sync_contacts(
        self,
        api_client: XeroAPIClient,
        org_id: UUID,
        tenant_id: str,
        incremental: bool = False,
        modified_after: datetime | None = None,
    ) -> SyncResult:
        result = SyncResult()
        contacts = api_client.get_all_contacts(modified_after=modified_after if incremental else None)
        logger.info("xero_contacts_sync_started", org_id=str(org_id), contacts_count=len(contacts))

        for xc in contacts:
            try:
                phones = xc.phones or []
                phone_number = next(
                    (p.phone_number for p in phones if getattr(p, "phone_type", None) == "DEFAULT" and p.phone_number),
                    None,
                )

                addresses = []
                for a in xc.addresses or []:
                    addresses.append(
                        {
                            "type": getattr(a, "address_type", None),
                            "line1": getattr(a, "address_line1", None),
                            "line2": getattr(a, "address_line2", None),
                            "line3": getattr(a, "address_line3", None),
                            "line4": getattr(a, "address_line4", None),
                            "attention_to": getattr(a, "attention_to", None),
                            "city": getattr(a, "city", None),
                            "region": getattr(a, "region", None),
                            "postal_code": getattr(a, "postal_code", None),
                            "country": getattr(a, "country", None),
                        }
                    )

                payment_terms = _serialise_xero_payment_terms(getattr(xc, "payment_terms", None))

                xero_updated_at = None
                if xc.updated_date_utc:
                    xero_updated_at = xc.updated_date_utc

                xero_contact_id = str(xc.contact_id)
                name = xc.name or "(No name)"
                fields = {
                    "first_name": xc.first_name,
                    "last_name": xc.last_name,
                    "email_address": xc.email_address,
                    "phone_number": phone_number,
                    "addresses": addresses or None,
                    "payment_terms": payment_terms,
                    "tax_number": getattr(xc, "tax_number", None),
                    "account_number": xc.account_number,
                    "contact_status": str(xc.contact_status) if xc.contact_status else None,
                    "is_customer": bool(xc.is_customer),
                    "is_supplier": bool(xc.is_supplier),
                    "xero_updated_at": xero_updated_at,
                }
                # Each record in its own savepoint: one the database rejects rolls back alone
                # instead of failing every record after it, and the invoice sync with them.
                with self.db.begin_nested():
                    existing = self.contact_repo.get_by_xero_id(xero_contact_id, org_id)
                    if existing is not None and existing.xero_push_status in ("pending", "failed"):
                        # biz-e holds edits Xero has not seen yet; keep them until a send succeeds.
                        for key in SYNCED_FIELDS:
                            fields.pop(key, None)
                        name = existing.name
                    elif existing is not None and existing.xero_kept_fields:
                        # Edited here while this customer isn't sent to Xero (contact_service).
                        for key in existing.xero_kept_fields:
                            fields.pop(key, None)
                        if "name" in existing.xero_kept_fields:
                            name = existing.name
                    if existing is not None and existing.source == "bize" and self._is_linked(org_id, existing.id):
                        # Linked by a person: a detail Xero leaves empty doesn't erase the one biz-e holds.
                        fields = {k: v for k, v in fields.items() if v is not None or k not in ADOPTED}
                    stored = self.contact_repo.upsert(
                        org_id=org_id,
                        xero_contact_id=xero_contact_id,
                        xero_tenant_id=tenant_id,
                        name=name,
                        **fields,
                    )
                    changed = stored in self.db.new or self.db.is_modified(stored)
                    self.db.flush()
                result.contacts_synced += 1
                result.records_changed += 1 if changed else 0
                self._commit_every(result.contacts_synced)
            except Exception as e:
                logger.warning(
                    "xero_contact_sync_record_failed",
                    contact_id=str(getattr(xc, "contact_id", "?")),
                    error=str(e),
                )
                result.errors.append(f"contact {getattr(xc, 'contact_id', '?')}: {e}")

        # Flush after all contacts so FK lookups work for invoices
        self.db.flush()
        return result

    def _is_linked(self, org_id: UUID, contact_id: UUID) -> bool:
        return bool(CustomerLinkRepository(self.db).for_contact(org_id, contact_id))

    # ------------------------------------------------------------------
    # Internal: invoices
    # ------------------------------------------------------------------

    def _sync_invoices(
        self,
        api_client: XeroAPIClient,
        org_id: UUID,
        tenant_id: str,
        incremental: bool = False,
        modified_after: datetime | None = None,
        *,
        sync_job_id: UUID | None = None,
    ) -> SyncResult:
        result = SyncResult()
        invoices = api_client.get_all_invoices(modified_after=modified_after if incremental else None)
        logger.info("xero_invoices_sync_started", org_id=str(org_id), invoices_count=len(invoices))
        seen_invoice_ids: set[str] = set()

        for xi in invoices:
            try:
                xero_invoice_id = str(xi.invoice_id)
                seen_invoice_ids.add(xero_invoice_id)
                xero_contact_id = str(xi.contact.contact_id) if xi.contact and xi.contact.contact_id else None
                # The invoice and its line items in one savepoint: saved whole or not at all, and
                # a record the database rejects doesn't fail the rest of the sync.
                with self.db.begin_nested():
                    contact = self.contact_repo.get_by_xero_id(xero_contact_id, org_id) if xero_contact_id else None

                    inv = self.invoice_repo.upsert_invoice(
                        org_id=org_id,
                        xero_invoice_id=xero_invoice_id,
                        xero_tenant_id=tenant_id,
                        contact_id=contact.id if contact else None,
                        xero_contact_id=xero_contact_id,
                        invoice_number=xi.invoice_number,
                        reference=xi.reference,
                        invoice_type=str(xi.type) if xi.type else None,
                        status=str(xi.status) if xi.status else None,
                        sub_total=xi.sub_total,
                        total_tax=xi.total_tax,
                        total=xi.total,
                        amount_due=xi.amount_due,
                        amount_paid=xi.amount_paid,
                        currency_code=xi.currency_code.value if xi.currency_code else "NZD",
                        date=xi.date,
                        due_date=xi.due_date,
                        fully_paid_on_date=xi.fully_paid_on_date,
                        xero_updated_at=xi.updated_date_utc,
                    )

                    # Replace line items (idempotent — delete all then recreate)
                    line_items = []
                    for li in xi.line_items or []:
                        tracking = None
                        if li.tracking:
                            tracking = [_tracking_entry(t) for t in li.tracking]

                        line_items.append(
                            {
                                "xero_line_item_id": str(li.line_item_id) if li.line_item_id else None,
                                "description": li.description,
                                "item_code": li.item_code,
                                "quantity": li.quantity,
                                "unit_amount": li.unit_amount,
                                "line_amount": li.line_amount,
                                "account_code": li.account_code,
                                "tax_type": li.tax_type,
                                "tax_amount": li.tax_amount,
                                "discount_rate": li.discount_rate,
                                "tracking": tracking,
                            }
                        )

                    changed = inv in self.db.new or self.db.is_modified(inv)
                    changed = self.invoice_repo.replace_line_items(inv.id, org_id, line_items) or changed
                    self.db.flush()
                result.invoices_synced += 1
                result.records_changed += 1 if changed else 0

            except Exception as e:
                logger.warning(
                    "xero_invoice_sync_record_failed",
                    invoice_id=str(getattr(xi, "invoice_id", "?")),
                    error=str(e),
                )
                result.errors.append(f"invoice {getattr(xi, 'invoice_id', '?')}: {e}")

        if not incremental:
            deleted_count = self.invoice_repo.mark_missing_as_deleted(org_id, tenant_id, seen_invoice_ids)
            if deleted_count:
                result.records_changed += deleted_count
                logger.info("xero_sync_marked_deleted", org_id=str(org_id), deleted_count=deleted_count)

        self.db.flush()
        from app.features.crm.services.sales_traceability_service import SalesTraceabilityService

        # FIFO reconciles the entire local invoice view in date order. ``commit`` saves the invoices above with
        # any suspected duplicate held, then matches each in a short transaction: nobody can change stock while
        # one that has moved some is open. If it stops part way the resume point stays, and the next sync goes on.
        # Only invoices that came from Xero: a sync never moves stock for a biz-e invoice (founder decision 1).
        matching = SalesTraceabilityService(self.db)
        try:
            allocation_summary = matching.reconcile_org(org_id, sync_job_id=sync_job_id, source="xero", commit=True)
        except Exception as e:
            if matching.saved is None:
                raise  # nothing was saved, the invoices above included
            self.db.rollback()
            logger.exception("xero_sync_matching_stopped", org_id=str(org_id))
            allocation_summary = matching.saved
            matched = allocation_summary.get("allocated", 0)
            kept = {0: "No new lines were matched", 1: "The 1 line it matched is saved"}.get(
                matched, f"The {matched} lines it matched are saved"
            )
            result.errors.append(f"Matching sales to batches stopped part way. {kept}. {e}")
            result.matching_saved = any(allocation_summary.get(key) for key in MATCHING_CHANGES)
        result.sales_allocated = allocation_summary.get("allocated", 0)
        result.sales_unmapped = allocation_summary.get("unmapped", 0)
        result.sales_insufficient_stock = allocation_summary.get("insufficient_stock", 0)
        return result

    def _sync_credit_notes(
        self,
        api_client: XeroAPIClient,
        org_id: UUID,
        tenant_id: str,
        incremental: bool = False,
        modified_after: datetime | None = None,
    ) -> SyncResult:
        from app.features.crm.models.product_mapping import ProductMapping
        from app.features.crm.repositories.sales_traceability_repo import SalesTraceabilityConfigRepository
        from app.features.crm.services.sale_overlaps import SaleOverlapService
        from app.features.crm.services.sales_traceability_service import SalesTraceabilityService

        overlaps = SaleOverlapService(self.db)
        result = SyncResult()
        credit_notes = api_client.fetch_all_credit_notes(modified_after=modified_after if incremental else None)
        logger.info("xero_credit_notes_sync_started", org_id=str(org_id), credit_notes_count=len(credit_notes))
        seen_ids: set[str] = set()
        config = SalesTraceabilityConfigRepository(self.db).get_for_org(org_id)
        strict = True if config is None else bool(config.strict_mapping)
        mappings = (
            self.db.query(ProductMapping)
            .filter(ProductMapping.org_id == org_id, ProductMapping.is_active.is_(True))
            .order_by(ProductMapping.id.asc())
            .all()
        )

        for remote in credit_notes:
            remote_id = getattr(remote, "credit_note_id", None)
            if not remote_id:
                result.errors.append("credit note missing CreditNoteID")
                continue
            xero_id = str(remote_id)
            seen_ids.add(xero_id)
            try:
                with self.db.begin_nested():
                    currency = getattr(remote, "currency_code", None)
                    currency = getattr(currency, "value", currency) or "NZD"
                    status = getattr(remote, "status", "")
                    status = str(getattr(status, "value", status) or "").upper()
                    contact_id = _contact_id(getattr(remote, "contact", None))
                    contact_fields = {"xero_contact_id": contact_id} if contact_id is not None else {}
                    note = self.credit_note_repo.upsert(
                        org_id,
                        tenant_id,
                        xero_id,
                        number=getattr(remote, "credit_note_number", None),
                        contact=getattr(getattr(remote, "contact", None), "name", None),
                        date=getattr(remote, "date", None),
                        status=status,
                        total=getattr(remote, "total", None) or 0,
                        currency=str(currency)[:3],
                        allocated_invoice_ids=_allocated_invoice_ids(remote),
                        raw_fields=_credit_note_raw_fields(remote),
                        xero_updated_at=getattr(remote, "updated_date_utc", None),
                        **contact_fields,
                    )
                    changed = note in self.db.new or self.db.is_modified(note)
                    self.db.flush()
                    line_values = []
                    for index, remote_line in enumerate(getattr(remote, "line_items", None) or [], start=1):
                        remote_line_id = getattr(remote_line, "line_item_id", None)
                        key = str(remote_line_id) if remote_line_id else f"line-{index:04d}"
                        mapping = SalesTraceabilityService._find_mapping(
                            SimpleNamespace(
                                description=getattr(remote_line, "description", None),
                                item_code=getattr(remote_line, "item_code", None),
                            ),
                            mappings,
                            strict,
                        )
                        line_values.append(
                            {
                                "line_key": key,
                                "item_code": getattr(remote_line, "item_code", None),
                                "description": getattr(remote_line, "description", None),
                                "quantity": getattr(remote_line, "quantity", None),
                                "unit_amount": getattr(remote_line, "unit_amount", None),
                                "line_amount": getattr(remote_line, "line_amount", None),
                                "product_mapping_id": mapping.id if mapping else None,
                                # The pack size as it is when the line is mapped; upsert_lines keeps a
                                # line's first value while its mapping stays the same (!852 review).
                                "units_per_line": int(mapping.units_per_line or 1) if mapping else None,
                            }
                        )
                    changed = self.credit_note_repo.upsert_lines(org_id, note.id, line_values) or changed
                    self.db.flush()
                result.credit_notes_synced += 1
                result.records_changed += 1 if changed else 0
                if result.credit_notes_synced % COMMIT_EVERY == 0:
                    overlaps.stage_credits(org_id)  # never save a credit biz-e already has as a second one
                    overlaps.write_events(org_id)
                self._commit_every(result.credit_notes_synced)
            except Exception as e:
                logger.warning("xero_credit_note_sync_record_failed", credit_note_id=xero_id, error=str(e))
                result.errors.append(f"credit note {xero_id}: {e}")

        if not incremental:
            deleted = self.credit_note_repo.mark_missing_as_deleted(org_id, tenant_id, seen_ids)
            if deleted:
                result.records_changed += deleted
                logger.info("xero_sync_credit_notes_marked_deleted", org_id=str(org_id), deleted_count=deleted)
        overlaps.stage_credits(org_id)
        self._backfill_credit_note_line_tax(api_client, org_id, tenant_id)
        overlaps.write_events(org_id)  # after the last Xero call: nobody can change stock until this is committed
        self.db.flush()
        return result

    def _backfill_credit_note_line_tax(self, api_client: XeroAPIClient, org_id: UUID, tenant_id: str) -> None:
        """Best-effort backfill for legacy notes, capped so older histories spread across syncs."""
        candidates = self.credit_note_repo.missing_line_tax_snapshots(
            org_id, tenant_id, limit=MAX_CREDIT_NOTE_TAX_BACKFILL
        )
        if not candidates:
            return

        note_ids_by_xero_id = {xero_id: note_id for note_id, xero_id in candidates}
        try:
            remote_notes = api_client.fetch_credit_notes_by_ids(list(note_ids_by_xero_id))
        except (XeroConnectionChangedError, XeroRateLimitedError, XeroTokenExpiredError):
            raise
        except Exception as exc:
            logger.warning(
                "xero_credit_note_tax_backfill_failed",
                org_id=str(org_id),
                candidate_count=len(candidates),
                error=str(exc),
            )
            return

        updated = 0
        returned = set()
        for remote in remote_notes:
            remote_id = getattr(remote, "credit_note_id", None)
            if not remote_id:
                continue
            note_id = note_ids_by_xero_id.get(str(remote_id))
            if note_id is None:
                continue
            returned.add(note_id)
            if self.credit_note_repo.update_missing_line_tax_snapshot(org_id, note_id, _credit_note_raw_fields(remote)):
                updated += 1
        gone = [note_id for note_id in note_ids_by_xero_id.values() if note_id not in returned]
        self.credit_note_repo.mark_line_tax_unavailable(org_id, gone)
        logger.info(
            "xero_credit_note_tax_backfill_finished",
            org_id=str(org_id),
            candidate_count=len(candidates),
            updated_count=updated,
        )

    # ------------------------------------------------------------------
    # Finalise job record
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Internal: purchases (live-cogs 8.1b)
    # ------------------------------------------------------------------

    PURCHASE_SCOPES = frozenset({"accounting.banktransactions.read", "accounting.settings.read"})

    def _run_purchases(
        self, api_client: XeroAPIClient, org_id: UUID, tenant_id: str, result: SyncResult, *, started_at
    ) -> None:
        """Spec 8.1b "Unit of work and failure". Never breaks sales: not entitled or not
        consented is a status, not an error; any other failure rolls back only this phase's
        savepoint (account cache included) and leaves its cursor where it was."""
        from app.core.security.entitlements import org_has_feature
        from app.features.costing import FEATURE_KEY
        from app.features.costing.models import CostingSettings
        from app.features.costing.purchase_sources import sync_accounts, upsert_bank_transactions, upsert_bills
        from app.features.crm.repositories.xero_token_repo import XeroTokenRepository
        from app.features.crm.services import xero_api_client as client_module

        if not org_has_feature(self.db, org_id, FEATURE_KEY):
            result.purchases_status = "not_enabled"
            return
        token = XeroTokenRepository(self.db).get(org_id)
        granted = (token.scopes or "").split() if token is not None else []
        if granted and not self.PURCHASE_SCOPES <= set(granted):
            result.purchases_status = "needs_reconnect"
            return
        try:
            with start_span("xero.sync.purchases", attributes={"org_id": str(org_id)}):
                with self.db.begin_nested():
                    settings = self._costing_settings_for_update(org_id, CostingSettings)
                    bootstrap = settings.purchases_cursor is None or settings.purchases_tenant_id != tenant_id
                    # Books moved here from another Xero organisation: its purchases before the date its sales
                    # count from came from the earlier one (xero_switch.py).
                    counts_from = self.tenant_repo.for_tenant(org_id, tenant_id).counts_from
                    start_date = max(filter(None, (settings.start_date, counts_from)), default=None)
                    base_currency = api_client.get_base_currency()
                    accounts = sync_accounts(self.db, org_id, api_client.get_accounts())
                    window = {
                        "modified_after": None if bootstrap else settings.purchases_cursor,
                        "from_date": start_date if bootstrap else None,
                    }
                    transactions = api_client.get_bank_transactions(**window)
                    bills = api_client.get_bills(**window)  # 8.1f-1: same cursor rules
                    credits = api_client.get_bill_credit_notes(**window)
                    common = {
                        "accounts": accounts,
                        "base_currency": base_currency,
                        "start_date": start_date,
                        "xero_tenant_id": tenant_id,
                    }
                    stats = _add_stats(
                        upsert_bank_transactions(self.db, org_id, transactions, **common),
                        upsert_bills(self.db, org_id, bills, credits, **common),
                    )
                    # The overlap can return the same documents again. Keep the cursor and cache
                    # generation when none of those documents changed.
                    if settings.base_currency != base_currency:
                        settings.base_currency = base_currency
                    if settings.purchases_tenant_id != tenant_id:
                        settings.purchases_tenant_id = tenant_id
                    if bootstrap or stats["changed_documents"]:
                        settings.purchases_cursor = started_at - RESUME_OVERLAP
            result.purchases_synced = stats["documents"]
            result.purchases_changed = stats["changed_documents"]
            result.purchases_status = "synced"
        except client_module.XeroInsufficientScopeError:
            result.purchases_status = "needs_reconnect"
        except (XeroConnectionChangedError, XeroRateLimitedError):
            raise  # the worker requeues the org's request
        except XeroTokenExpiredError as e:
            # Recorded, not raised: the job must still be finalised with what sales did.
            logger.warning("xero_purchases_token_expired", org_id=str(org_id), detail=str(e)[:200])
            result.purchases_status = "failed"
            result.errors.append("Purchases sync failed: the Xero connection has expired; reconnect Xero")
        except Exception as e:
            # The savepoint has already undone only this phase; the sales work done earlier in
            # this sync is still pending and must not be rolled back with it.
            if client_module._is_insufficient_scope(e):
                result.purchases_status = "needs_reconnect"
                return
            # Never echo the exception: it can carry SQL and Xero purchase data to the caller.
            ref = uuid4().hex[:12]
            logger.exception("xero_purchases_sync_failed", org_id=str(org_id), ref=ref, error_type=type(e).__name__)
            result.purchases_status = "failed"
            result.errors.append(f"Purchases sync failed (ref {ref})")

    def historical_purchases(self, org_id: UUID, date_from, date_to) -> dict:
        """Live-cogs 8.1c-2: fetch and upsert every purchase dated in [date_from, date_to],
        always (no modified-since), with the start-date filter lifted. Idempotent by upsert key.
        Raises ``PurchasesNeedReconnectError`` without the purchases scopes."""
        from app.features.costing.models import CostingSettings
        from app.features.costing.purchase_sources import sync_accounts, upsert_bank_transactions, upsert_bills
        from app.features.crm.repositories.xero_token_repo import XeroTokenRepository
        from app.features.crm.services import xero_api_client as client_module

        tenant = self.tenant_repo.get_connected(org_id)
        if not tenant:
            raise PurchasesNeedReconnectError("Xero isn't connected")
        token = XeroTokenRepository(self.db).get(org_id)
        granted = (token.scopes or "").split() if token is not None else []
        if not granted and token is None:
            raise PurchasesNeedReconnectError("Xero isn't connected")
        if granted and not self.PURCHASE_SCOPES <= set(granted):
            raise PurchasesNeedReconnectError("Reconnect Xero to allow biz-e to read purchases")
        api_client = XeroAPIClient(self.db, org_id, expected_tenant_id=tenant.xero_tenant_id)
        try:
            with start_span("xero.sync.purchases_history", attributes={"org_id": str(org_id)}):
                with self.db.begin_nested():
                    settings = self._costing_settings_for_update(org_id, CostingSettings)
                    base_currency = api_client.get_base_currency()
                    accounts = sync_accounts(self.db, org_id, api_client.get_accounts())
                    window = {"modified_after": None, "from_date": date_from, "to_date": date_to}
                    transactions = api_client.get_bank_transactions(**window)
                    bills = api_client.get_bills(**window)  # 8.1f-1
                    credits = api_client.get_bill_credit_notes(**window)
                    common = {
                        "accounts": accounts,
                        "base_currency": base_currency,
                        "start_date": None,
                        "xero_tenant_id": tenant.xero_tenant_id,
                    }
                    stats = _add_stats(
                        upsert_bank_transactions(self.db, org_id, transactions, **common),
                        upsert_bills(self.db, org_id, bills, credits, **common),
                    )
                    settings.base_currency = base_currency
                    settings.last_history_from = date_from
                    settings.last_history_to = date_to
        except client_module.XeroInsufficientScopeError:
            raise PurchasesNeedReconnectError("Reconnect Xero to allow biz-e to read purchases") from None
        return stats

    def _fail_expired(self, job_id: UUID, org_id: UUID) -> None:
        """The job row is committed before any phase runs, so a phase that re-raises token
        expiry must close it first, or it would stay ``running`` for ever."""
        self._mark_job_failed(job_id, org_id, "Xero connection expired; reconnect Xero")

    def _fail_rate_limited(self, job_id: UUID, org_id: UUID) -> None:
        """Close the current job while the worker reschedules the request."""
        self._mark_job_failed(job_id, org_id, "Xero rate limit reached; the sync will resume")

    def _mark_job_failed(self, job_id: UUID, org_id: UUID, message: str) -> None:
        from app.features.compliance_checks import system_findings_cache

        self.db.rollback()
        self.sync_job_repo.mark_failed(job_id, org_id, error_message=message)
        # Earlier phases are already committed and this writes no sync event, so say so here.
        system_findings_cache.invalidate(self.db, org_id)
        self.db.commit()

    def _commit_every(self, count: int) -> None:
        if count % COMMIT_EVERY == 0:
            self.db.commit()

    def _anchor_purchases(self, org_id: UUID) -> None:
        """Spec 8.1b: the first time a costing org syncs, today (NZ) becomes ``start_date``.
        Written with the job row, before any sales or purchases work, and never moved after."""
        from app.core.security.entitlements import org_has_feature
        from app.features.costing import FEATURE_KEY
        from app.features.costing.models import CostingSettings
        from app.features.costing.purchase_sources import nz_today

        if not org_has_feature(self.db, org_id, FEATURE_KEY):
            return
        settings = self._costing_settings_for_update(org_id, CostingSettings)
        if settings.start_date is None:
            settings.start_date = nz_today()

    def _costing_settings_for_update(self, org_id: UUID, model):
        from uuid import uuid4

        from sqlalchemy.dialects.postgresql import insert

        self.db.execute(
            insert(model.__table__)
            .values(id=uuid4(), org_id=org_id, use_last_known_price=True)
            .on_conflict_do_nothing(index_elements=["org_id"])
        )
        return self.db.query(model).filter(model.org_id == org_id).with_for_update().one()

    def _take_month_end_snapshots(self, org_id: UUID) -> None:
        """Live-cogs 8.1g: the first sync after a month ends takes its (provisional) month-end stock
        value; the first on or after the close day closes it (design review L1). Never fails the sync."""
        from app.features.costing import stock_value

        try:
            with self.db.begin_nested():
                stock_value.month_end_upkeep(self.db, org_id, trigger="xero_sync")
        except Exception as e:  # noqa: BLE001 - a snapshot must never fail a sync
            logger.exception("month_end_snapshot_failed", org_id=str(org_id), error_type=type(e).__name__)

    def _record_purchases(self, job_id: UUID, org_id: UUID, result: SyncResult) -> None:
        """Put the purchases fields on the job; ``_finalise_job`` commits them with the rest."""
        from app.features.crm.models.xero_sync_job import XeroSyncJob

        job = self.db.query(XeroSyncJob).filter(XeroSyncJob.org_id == org_id, XeroSyncJob.id == job_id).one_or_none()
        if job is not None:
            job.purchases_synced = result.purchases_synced
            job.purchases_status = result.purchases_status
            self.db.flush()

    def _finalise_job(
        self, job_id: UUID, org_id: UUID, result: SyncResult, *, tenant_id: str, started_at: datetime
    ) -> None:
        status = "failed"
        if result.success:
            self.sync_job_repo.mark_completed(
                job_id,
                org_id,
                result.contacts_synced,
                result.invoices_synced,
                result.credit_notes_synced,
            )
            # Resume from before this sync fetched anything: a Xero edit made while it ran must be
            # in the next incremental sync, not skipped until somebody runs a full one.
            self.tenant_repo.update_last_sync(org_id, tenant_id, started_at - RESUME_OVERLAP)
            status = "completed"
        elif result.partial:
            self.sync_job_repo.mark_partial(
                job_id,
                org_id,
                result.contacts_synced,
                result.invoices_synced,
                error_message=f"{len(result.errors)} error(s) during sync",
                error_details={"errors": result.errors},
                credit_notes_synced=result.credit_notes_synced,
            )
            # The resume point stays put, so the records that failed are retried next time
            # instead of being skipped until somebody edits them in Xero again.
            status = "partial"
        else:
            self.sync_job_repo.mark_failed(
                job_id,
                org_id,
                error_message=result.errors[0] if result.errors else "Unknown error",
                error_details={"errors": result.errors},
            )
        # A completed sync that changed nothing leaves no event (spec xero_sync AC5): the hourly sync would
        # otherwise add one an hour per org, which the Home feed hides anyway and which moves its cache token.
        if status != "completed" or result.records_changed or result.purchases_changed:
            self._emit_sync_event(job_id=job_id, org_id=org_id, status=status, result=result)
        self.db.commit()

    def _emit_sync_event(self, *, job_id: UUID, org_id: UUID, status: str, result: SyncResult) -> None:
        event_type = "crm_xero.sync_completed" if status == "completed" else "crm_xero.sync_failed"
        payload: dict[str, Any] = {
            "sync_job_id": str(job_id),
            "status": status,
            "contacts_synced": int(result.contacts_synced or 0),
            "invoices_synced": int(result.invoices_synced or 0),
            "credit_notes_synced": int(result.credit_notes_synced or 0),
            "sales_allocated": int(result.sales_allocated or 0),
            "sales_unmapped": int(result.sales_unmapped or 0),
            "sales_insufficient_stock": int(result.sales_insufficient_stock or 0),
            "errors_count": len(result.errors),
        }
        if result.errors:
            payload["errors"] = result.errors[:5]
        EventWriter(self.db, org_id).emit(
            event_type=event_type,
            entity_type="xero_sync_job",
            entity_id=job_id,
            payload=payload,
            correlation_id=job_id,
        )


def _serialise_xero_payment_terms(raw) -> dict | None:
    """Normalise Xero contact payment terms into JSON-serialisable dict."""
    if not raw:
        return None

    def _term_obj(obj):
        if not obj:
            return None
        day = getattr(obj, "day", None)
        if day is None:
            day = getattr(obj, "Day", None)
        month = getattr(obj, "month", None)
        if month is None:
            month = getattr(obj, "Month", None)
        type_value = getattr(obj, "type", None)
        if type_value is None:
            type_value = getattr(obj, "Type", None)
        if hasattr(type_value, "value"):
            type_value = type_value.value
        return {
            "day": int(day) if day is not None else None,
            "month": int(month) if month is not None else None,
            "type": str(type_value) if type_value else None,
        }

    sales = _term_obj(getattr(raw, "sales", None) or getattr(raw, "Sales", None))
    bills = _term_obj(getattr(raw, "bills", None) or getattr(raw, "Bills", None))

    if not sales and not bills:
        return None

    return {"sales": sales, "bills": bills}


def _allocated_invoice_ids(credit_note) -> list[str]:
    ids = set()
    for allocation in getattr(credit_note, "allocations", None) or []:
        invoice = getattr(allocation, "invoice", None)
        invoice_id = getattr(invoice, "invoice_id", None) or getattr(allocation, "invoice_id", None)
        if invoice_id:
            ids.add(str(invoice_id))
    return sorted(ids)


def _tracking_entry(used) -> dict:
    """One tracking option on an invoice line. Its ids survive a rename in Xero, so links to a site use them
    (ship_from.py); the names are for people."""
    entry = {"name": used.name, "option": used.option}
    for key, attribute in (("category_id", "tracking_category_id"), ("option_id", "tracking_option_id")):
        value = getattr(used, attribute, None)
        if value:
            entry[key] = str(value)
    return entry


def _contact_id(contact) -> str | None:
    """Xero's ContactID of a synced record's contact, as stored on ``xero_contacts.xero_contact_id``."""
    value = getattr(contact, "contact_id", None)
    return str(value)[:100] if value else None


def _credit_note_raw_fields(credit_note) -> dict:
    """Retain a small support snapshot, never the whole SDK object or contact payload."""
    type_value = getattr(credit_note, "type", None)
    status_value = getattr(credit_note, "status", None)
    updated = getattr(credit_note, "updated_date_utc", None)
    line_amounts = {}
    line_tax_amounts = {}
    for index, line in enumerate(getattr(credit_note, "line_items", None) or [], start=1):
        line_id = getattr(line, "line_item_id", None)
        key = str(line_id) if line_id else f"line-{index:04d}"
        amount = getattr(line, "line_amount", None)
        tax = getattr(line, "tax_amount", None)
        line_amounts[key] = str(amount) if amount is not None else None
        line_tax_amounts[key] = str(tax) if tax is not None else None
    return {
        "type": str(getattr(type_value, "value", type_value)) if type_value is not None else None,
        "status": str(getattr(status_value, "value", status_value)) if status_value is not None else None,
        "sub_total": str(getattr(credit_note, "sub_total", "")) or None,
        "total_tax": str(getattr(credit_note, "total_tax", "")) or None,
        "line_amounts": line_amounts,
        "line_tax_amounts": line_tax_amounts,
        "updated_date_utc": updated.isoformat() if hasattr(updated, "isoformat") else None,
    }
