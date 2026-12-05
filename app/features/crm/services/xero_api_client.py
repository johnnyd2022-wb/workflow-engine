"""XeroAPIClient — thin wrapper around xero-python SDK with rate limiting, retry, and pagination."""

import base64
import binascii
import gzip
import json
import threading
import time
from collections import defaultdict, deque
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, date, datetime
from uuid import UUID, uuid4

import requests
from sqlalchemy.orm import Session

from app.features.crm.services.xero_oauth_service import XeroOAuthService
from app.observability import get_logger

logger = get_logger(__name__)

# Xero's limits are per connected tenant: 60 calls in any 60 seconds and 5,000 in any rolling 24 hours
# (https://developer.xero.com/documentation/guides/oauth2/limits/). We stay just under both.
_RATE_LIMIT_CALLS = 60
_RATE_LIMIT_WINDOW = 62  # slight buffer
_DAILY_LIMIT_CALLS = 4900
_DAILY_LIMIT_WINDOW = 24 * 60 * 60

# Retry config
_MAX_RETRIES = 3
_RETRY_BACKOFF = [2, 5, 10]
# A 429 whose Retry-After is longer than this is not waited out: the caller gets XeroRateLimitedError (the
# worker requeues the org's request for when Xero allows it). 10 s in a web request; the worker raises it to
# 60 s with ``inline_retry_after_cap`` for the length of a run.
_MAX_INLINE_RETRY_AFTER = 10
_inline_retry_after_cap: ContextVar[float] = ContextVar("xero_inline_retry_after_cap", default=_MAX_INLINE_RETRY_AFTER)

# Per-run call accounting for the sync worker's metrics (``xero_sync.api_calls`` / ``rate_limited``):
# the worker sets a dict here for the duration of one org's run; nothing else needs to.
_call_stats: ContextVar[dict | None] = ContextVar("xero_call_stats", default=None)


class XeroInsufficientScopeError(Exception):
    """Raised when the connected Xero token is missing required scopes."""


class XeroRateLimitedError(Exception):
    """Xero (or our own budget for the tenant) says no more calls for ``retry_after`` seconds."""

    def __init__(self, retry_after: float, message: str = "Xero rate limit reached"):
        super().__init__(message)
        self.retry_after = max(1.0, float(retry_after))


class XeroRateLimiter:
    """Rolling-window limits per Xero tenant: waits for a free slot in the minute window, and raises
    ``XeroRateLimitedError`` once the tenant's 24-hour budget is spent. Thread-safe; one per process.

    ``key`` is the Xero tenant id. ``None`` (no tenant known yet) is its own bucket.
    """

    def __init__(self):
        self._paused_until: dict = {}
        self._minute: dict = defaultdict(deque)
        self._day: dict = defaultdict(deque)
        self._lock = threading.Lock()

    def defer(self, key: str | None, seconds: float) -> None:
        with self._lock:
            self._paused_until[key] = max(self._paused_until.get(key, 0), time.monotonic() + seconds)

    def wait_if_needed(self, key: str | None = None) -> None:
        # Decide under the lock, sleep outside it: the limiter is shared by every request thread, and one
        # tenant waiting out its minute must never hold up another tenant's call.
        while True:
            with self._lock:
                now = time.monotonic()
                pause = self._paused_until.get(key, 0)
                if pause > now:
                    raise XeroRateLimitedError(pause - now)
                self._paused_until.pop(key, None)
                day = self._day[key]
                while day and now - day[0] > _DAILY_LIMIT_WINDOW:
                    day.popleft()
                if len(day) >= _DAILY_LIMIT_CALLS:
                    raise XeroRateLimitedError(_DAILY_LIMIT_WINDOW - (now - day[0]) + 1, "Xero daily call budget spent")
                minute = self._minute[key]
                # Drop timestamps older than the window
                while minute and now - minute[0] > _RATE_LIMIT_WINDOW:
                    minute.popleft()
                if len(minute) < _RATE_LIMIT_CALLS:
                    minute.append(now)
                    day.append(now)
                    return
                sleep_for = _RATE_LIMIT_WINDOW - (now - minute[0]) + 0.5
            logger.debug("Xero rate limit — sleeping %.1fs", sleep_for)
            time.sleep(max(sleep_for, 0.01))


