"""Sales contacts created and edited in biz-e, and sending them to Xero.

Every Xero contact is pulled into Sales by XeroSyncService. This module covers the other
direction:

- A contact created in biz-e (``source="bize"``) lives only in biz-e until its Xero sync is on:
  its own ``sync_to_xero``, or the Sales default (``SalesTraceabilityConfig.sync_contacts_to_xero``)
  when it has no choice of its own. Turning sync on sends it to Xero; after that, edits follow.
- A contact that is in Xero (pulled from Xero, or a biz-e contact already sent) has its biz-e
  edits sent back to Xero, unless it is a biz-e contact whose sync has been turned off.

The local save always commits first. A failed send never loses an edit: it is recorded on the
contact (``xero_push_status="failed"`` with the reason) for the page to show with a retry, and
the Xero pull leaves those fields alone until a send succeeds (see XeroSyncService).
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.backend.event_writer import EventWriter
from app.core.utils.time import utc_now
from app.features.crm.models.sales_traceability_config import SalesTraceabilityConfig
from app.features.crm.models.xero_contact import XeroContact
from app.features.crm.repositories.customer_link_repo import (
    CustomerLinkRepository,
    set_xero_identity,
    xero_id_in,
)
from app.features.crm.repositories.xero_contact_repo import XeroContactRepository
from app.features.crm.repositories.xero_tenant_repo import XeroTenantRepository
from app.features.crm.repositories.xero_token_repo import XeroTokenRepository
from app.observability import get_logger

logger = get_logger(__name__)

# The contact details biz-e edits and sends to Xero, with their length limits (Xero's own
# limits for name and email; the column sizes for the rest).
EDITABLE_FIELDS: dict[str, int] = {
    "name": 255,
    "first_name": 255,
    "last_name": 255,
    "email_address": 255,
    "phone_number": 50,
}
# Xero's two address types, and the parts of each biz-e keeps (Xero's own length limits).
ADDRESS_TYPES = ("POBOX", "STREET")
ADDRESS_PARTS: dict[str, int] = {
    "line1": 500,
    "line2": 500,
    "line3": 500,
    "line4": 500,
    "city": 255,
    "region": 255,
    "postal_code": 50,
    "country": 50,
    "attention_to": 255,
}
# Everything biz-e sends to Xero for a contact: the text details plus its addresses.
SYNCED_FIELDS: tuple[str, ...] = (*EDITABLE_FIELDS, "addresses")
CONTACT_WRITE_SCOPE = "accounting.contacts"


class ContactNotFoundError(LookupError):
    pass


class ContactSyncService:
    def __init__(self, db: Session):
        self.db = db
        self.contact_repo = XeroContactRepository(db)
        self.tenant_repo = XeroTenantRepository(db)
        self.token_repo = XeroTokenRepository(db)

    # ------------------------------------------------------------------
    # The Sales default
    # ------------------------------------------------------------------

    def sync_default(self, org_id: UUID) -> bool:
        row = self._config(org_id)
        return bool(row and row.sync_contacts_to_xero)

    def settings(self, org_id: UUID) -> dict[str, Any]:
        return {"sync_contacts_to_xero": self.sync_default(org_id), "xero": self.connection(org_id)}

    def set_sync_default(self, org_id: UUID, enabled: bool, *, actor_id: UUID | None = None) -> dict[str, Any]:
        """Turn the Sales default on or off. Turning it on sends every biz-e contact that follows
        the default and is not yet in Xero; the result says how many went and how many failed."""
        row = self._config(org_id)
        before = bool(row and row.sync_contacts_to_xero)
        if row is None:
            row = SalesTraceabilityConfig(org_id=org_id)
            self.db.add(row)
        row.sync_contacts_to_xero = bool(enabled)
        self.db.flush()
        if before != bool(enabled):
            self._emit(
                org_id,
                "crm_contact_sync_default.updated",
                "crm_traceability_config",
                row.id,
                {"sync_contacts_to_xero": bool(enabled)},
                {"sync_contacts_to_xero": {"before": before, "after": bool(enabled)}},
                actor_id,
            )
        self.db.commit()
        sent = failed = 0
        if enabled:
            waiting = (
                self.db.query(XeroContact)
                .filter(
                    XeroContact.org_id == org_id,
                    XeroContact.source == "bize",
                    XeroContact.sync_to_xero.is_(None),
                    XeroContact.xero_contact_id.is_(None) | XeroContact.xero_kept_fields.isnot(None),
                )
                .order_by(XeroContact.name)
                .all()
            )
            for contact in waiting:
                if self._push(org_id, contact, actor_id=actor_id):
                    sent += 1
                else:
                    failed += 1
        return {**self.settings(org_id), "sent": sent, "failed": failed}

    # ------------------------------------------------------------------
    # One contact
    # ------------------------------------------------------------------

    def effective_sync(self, contact: XeroContact, default: bool | None = None) -> bool:
        """Whether biz-e sends this contact's changes to Xero."""
        if contact.source != "bize":
            return True
        if contact.sync_to_xero is not None:
            return bool(contact.sync_to_xero)
        return self.sync_default(contact.org_id) if default is None else default

    def describe(self, contact: XeroContact, default: bool | None = None) -> dict[str, Any]:
        """The contact's Xero state as the Sales pages show it."""
        effective = self.effective_sync(contact, default)
        return {
            "source": contact.source,
            "in_xero": bool(contact.xero_contact_id),
            "sync_to_xero": contact.sync_to_xero,
            "follows_default": contact.source == "bize" and contact.sync_to_xero is None,
            "syncs": effective,
            "push_status": contact.xero_push_status,
            "push_error": contact.xero_push_error,
            "pushed_at": contact.xero_pushed_at.isoformat() if contact.xero_pushed_at else None,
        }

    def create_contact(
        self, org_id: UUID, data: dict[str, Any], *, actor_id: UUID | None = None
    ) -> tuple[XeroContact, dict[str, Any]]:
        fields = _clean_fields(data, require_name=True)
        if "addresses" in data:
            fields["addresses"] = _clean_addresses(data["addresses"], None)
        self._refuse_duplicate_name(org_id, fields["name"])
        sync_choice = data.get("sync_to_xero")
        if sync_choice is not None and not isinstance(sync_choice, bool):
            raise ValueError("sync_to_xero must be true, false or null")
        contact = XeroContact(
            org_id=org_id,
            source="bize",
            sync_to_xero=sync_choice,
            is_customer=True,
            is_supplier=False,
            **fields,
        )
        self.db.add(contact)
        self.db.flush()
        self._emit(org_id, "crm_contact.created", "crm_contact", contact.id, _snapshot(contact), None, actor_id)
        self.db.commit()
        if self.effective_sync(contact):
            contact = self._push_and_reload(org_id, contact, actor_id=actor_id)
        return contact, self.describe(contact)

    def update_contact(
        self, org_id: UUID, contact_id: UUID, data: dict[str, Any], *, actor_id: UUID | None = None
    ) -> tuple[XeroContact, dict[str, Any], dict[str, Any]]:
        """Save edited details; send the changed ones to Xero when this contact syncs.
        Returns the contact, its Xero state, and the fields that changed."""
        fields = _clean_fields(data, require_name=False)
        # Locked: linking this customer to a Xero contact (customer_identity) can't remove it meanwhile.
        contact = self._get(org_id, contact_id, lock=True)
        if "addresses" in data:
            fields["addresses"] = _clean_addresses(data["addresses"], contact.addresses)
        if "name" in fields and fields["name"].casefold() != (contact.name or "").casefold():
            self._refuse_duplicate_name(org_id, fields["name"], exclude=contact.id)
        before = _snapshot(contact)
        # Xero is behind on more than this edit when it has never had the contact, or a send
        # failed (or never finished): send everything then, or the pull undoes what it missed.
        send_all = (
            not contact.xero_contact_id
            or contact.xero_push_status in ("pending", "failed")
            or bool(contact.xero_kept_fields)
        )
        changed = {key: value for key, value in fields.items() if _current(contact, key) != value}
        for key, value in changed.items():
            setattr(contact, key, value)
        if changed:
            contact.updated_at = utc_now()
            self._emit(
                org_id,
                "crm_contact.updated",
                "crm_contact",
                contact.id,
                _snapshot(contact),
                {key: {"before": before.get(key), "after": value} for key, value in changed.items()},
                actor_id,
            )
            if self.effective_sync(contact):
                # Marked before the send so a pull that lands mid-send keeps these edits.
                contact.xero_push_status = "pending"
            elif contact.xero_contact_id:
                # It isn't sent, so Xero still has the old details: the next pull must not bring them back.
                contact.xero_kept_fields = sorted({*(contact.xero_kept_fields or []), *changed})
        self.db.commit()
        if changed and self.effective_sync(contact):
            fields_to_send = None if send_all else list(changed)
            contact = self._push_and_reload(org_id, contact, fields=fields_to_send, actor_id=actor_id)
        return contact, self.describe(contact), changed

    def set_contact_sync(
        self, org_id: UUID, contact_id: UUID, choice: bool | None, *, actor_id: UUID | None = None
    ) -> tuple[XeroContact, dict[str, Any]]:
        """A biz-e contact's own Xero sync choice; None follows the Sales default."""
        if choice is not None and not isinstance(choice, bool):
            raise ValueError("sync_to_xero must be true, false or null")
        contact = self._get(org_id, contact_id, lock=True)
        if contact.source != "bize":
            raise ValueError("Contacts from Xero always stay in step with Xero")
        before = contact.sync_to_xero
        contact.sync_to_xero = choice
        if before != choice:
            self._emit(
                org_id,
                "crm_contact.xero_sync_changed",
                "crm_contact",
                contact.id,
                {"sync_to_xero": choice},
                {"sync_to_xero": {"before": before, "after": choice}},
                actor_id,
            )
        self.db.commit()
        behind = not contact.xero_contact_id or contact.xero_push_status == "failed" or contact.xero_kept_fields
        if self.effective_sync(contact) and behind:
            contact = self._push_and_reload(org_id, contact, actor_id=actor_id)
        return contact, self.describe(contact)

    def retry(self, org_id: UUID, contact_id: UUID, *, actor_id: UUID | None = None):
        contact = self._get(org_id, contact_id)
        if not self.effective_sync(contact):
            raise ValueError("Turn on Xero sync for this contact first")
        contact = self._push_and_reload(org_id, contact, actor_id=actor_id)
        return contact, self.describe(contact)

    def needs_link(self, contact: XeroContact) -> bool:
        """Xero is connected, and this customer has no contact in that Xero organisation."""
        tenant = self.tenant_repo.get_connected(contact.org_id)
        return tenant is not None and not xero_id_in(self.db, contact, tenant.xero_tenant_id)

    def create_in_xero(
        self, org_id: UUID, contact_id: UUID, *, actor_id: UUID | None = None
    ) -> tuple[XeroContact, str | None]:
        """Send this one customer to Xero because somebody asked (SALES-NX-IDENTITY), whatever its own sync
        choice, which stays as it is. Returns the contact and, when it didn't get there, why."""
        contact = self._get(org_id, contact_id)
        tenant = self.tenant_repo.get_connected(org_id)
        if tenant is not None and xero_id_in(self.db, contact, tenant.xero_tenant_id):
            return contact, None
        contact = self._push_and_reload(
            org_id, contact, actor_id=actor_id, new_in=tenant.xero_tenant_id if tenant else None
        )
        return contact, contact.xero_push_error if contact.xero_push_status == "failed" else None

    # ------------------------------------------------------------------
    # The Xero connection
    # ------------------------------------------------------------------

    def connection(self, org_id: UUID) -> dict[str, Any]:
        tenant = self.tenant_repo.get_connected(org_id)
        token = self.token_repo.get(org_id) if tenant else None
        scopes = (token.scopes or "").split() if token else []
        # Tokens stored before scopes were recorded have none listed; Xero decides on the call.
        can_write = bool(tenant) and (not scopes or CONTACT_WRITE_SCOPE in scopes)
        return {
            "connected": bool(tenant),
            "tenant_name": tenant.xero_tenant_name if tenant else None,
            "can_write_contacts": can_write,
        }

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _push_and_reload(self, org_id: UUID, contact: XeroContact, **options) -> XeroContact:
        """Send it, and return the customer as it is now: it may have been linked to another meanwhile."""
        contact_id = contact.id
        self._push(org_id, contact, **options)
        return self._get(org_id, contact_id)

    def _push(
        self,
        org_id: UUID,
        contact: XeroContact,
        *,
        fields: list[str] | None = None,
        actor_id: UUID | None = None,
        new_in: str | None = None,
    ) -> bool:
        """Send the contact to Xero: create it, or send the given fields (all editable fields when
        none are given, as after a failed send). Records the outcome; never raises.

        ``new_in``: a customer known in another Xero organisation is created in this one only when
        somebody asked for that; an ordinary edit never does it."""
        from app.features.crm.services.xero_api_client import (
            XeroAPIClient,
            XeroInsufficientScopeError,
            _extract_exception_error_message,
        )
        from app.features.crm.services.xero_oauth_service import XeroTokenExpiredError

        tenant = self.tenant_repo.get_connected(org_id)
        error: str | None = None
        result = xero_id = None
        if tenant is None:
            error = "Xero is not connected. Connect Xero in Sales settings, then try again."
        elif not self.connection(org_id)["can_write_contacts"]:
            error = "The Xero connection only allows reading contacts. Reconnect Xero, then try again."
        elif (
            contact.xero_contact_id
            and new_in != tenant.xero_tenant_id
            and not xero_id_in(self.db, contact, tenant.xero_tenant_id)
        ):
            error = "This customer is in another Xero organisation. Link them to a contact in the connected one."
        else:
            xero_id = xero_id_in(self.db, contact, tenant.xero_tenant_id)
            payload = {key: getattr(contact, key) or "" for key in (fields or EDITABLE_FIELDS)}
            if fields is None or "addresses" in fields:
                payload["addresses"] = _addresses(contact.addresses)
            payload["name"] = contact.name
            try:
                client = XeroAPIClient(self.db, org_id, expected_tenant_id=tenant.xero_tenant_id)
                if xero_id:
                    result = client.update_contact(xero_id, payload)
                else:
                    key = f"bize-contact-{contact.id}"
                    if contact.xero_contact_id:  # already in another Xero organisation
                        key = f"{key}-{tenant.xero_tenant_id}"
                    result = client.create_contact(payload, idempotency_key=key)
            except XeroInsufficientScopeError:
                error = "The Xero connection only allows reading contacts. Reconnect Xero, then try again."
            except XeroTokenExpiredError:
                error = "The Xero connection has expired. Reconnect Xero, then try again."
            except ValueError as exc:  # Xero's validation errors, e.g. a name already in use there
                error = f"Xero refused the contact: {exc}"
            except Exception as exc:  # noqa: BLE001 - recorded on the contact for a retry
                error = _extract_exception_error_message(exc) or "Xero could not be reached."
                logger.warning("crm_contact_xero_push_failed", org_id=str(org_id), contact_id=str(contact.id))

        if result is not None and not xero_id:
            from app.features.crm.services.customer_identity import CustomerIdentityService

            CustomerIdentityService(self.db).lock_billing_of_created(org_id, contact.id, str(result.contact_id))
        # The request can take seconds. Read the row again, locked: somebody may have linked it meanwhile.
        if self._find(org_id, contact.id, lock=True) is None:
            # Folded into another customer, with every edit saved before the request. Nothing to record here.
            self.db.expunge(contact)
            self.db.commit()
            return error is None
        if error is None and result is not None and not xero_id:
            error = self._record_created(org_id, contact, tenant.xero_tenant_id, str(result.contact_id), actor_id)
        if error is None and result is not None:
            if getattr(result, "updated_date_utc", None):
                contact.xero_updated_at = result.updated_date_utc
            contact.xero_push_status = "synced"
            contact.xero_push_error = None
            if fields is None:
                contact.xero_kept_fields = None
            contact.xero_pushed_at = utc_now()
            contact.last_synced_at = contact.xero_pushed_at
            event = "crm_contact.sent_to_xero"
        else:
            contact.xero_push_status = "failed"
            contact.xero_push_error = error
            event = "crm_contact.xero_send_failed"
        self._emit(
            org_id,
            event,
            "crm_contact",
            contact.id,
            {"xero_contact_id": contact.xero_contact_id, "error": contact.xero_push_error, "fields": fields},
            None,
            actor_id,
        )
        self.db.commit()
        return error is None

    def _record_created(self, org_id, contact, tenant_id, xero_contact_id, actor_id) -> str | None:
        """Keep the id Xero gave a contact it just made. A sync may have brought that contact in already
        (the reply came late, or this is a retry): then that copy is folded into this customer. Returns
        the reason when neither can be done now; a retry gets the same contact back from Xero.

        Somebody may have linked the customer to another contact while Xero was making this one. Their link
        stands: ``contact`` was read again under its row lock, which linking takes too. The new contact is
        then a spare in Xero, and the log and the customer's history say which."""
        from app.features.crm.services.customer_identity import CustomerIdentityService, IdentityError

        busy = "Xero has this customer, but a sync is running. Try again in a moment."
        linked = xero_id_in(self.db, contact, tenant_id)
        if linked is not None:
            if linked != xero_contact_id:
                logger.warning("crm_contact_spare_in_xero", org_id=str(org_id), contact_id=str(contact.id))
                payload = {"spare_xero_contact_id": xero_contact_id}
                self._emit(org_id, "crm_contact.spare_in_xero", "crm_contact", contact.id, payload, None, actor_id)
            return None
        try:
            if CustomerIdentityService(self.db).adopt_created(org_id, contact, xero_contact_id, actor_id=actor_id):
                return None
            with self.db.begin_nested():
                set_xero_identity(self.db, contact, tenant_id, xero_contact_id)
        except IdentityError as exc:
            return busy if exc.code == "sync_running" else exc.message
        except IntegrityError:  # a sync brought it in between the check and the save
            self.db.refresh(contact)
            return busy
        return None

    def _config(self, org_id: UUID) -> SalesTraceabilityConfig | None:
        return self.db.query(SalesTraceabilityConfig).filter(SalesTraceabilityConfig.org_id == org_id).first()

    def _find(self, org_id: UUID, contact_id: UUID, *, lock: bool = False) -> XeroContact | None:
        if not lock:
            return self.contact_repo.get_by_id(contact_id, org_id)
        return (
            self.db.query(XeroContact)
            .filter(XeroContact.org_id == org_id, XeroContact.id == contact_id)
            .with_for_update()
            .populate_existing()
            .one_or_none()
        )

    def _get(self, org_id: UUID, contact_id: UUID, *, lock: bool = False) -> XeroContact:
        """The customer; an id that was folded into another customer (a page left open) finds that one."""
        contact = self._find(org_id, contact_id, lock=lock)
        if contact is None:
            link = CustomerLinkRepository(self.db).for_folded(org_id, contact_id)
            contact = self._find(org_id, link.contact_id, lock=lock) if link is not None else None
        if contact is None:
            logger.warning(
                "access_denied",
                reason="contact_id_not_found_or_cross_org",
                feature="crm",
                org_id=str(org_id),
                ref_kind="contact_id",
                ref_id=str(contact_id),
            )
            raise ContactNotFoundError("Customer not found")
        return contact

    def _refuse_duplicate_name(self, org_id: UUID, name: str, exclude: UUID | None = None) -> None:
        # Xero refuses two contacts with the same name, so biz-e does too.
        # nosemgrep: name-as-identifier-filter -- uniqueness check: Xero refuses two contacts with one name
        query = self.db.query(XeroContact.id).filter(
            XeroContact.org_id == org_id, func.lower(XeroContact.name) == name.casefold()
        )
        if exclude is not None:
            query = query.filter(XeroContact.id != exclude)
        if query.first() is not None:
            raise ValueError(f"A contact called {name} already exists")

    def _emit(self, org_id, event_type, entity_type, entity_id, payload, diff, actor_id) -> None:
        EventWriter(self.db, org_id).emit(
            event_type=event_type,
            entity_type=entity_type,
            entity_id=entity_id,
            payload=payload,
            diff=diff,
            actor_id=actor_id,
        )