_rate_limiter = XeroRateLimiter()


@contextmanager
def worker_call_context(stats: dict):
    """For the sync worker's run of one org: count calls and 429s into ``stats`` and allow waiting out a
    ``Retry-After`` of up to a minute. Web requests never enter this, so they keep the 10 s cap."""
    stats_token = _call_stats.set(stats)
    cap_token = _inline_retry_after_cap.set(60)
    try:
        yield stats
    finally:
        _inline_retry_after_cap.reset(cap_token)
        _call_stats.reset(stats_token)


def _count(name: str) -> None:
    stats = _call_stats.get()
    if stats is not None:
        stats[name] = stats.get(name, 0) + 1


def _retry_after_seconds(error: Exception) -> float | None:
    """Xero's ``Retry-After`` (seconds) on a 429, wherever the SDK put the headers."""
    for source in (getattr(error, "headers", None), getattr(getattr(error, "http_resp", None), "headers", None)):
        if source is None:
            continue
        try:
            items = dict(source.items()) if hasattr(source, "items") else dict(source)
        except Exception:
            continue
        for name, value in items.items():
            if str(name).lower() == "retry-after":
                try:
                    return max(0.0, float(str(value).strip()))
                except ValueError:
                    return None
    return None


class XeroAPIClient:
    """Provides high-level, paginated access to Xero Accounting API."""

    def __init__(self, db: Session, org_id: UUID, *, expected_tenant_id: str | None = None):
        self.db = db
        self.org_id = org_id
        self._oauth_service = XeroOAuthService(db)
        self._api_client = None
        self._xero_tenant_id: str | None = None
        self._expected_tenant_id = expected_tenant_id

    def _get_api_client(self):
        """Lazily build an authenticated xero-python api_client."""
        if self._api_client:
            return self._api_client

        from xero_python.api_client import ApiClient
        from xero_python.api_client.configuration import Configuration
        from xero_python.api_client.oauth2 import OAuth2Token

        expected = self._expected_tenant_id
        if expected is None:
            access_token, tenant_id = self._oauth_service.get_valid_token(self.org_id)
        else:
            access_token, tenant_id = self._oauth_service.get_valid_token(self.org_id, expected_tenant_id=expected)
        self._xero_tenant_id = tenant_id

        # The SDK's OAuth2Token is populated at request time via the getter.
        # We manage token storage and refresh ourselves, so the saver is a no-op.
        token_obj = OAuth2Token()
        _token_dict = {
            "access_token": access_token,
            "refresh_token": "",
            "token_type": "Bearer",
            "expires_in": 1800,
            "scope": "",
            "expires_at": None,
        }
        api_client = ApiClient(
            configuration=Configuration(oauth2_token=token_obj),
            oauth2_token_getter=lambda: _token_dict,
            oauth2_token_saver=lambda _: None,
        )
        self._api_client = api_client
        return api_client

    def _refresh_client(self) -> None:
        """Force token refresh and rebuild client."""
        self._api_client = None
        self._get_api_client()

    def _call_with_retry(self, fn, *args, **kwargs):
        """Execute fn(*args, **kwargs) with this tenant's rate limits and retry.

        A 429 waits at least Xero's ``Retry-After`` before trying again; one longer than a minute, or a
        429 that outlasts every retry, raises ``XeroRateLimitedError`` instead of holding the caller.
        """
        retry_after = None
        for attempt in range(_MAX_RETRIES):
            _rate_limiter.wait_if_needed(self._xero_tenant_id)
            _count("api_calls")
            try:
                return fn(*args, **kwargs)
            except Exception as e:
                code = _extract_status_code(e)

                if _is_insufficient_scope(e):
                    raise XeroInsufficientScopeError(
                        "The Xero connection does not allow this change. Reconnect Xero to update its permissions."
                    ) from e

                if code == 429:
                    _count("rate_limited")
                    retry_after = _retry_after_seconds(e)
                    if retry_after is not None and retry_after > _inline_retry_after_cap.get():
                        _rate_limiter.defer(self._xero_tenant_id, retry_after)
                        raise XeroRateLimitedError(retry_after) from e
                    if attempt == _MAX_RETRIES - 1:
                        delay = max(retry_after or 0, _RATE_LIMIT_WINDOW)
                        _rate_limiter.defer(self._xero_tenant_id, delay)
                        raise XeroRateLimitedError(delay) from e
                    wait = max(retry_after or 0, _RETRY_BACKOFF[min(attempt, len(_RETRY_BACKOFF) - 1)])
                    logger.warning("Xero 429 rate limit (attempt %d) — sleeping %ss", attempt + 1, wait)
                    time.sleep(wait)
                    continue

                if code == 401 and attempt == 0:
                    logger.info("Xero 401 — refreshing token and retrying")
                    self._refresh_client()
                    continue

                if code in (500, 503):
                    wait = _RETRY_BACKOFF[min(attempt, len(_RETRY_BACKOFF) - 1)]
                    logger.warning("Xero %s server error (attempt %d) — sleeping %ds", code, attempt + 1, wait)
                    time.sleep(wait)
                    continue

                raise

        raise RuntimeError("Xero API call failed after max retries")

    # ------------------------------------------------------------------
    # Contacts
    # ------------------------------------------------------------------

    def get_all_contacts(self, modified_after: datetime | None = None) -> list:
        """Return all contacts, paginating automatically."""
        from xero_python.accounting import AccountingApi

        api = AccountingApi(self._get_api_client())
        tenant_id = self._xero_tenant_id
        contacts = []
        page = 1

        kwargs: dict = {"include_archived": True}
        if modified_after:
            if modified_after.tzinfo is None:
                modified_after = modified_after.replace(tzinfo=UTC)
            kwargs["if_modified_since"] = modified_after

        while True:
            result = self._call_with_retry(api.get_contacts, tenant_id, page=page, **kwargs)
            batch = result.contacts or []
            contacts.extend(batch)
            logger.debug("Contacts page %d: %d records", page, len(batch))
            if len(batch) < 100:
                break
            page += 1

        return contacts

    def create_contact(self, fields: dict, *, idempotency_key: str | None = None):
        """Create a contact in Xero from Biz-E fields (see _contact_model) and return Xero's copy.

        The idempotency key makes a retried create (after a lost response) return the first
        contact instead of making a second one."""
        from xero_python.accounting import AccountingApi
        from xero_python.accounting.models import Contacts

        api = AccountingApi(self._get_api_client())
        payload = Contacts(contacts=[_contact_model(fields)])
        extra = {"idempotency_key": idempotency_key} if idempotency_key else {}
        result = self._call_with_retry(
            api.create_contacts, self._xero_tenant_id, payload, summarize_errors=False, **extra
        )
        return _first_contact(result)

    def update_contact(self, contact_xero_id: str, fields: dict):
        """Send changed Biz-E fields to an existing Xero contact and return Xero's copy.

        Only the fields given are sent, so Xero keeps anything Biz-E does not hold (other phone
        types, tax settings). Addresses go as both types Biz-E holds, every part included, so a
        changed postal address cannot blank the street one."""
        from xero_python.accounting import AccountingApi
        from xero_python.accounting.models import Contacts

        api = AccountingApi(self._get_api_client())
        payload = Contacts(contacts=[_contact_model(fields, contact_id=contact_xero_id)])
        result = self._call_with_retry(api.update_contact, self._xero_tenant_id, contact_xero_id, payload)
        return _first_contact(result)

    def get_contact_payment_terms(self, contact_xero_id: str) -> dict | None:
        """Fetch a single contact's payment terms from Xero."""
        from xero_python.accounting import AccountingApi

        api = AccountingApi(self._get_api_client())
        tenant_id = self._xero_tenant_id
        result = self._call_with_retry(api.get_contact, tenant_id, contact_xero_id)
        contacts = getattr(result, "contacts", None) or []
        if not contacts:
            return None
        contact = contacts[0]
        raw = getattr(contact, "payment_terms", None)
        return _normalise_payment_terms(raw)

    # ------------------------------------------------------------------
    # Invoices
    # ------------------------------------------------------------------

    def get_all_invoices(self, modified_after: datetime | None = None) -> list:
        """Return all ACCREC invoices, paginating automatically."""
        from xero_python.accounting import AccountingApi

        api = AccountingApi(self._get_api_client())
        tenant_id = self._xero_tenant_id
        invoices = []
        page = 1

        kwargs: dict = {"statuses": ["DRAFT", "SUBMITTED", "AUTHORISED", "PAID", "VOIDED", "DELETED"]}
        if modified_after:
            if modified_after.tzinfo is None:
                modified_after = modified_after.replace(tzinfo=UTC)
            kwargs["if_modified_since"] = modified_after

        while True:
            result = self._call_with_retry(api.get_invoices, tenant_id, page=page, where='Type=="ACCREC"', **kwargs)
            batch = result.invoices or []
            invoices.extend(batch)
            logger.debug("Invoices page %d: %d records", page, len(batch))
            if len(batch) < 100:
                break
            page += 1

        return invoices

    def get_base_currency(self) -> str:
        """The Xero organisation's base currency code, e.g. "NZD" (live-cogs 8.1b)."""
        from xero_python.accounting import AccountingApi

        api = AccountingApi(self._get_api_client())
        result = self._call_with_retry(api.get_organisations, self._xero_tenant_id)
        organisations = result.organisations or []
        if not organisations or organisations[0].base_currency is None:
            raise ValueError("Xero returned no base currency")
        currency = organisations[0].base_currency
        return str(getattr(currency, "value", currency))

    def get_accounts(self) -> list:
        """The whole chart of accounts (live-cogs 8.1b; needs accounting.settings.read)."""
        from xero_python.accounting import AccountingApi

        api = AccountingApi(self._get_api_client())
        result = self._call_with_retry(api.get_accounts, self._xero_tenant_id)
        return list(result.accounts or [])

    def get_bank_transactions(self, modified_after: datetime | None = None, from_date=None, to_date=None) -> list:
        """SPEND and RECEIVE bank transactions dated from ``from_date``, every status, all pages
        (live-cogs 8.1b; needs accounting.banktransactions.read)."""
        from xero_python.accounting import AccountingApi

        api = AccountingApi(self._get_api_client())
        where = '(Type=="SPEND" OR Type=="RECEIVE")'
        if from_date is not None:
            where += f" AND Date >= DateTime({from_date.year}, {from_date.month:02d}, {from_date.day:02d})"
        if to_date is not None:  # historical runs (8.1c-2)
            where += f" AND Date <= DateTime({to_date.year}, {to_date.month:02d}, {to_date.day:02d})"
        kwargs: dict = {"where": where}
        if modified_after:
            if modified_after.tzinfo is None:
                modified_after = modified_after.replace(tzinfo=UTC)
            kwargs["if_modified_since"] = modified_after
        transactions: list = []
        page = 1
        while True:
            result = self._call_with_retry(api.get_bank_transactions, self._xero_tenant_id, page=page, **kwargs)
            batch = result.bank_transactions or []
            transactions.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        return transactions

    def get_profit_and_loss(self, from_date, to_date) -> list:
        """The P&L report's top-level rows for [from_date, to_date] in the standard layout
        (live-cogs 8.1g; needs accounting.reports.profitandloss.read)."""
        from xero_python.accounting import AccountingApi

        api = AccountingApi(self._get_api_client())
        result = self._call_with_retry(
            api.get_report_profit_and_loss,
            self._xero_tenant_id,
            from_date=from_date,
            to_date=to_date,
            standard_layout=True,
        )
        reports = list(getattr(result, "reports", None) or [])
        if not reports:
            raise ValueError("Xero returned no profit and loss report")
        return list(reports[0].rows or [])

    def _purchase_where(self, base: str, from_date=None, to_date=None) -> str:
        where = base
        if from_date is not None:
            where += f" AND Date >= DateTime({from_date.year}, {from_date.month:02d}, {from_date.day:02d})"
        if to_date is not None:
            where += f" AND Date <= DateTime({to_date.year}, {to_date.month:02d}, {to_date.day:02d})"
        return where

    def _all_pages(self, method, attr: str, where: str, modified_after: datetime | None) -> list:
        kwargs: dict = {"where": where}
        if modified_after:
            if modified_after.tzinfo is None:
                modified_after = modified_after.replace(tzinfo=UTC)
            kwargs["if_modified_since"] = modified_after
        rows: list = []
        page = 1
        while True:
            result = self._call_with_retry(method, self._xero_tenant_id, page=page, **kwargs)
            batch = getattr(result, attr, None) or []
            rows.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        return rows

    def get_bills(self, modified_after: datetime | None = None, from_date=None, to_date=None) -> list:
        """ACCPAY invoices (bills) dated in the range, every status, all pages (live-cogs 8.1f-1)."""
        from xero_python.accounting import AccountingApi

        api = AccountingApi(self._get_api_client())
        where = self._purchase_where('Type=="ACCPAY"', from_date, to_date)
        return self._all_pages(api.get_invoices, "invoices", where, modified_after)

    def get_bill_credit_notes(self, modified_after: datetime | None = None, from_date=None, to_date=None) -> list:
        """ACCPAYCREDIT credit notes (supplier credits) dated in the range, all pages (8.1f-1)."""
        from xero_python.accounting import AccountingApi

        api = AccountingApi(self._get_api_client())
        where = self._purchase_where('Type=="ACCPAYCREDIT"', from_date, to_date)
        return self._all_pages(api.get_credit_notes, "credit_notes", where, modified_after)

    def fetch_all_credit_notes(self, modified_after: datetime | None = None) -> list:
        """Return all ACCRECCREDIT notes, with each page using the normal Xero retry policy."""
        from xero_python.accounting import AccountingApi

        api = AccountingApi(self._get_api_client())
        tenant_id = self._xero_tenant_id
        credit_notes = []
        page = 1
        kwargs: dict = {"where": 'Type=="ACCRECCREDIT"'}
        if modified_after:
            if modified_after.tzinfo is None:
                modified_after = modified_after.replace(tzinfo=UTC)
            kwargs["if_modified_since"] = modified_after

        while True:
            result = self._call_with_retry(api.get_credit_notes, tenant_id, page=page, **kwargs)
            batch = getattr(result, "credit_notes", None) or []
            credit_notes.extend(batch)
            logger.debug("Credit notes page %d: %d records", page, len(batch))
            if len(batch) < 100:
                break
            page += 1

        return credit_notes

    def fetch_credit_notes_by_ids(self, credit_note_ids: list[str]) -> list:
        """Fetch selected sales credit notes in bounded ID-filtered requests."""
        from xero_python.accounting import AccountingApi

        api = AccountingApi(self._get_api_client())
        tenant_id = self._xero_tenant_id
        credit_notes = []
        for start in range(0, len(credit_note_ids), 40):
            batch = credit_note_ids[start : start + 40]
            if not batch:
                continue
            # Same filter grammar as the other where clauses here: == comparisons, upper-case AND/OR,
            # Guid("...") for an ID (Xero's documented form).
            ids_filter = " OR ".join(f'CreditNoteID==Guid("{credit_note_id}")' for credit_note_id in batch)
            where = f'Type=="ACCRECCREDIT" AND ({ids_filter})'
            result = self._call_with_retry(api.get_credit_notes, tenant_id, where=where, page=1)
            credit_notes.extend(getattr(result, "credit_notes", None) or [])
        return credit_notes

    def create_invoice(
        self,
        *,
        contact_xero_id: str,
        invoice_date: date,
        due_date: date | None,
        line_items: list[dict],
        status: str = "DRAFT",
    ):
        """Create an ACCREC invoice in Xero and return the created invoice model."""
        from xero_python.accounting import AccountingApi
        from xero_python.accounting.models import Contact, Invoice, Invoices, LineItem

        api = AccountingApi(self._get_api_client())
        tenant_id = self._xero_tenant_id

        invoice_status = (status or "DRAFT").strip().upper()
        if invoice_status not in {"DRAFT", "AUTHORISED"}:
            raise ValueError("status must be DRAFT or AUTHORISED")

        li_models = []
        for item in line_items:
            li_models.append(
                LineItem(
                    description=item.get("description"),
                    item_code=item.get("item_code"),
                    quantity=item.get("quantity"),
                    unit_amount=item.get("unit_amount"),
                    tax_type=item.get("tax_type"),
                    account_code=item.get("account_code"),
                )
            )

        invoice_model = Invoice(
            type="ACCREC",
            status=invoice_status,
            contact=Contact(contact_id=contact_xero_id),
            date=invoice_date,
            due_date=due_date,
            line_items=li_models,
        )
        payload = Invoices(invoices=[invoice_model])
        # One key for every attempt below: a 5xx can arrive after Xero made the invoice, and the
        # retry must return that invoice rather than make a second one.
        idempotency_key = f"bize-invoice-{uuid4()}"

        def _create():
            try:
                return api.create_invoices(
                    tenant_id, invoices=payload, summarize_errors=False, idempotency_key=idempotency_key
                )
            except TypeError:
                return api.create_invoices(tenant_id, payload, summarize_errors=False, idempotency_key=idempotency_key)

        result = self._call_with_retry(_create)
        invoices = getattr(result, "invoices", None) or []
        if not invoices:
            raise RuntimeError("Xero did not return a created invoice")
        invoice = invoices[0]
        # With summarize_errors=False Xero answers 200 for an invoice it refused, carrying the
        # reasons on the invoice itself.
        errors = getattr(invoice, "validation_errors", None) or []
        if errors:
            raise ValueError("; ".join(str(getattr(error, "message", error)) for error in errors))
        return invoice

    def authorise_invoice(self, *, xero_invoice_id: str):
        """Authorise an existing ACCREC invoice in Xero."""
        from xero_python.accounting import AccountingApi
        from xero_python.accounting.models import Invoice, Invoices

        api = AccountingApi(self._get_api_client())
        tenant_id = self._xero_tenant_id

        payload = Invoices(invoices=[Invoice(status="AUTHORISED")])

        def _authorise():
            try:
                return api.update_invoice(tenant_id, xero_invoice_id, invoices=payload)
            except TypeError:
                return api.update_invoice(tenant_id, xero_invoice_id, payload)

        result = self._call_with_retry(_authorise)
        invoices = getattr(result, "invoices", None) or []
        if not invoices:
            raise RuntimeError("Xero did not return an updated invoice")
        return invoices[0]

    def get_invoice_pdf(self, *, xero_invoice_id: str) -> bytes:
        """Fetch an invoice PDF from Xero."""
        live_type = None
        live_status = None
        try:
            inv = self.get_invoice_by_id(xero_invoice_id=xero_invoice_id)
            live_type = inv.get("type")
            live_status = inv.get("status")
        except Exception:
            pass

        if live_type and live_type != "ACCREC":
            raise ValueError(f"Xero only renders ACCREC invoices as PDF via API (this invoice type is {live_type}).")
        if live_status and live_status not in {"SUBMITTED", "AUTHORISED", "PAID"}:
            raise ValueError(
                f"Xero does not render PDF for invoice status {live_status}. Use SUBMITTED, AUTHORISED, or PAID."
            )
        access_token, tenant_id = self._oauth_service.get_valid_token(self.org_id)
        headers = {
            "Authorization": f"Bearer {access_token}",
            "xero-tenant-id": tenant_id,
            "Accept": "application/pdf",
        }

        # Xero supports PDF rendering via the invoice resource when Accept=application/pdf.
        # Some tenants/docs also reference /pdf, so keep that as a fallback.
        primary_url = f"https://api.xero.com/api.xro/2.0/Invoices/{xero_invoice_id}"
        fallback_url = f"{primary_url}/pdf"
        last_response = None
        for url in (primary_url, fallback_url):
            response = requests.get(url, headers=headers, timeout=20)
            last_response = response
            if response.status_code >= 400:
                # Try fallback only when endpoint shape might be unsupported.
                if response.status_code == 404 and url == primary_url:
                    continue
                detail = _extract_json_error_message(response.content)
                if detail:
                    raise ValueError(detail)
                raise ValueError(f"Xero PDF request failed ({response.status_code})")

            raw = _parse_pdf_bytes_or_none(response.content)
            if raw is not None:
                return raw

            # If we got a non-PDF success from the primary endpoint, try /pdf once.
            if url == primary_url:
                continue

        detail = _extract_json_error_message(last_response.content if last_response is not None else b"")
        if detail:
            raise ValueError(detail)
        raise ValueError(
            "Xero returned non-PDF content for this invoice. "
            f"(type={live_type or 'unknown'}, status={live_status or 'unknown'}). "
            "Sync and retry."
        )

    def get_invoice_by_id(self, *, xero_invoice_id: str) -> dict:
        """Fetch a single invoice from Xero and return key metadata."""
        from xero_python.accounting import AccountingApi

        api = AccountingApi(self._get_api_client())
        tenant_id = self._xero_tenant_id
        result = self._call_with_retry(api.get_invoice, tenant_id, xero_invoice_id)
        rows = getattr(result, "invoices", None) or []
        if not rows:
            raise ValueError("Xero did not return this invoice.")
        row = rows[0]
        return {
            "invoice_id": getattr(row, "invoice_id", None),
            "invoice_number": getattr(row, "invoice_number", None),
            "type": str(getattr(row, "type", "") or "").upper() or None,
            "status": str(getattr(row, "status", "") or "").upper() or None,
        }

    def get_online_invoice_url(self, *, xero_invoice_id: str) -> str:
        """Fetch Xero online invoice URL for live viewing."""
        from xero_python.accounting import AccountingApi

        api = AccountingApi(self._get_api_client())
        tenant_id = self._xero_tenant_id
        payload = self._call_with_retry(api.get_online_invoice, tenant_id, xero_invoice_id)

        # xero-python may return OnlineInvoice, OnlineInvoices, dicts, or lists.
        for attr in ("online_invoice_url", "url", "online_url"):
            val = getattr(payload, attr, None)
            if isinstance(val, str) and val.strip():
                return val.strip()

        online_rows = getattr(payload, "online_invoices", None)
        if isinstance(online_rows, list):
            for row in online_rows:
                val = getattr(row, "online_invoice_url", None)
                if isinstance(val, str) and val.strip():
                    return val.strip()
                if isinstance(row, dict):
                    for key in ("online_invoice_url", "OnlineInvoiceUrl", "url", "Url"):
                        dval = row.get(key)
                        if isinstance(dval, str) and dval.strip():
                            return dval.strip()

        if isinstance(payload, dict):
            nested = payload.get("OnlineInvoices") or payload.get("online_invoices")
            if isinstance(nested, list):
                for row in nested:
                    if not isinstance(row, dict):
                        continue
                    for key in ("online_invoice_url", "OnlineInvoiceUrl", "url", "Url"):
                        val = row.get(key)
                        if isinstance(val, str) and val.strip():
                            return val.strip()
            for key in ("online_invoice_url", "OnlineInvoiceUrl", "url", "Url"):
                val = payload.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()

        if isinstance(payload, list):
            for row in payload:
                if isinstance(row, dict):
                    for key in ("online_invoice_url", "OnlineInvoiceUrl", "url", "Url"):
                        val = row.get(key)
                        if isinstance(val, str) and val.strip():
                            return val.strip()

        raise ValueError("Xero did not return an online invoice URL for this invoice.")


def _contact_model(fields: dict, contact_id: str | None = None):
    """A xero-python Contact carrying only the given fields. An empty string clears a field in
    Xero; a key that is absent leaves Xero's value alone."""
    from xero_python.accounting.models import Address, Contact, Phone

    kwargs = {key: fields[key] for key in ("name", "first_name", "last_name", "email_address") if key in fields}
    if "phone_number" in fields:
        kwargs["phones"] = [Phone(phone_type="DEFAULT", phone_number=fields["phone_number"] or "")]
    if fields.get("addresses"):
        kwargs["addresses"] = [
            Address(
                address_type=item["type"],
                address_line1=item.get("line1") or "",
                address_line2=item.get("line2") or "",
                address_line3=item.get("line3") or "",
                address_line4=item.get("line4") or "",
                city=item.get("city") or "",
                region=item.get("region") or "",
                postal_code=item.get("postal_code") or "",
                country=item.get("country") or "",
                attention_to=item.get("attention_to") or "",
            )
            for item in fields["addresses"]
        ]
    if contact_id:
        kwargs["contact_id"] = contact_id
    return Contact(**kwargs)


def _first_contact(result):
    contacts = getattr(result, "contacts", None) or []
    if not contacts:
        raise RuntimeError("Xero did not return the contact")
    contact = contacts[0]
    errors = getattr(contact, "validation_errors", None) or []
    if errors:
        raise ValueError("; ".join(str(getattr(error, "message", error)) for error in errors))
    return contact