def _clean_fields(data: dict[str, Any], *, require_name: bool) -> dict[str, str | None]:
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    unknown = set(data) - set(EDITABLE_FIELDS) - {"sync_to_xero", "addresses"}
    if unknown:
        raise ValueError("Unknown field(s): " + ", ".join(sorted(unknown)))
    fields: dict[str, str | None] = {}
    for key, limit in EDITABLE_FIELDS.items():
        if key not in data:
            continue
        value = data[key]
        if value is not None and not isinstance(value, str):
            raise ValueError(f"{key} must be text")
        value = (value or "").strip() or None
        if value is not None and len(value) > limit:
            raise ValueError(f"{key} must be at most {limit} characters")
        fields[key] = value
    if require_name or "name" in fields:
        if not fields.get("name"):
            raise ValueError("A contact needs a name")
    email = fields.get("email_address")
    if email and ("@" not in email or email.startswith("@") or email.endswith("@") or " " in email):
        raise ValueError("Enter an email address like name@example.com")
    return fields


def _addresses(raw) -> list[dict[str, Any]]:
    """Stored addresses in one shape: one per Xero type, every part present, POBOX first."""
    by_type = {str(item.get("type") or "").upper(): item for item in (raw or []) if isinstance(item, dict)}
    shaped = []
    for kind in ADDRESS_TYPES:
        if kind in by_type:
            item = by_type[kind]
            shaped.append({"type": kind, **{part: (item.get(part) or None) for part in ADDRESS_PARTS}})
    return shaped