def _normalise_payment_terms(raw) -> dict | None:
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


def _extract_status_code(error: Exception) -> int | None:
    for attr in ("status", "status_code", "statusCode", "code"):
        val = getattr(error, attr, None)
        if isinstance(val, int):
            return val
        if isinstance(val, str) and val.isdigit():
            return int(val)
    http_resp = getattr(error, "http_resp", None)
    if http_resp is not None:
        val = getattr(http_resp, "status", None)
        if isinstance(val, int):
            return val
    resp = getattr(error, "response", None)
    if resp is not None:
        val = getattr(resp, "status_code", None)
        if isinstance(val, int):
            return val
    return None


def _is_insufficient_scope(error: Exception) -> bool:
    text = str(error).lower()
    if "insufficient_scope" in text:
        return True
    http_resp = getattr(error, "http_resp", None)
    if http_resp is not None:
        headers = getattr(http_resp, "headers", None)
        if headers:
            try:
                for key, value in headers.items():
                    if str(key).lower() == "www-authenticate" and "insufficient_scope" in str(value).lower():
                        return True
            except Exception:
                pass
    return False


def _coerce_pdf_bytes(payload) -> bytes:
    if isinstance(payload, bytes | bytearray):
        return bytes(payload)

    data_attr = getattr(payload, "data", None)
    if isinstance(data_attr, bytes | bytearray):
        return bytes(data_attr)
    if isinstance(data_attr, str):
        return _string_to_bytes(data_attr)

    read_fn = getattr(payload, "read", None)
    if callable(read_fn):
        try:
            read_value = read_fn()
            if isinstance(read_value, bytes | bytearray):
                return bytes(read_value)
            if isinstance(read_value, str):
                return _string_to_bytes(read_value)
        except Exception:
            pass

    if isinstance(payload, str):
        return _string_to_bytes(payload)

    raise RuntimeError("Xero did not return invoice PDF content")


def _parse_pdf_payload_or_none(payload) -> bytes | None:
    raw = _coerce_pdf_bytes(payload)
    return _parse_pdf_bytes_or_none(raw)


def _parse_pdf_bytes_or_none(raw: bytes) -> bytes | None:
    if raw.startswith(b"\x1f\x8b"):
        try:
            raw = gzip.decompress(raw)
        except Exception:
            pass
    sig = raw.find(b"%PDF")
    if sig != -1:
        return raw[sig:]
    return None


def _string_to_bytes(value: str) -> bytes:
    text = value.strip()
    if text.startswith("{") and text.endswith("}"):
        return text.encode("utf-8")

    try:
        decoded = base64.b64decode(text, validate=True)
        if decoded:
            return decoded
    except (ValueError, binascii.Error):
        pass

    # Latin-1 preserves byte values 0-255 for text-like binary payloads.
    return value.encode("latin-1", errors="ignore")


def _extract_json_error_message(raw: bytes) -> str | None:
    try:
        text = raw.decode("utf-8")
    except Exception:
        return None
    text = text.strip()
    if not (text.startswith("{") and text.endswith("}")):
        return None
    try:
        parsed = json.loads(text)
    except Exception:
        return None
    if not isinstance(parsed, dict):
        return None
    for key in ("Message", "message", "Detail", "detail", "Title", "title", "error"):
        val = parsed.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    elements = parsed.get("Elements")
    if isinstance(elements, list):
        for elem in elements:
            if not isinstance(elem, dict):
                continue
            for key in ("ValidationErrors", "validationErrors"):
                errs = elem.get(key)
                if isinstance(errs, list):
                    for err in errs:
                        if not isinstance(err, dict):
                            continue
                        msg = err.get("Message") or err.get("message")
                        if isinstance(msg, str) and msg.strip():
                            return msg.strip()
    return "Unable to render invoice PDF from Xero."


def _extract_exception_error_message(exc: Exception) -> str | None:
    http_resp = getattr(exc, "http_resp", None)
    if http_resp is None:
        return None
    data = getattr(http_resp, "data", None)
    if isinstance(data, bytes):
        return _extract_json_error_message(data)
    if isinstance(data, str):
        return _extract_json_error_message(data.encode("utf-8", errors="ignore"))
    return None