def _clean_addresses(value: Any, existing) -> list[dict[str, Any]]:
    """Addresses sent from the page, merged over the stored ones: a type the page leaves out
    keeps its stored value, and parts the page does not edit (lines 3 and 4, attention to)
    are kept from the stored copy unless sent."""
    if not isinstance(value, list):
        raise ValueError("addresses must be a list")
    current = {item["type"]: item for item in _addresses(existing)}
    seen = set()
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("Each address must be an object")
        kind = str(item.get("type") or "").upper()
        if kind not in ADDRESS_TYPES:
            raise ValueError("Address type must be POBOX (postal) or STREET")
        if kind in seen:
            raise ValueError("Send at most one postal and one street address")
        seen.add(kind)
        unknown = set(item) - set(ADDRESS_PARTS) - {"type"}
        if unknown:
            raise ValueError("Unknown address field(s): " + ", ".join(sorted(unknown)))
        merged = dict(current.get(kind) or {"type": kind, **dict.fromkeys(ADDRESS_PARTS)})
        for part, limit in ADDRESS_PARTS.items():
            if part not in item:
                continue
            text = item[part]
            if text is not None and not isinstance(text, str):
                raise ValueError(f"Address {part} must be text")
            text = (text or "").strip() or None
            if text is not None and len(text) > limit:
                raise ValueError(f"Address {part} must be at most {limit} characters")
            merged[part] = text
        current[kind] = merged
    return [current[kind] for kind in ADDRESS_TYPES if kind in current]


def _current(contact: XeroContact, key: str):
    if key == "addresses":
        return _addresses(contact.addresses)
    return getattr(contact, key) or None


def _snapshot(contact: XeroContact) -> dict[str, Any]:
    return {key: _current(contact, key) for key in SYNCED_FIELDS}
