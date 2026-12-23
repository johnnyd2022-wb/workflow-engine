"""One customer, one history, when a business that sold through biz-e connects Xero (SALES-NX-IDENTITY).

A customer made in biz-e and the contact the Xero sync brings in for the same business are two rows. This
module suggests which are the same, and joins them when somebody confirms it:

- **Nothing is joined on its own.** Matches are suggested from account number, GST number, email, phone and
  name, with the reasons for and against. A person confirms (transition brief, 2026-12-16). The one exception
  is a Xero contact biz-e itself made from that customer: Xero's answer names it.
- **The customer's id never changes.** The synced copy is folded into the customer: its invoices, credit
  notes, notes, tasks and everything else that names it move across. biz-e and Xero invoices keep their own
  source, number and actions.
- **It can be undone.** The link keeps the synced copy as it was and the ids that moved.
- **A sync can't interleave.** Linking and undoing hold the org's Xero sync lock, or answer 409.
- **One organisation only.** Every read and write filters by ``org_id``. A customer has one contact in
  each Xero organisation, so connecting a different one never overwrites the earlier contact.
"""

from __future__ import annotations

import re
from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.core.backend.event_writer import EventWriter
from app.core.utils.time import utc_now
from app.features.crm.models.customer_link import LINKED, SEPARATE, UNLINKED, CustomerLink
from app.features.crm.models.xero_contact import XeroContact
from app.features.crm.repositories.customer_link_repo import (
    CustomerLinkRepository,
    set_xero_identity,
    xero_id_in,
)
from app.features.crm.repositories.xero_tenant_repo import XeroTenantRepository
from app.observability import get_logger

logger = get_logger(__name__)

LOCK_WAIT_MS = 5000
MAX_MATCHES = 20

# Every column that names a customer: (table, column). tests/test_sales_customer_identity.py compares this
# with the database's own foreign keys, so a new one can't be missed.
REFERENCES: tuple[tuple[str, str], ...] = (
    ("xero_invoices", "contact_id"),
    ("xero_credit_notes", "contact_id"),
    ("sales_returns", "contact_id"),
    ("crm_notes", "contact_id"),
    ("crm_tasks", "contact_id"),
    ("tastings", "contact_id"),
    ("recall_contacts", "contact_id"),
    ("cca_destinations", "contact_id"),
    ("contract_customers", "crm_contact_id"),
)
# Moves on its own (app/features/billing/contacts.py): the row belongs to the billed customer's organisation.
BILLING = "org_billing"

# What the customer takes from its Xero contact. An empty Xero value never replaces one biz-e holds.
ADOPTED = (
    "name",
    "first_name",
    "last_name",
    "email_address",
    "phone_number",
    "addresses",
    "payment_terms",
    "tax_number",
    "account_number",
    "contact_status",
)
_COMPANY_WORDS = {"ltd", "limited", "co", "company", "the", "nz", "inc", "pty", "llc", "and"}


UNSENT = ("pending", "failed")  # xero_push_status while biz-e holds edits Xero has not seen


class IdentityError(Exception):
    status = 400

    def __init__(self, message: str, code: str | None = None, **extra):
        super().__init__(message)
        self.message = message
        self.code = code
        self.extra = extra

    def body(self) -> dict:
        body = {"error": self.message, **self.extra}
        if self.code:
            body["code"] = self.code
        return body


class IdentityNotFoundError(IdentityError):
    status = 404


class IdentityConflictError(IdentityError):
    status = 409


# --- comparing two contacts ---------------------------------------------------------------------


def _digits(value) -> str:
    return re.sub(r"\D", "", str(value or ""))


def _phone(value) -> str:
    """The last eight digits: enough to tell numbers apart, and the same with or without +64 or 0."""
    digits = _digits(value)
    return digits[-8:] if len(digits) >= 7 else ""


def _code(value) -> str:
    return re.sub(r"\W", "", str(value or "")).casefold()


def _name_key(value) -> str:
    words = re.findall(r"\w+", str(value or "").casefold().replace("'", "").replace("’", ""))
    return " ".join([w for w in words if w not in _COMPANY_WORDS] or words)


_CHECKS = (
    ("account_number", _code, "Same account number", "Different account numbers"),
    ("tax_number", _digits, "Same GST number", "Different GST numbers"),
    ("email_address", lambda v: str(v or "").strip().casefold(), "Same email", "Different emails"),
    ("phone_number", _phone, "Same phone", None),
    ("name", _name_key, "Same name", None),
)


def compare(customer, other) -> dict | None:
    """Why two contacts may be the same business, or None with nothing in common.

    ``strong`` needs an account or GST number in common, or two weaker details, and nothing that says
    otherwise. One shared email, phone or name alone is only ``possible``."""
    same, matched, against = [], set(), []
    for field, key, yes, no in _CHECKS:
        left, right = key(getattr(customer, field)), key(getattr(other, field))
        if not left or not right:
            continue
        if left == right:
            same.append(yes)
            matched.add(field)
        elif no:
            against.append(no)
    if not matched:
        return None
    if (other.contact_status or "").upper() == "ARCHIVED":
        against.append("Archived in Xero")
    proof = bool(matched & {"account_number", "tax_number"}) or len(matched) >= 2
    return {"strength": "strong" if proof and not against else "possible", "same": same, "against": against}


def _match_body(contact: XeroContact, verdict: dict | None) -> dict:
    return {
        "id": str(contact.id),
        "name": contact.name,
        "email_address": contact.email_address,
        "phone_number": contact.phone_number,
        "account_number": contact.account_number,
        "tax_number": contact.tax_number,
        "archived": (contact.contact_status or "").upper() == "ARCHIVED",
        "strength": verdict["strength"] if verdict else None,
        "same": verdict["same"] if verdict else [],
        "against": verdict["against"] if verdict else [],
    }


def _rank(item: tuple[XeroContact, dict]) -> tuple:
    contact, verdict = item
    return (
        verdict["strength"] != "strong",
        len(verdict["against"]),
        -len(verdict["same"]),
        contact.name.casefold(),
        contact.id,
    )


class CustomerIdentityService:
    def __init__(self, db: Session):
        self.db = db
        self.links = CustomerLinkRepository(db)

    # ------------------------------------------------------------------
    # Reading
    # ------------------------------------------------------------------

    def _customer(self, org_id: UUID, contact_id: UUID, *, lock: bool = False) -> XeroContact:
        query = self.db.query(XeroContact).filter(XeroContact.org_id == org_id, XeroContact.id == contact_id)
        if lock:
            query = query.with_for_update().populate_existing()
        contact = query.one_or_none()
        if contact is None:
            logger.warning("access_denied", org_id=str(org_id), ref_kind="contact_id", ref_id=str(contact_id))
            raise IdentityNotFoundError("Customer not found")
        return contact

    def current_id(self, org_id: UUID, contact_id: UUID) -> UUID | None:
        """The customer an id was folded into, for an address saved before the link."""
        link = self.links.for_folded(org_id, contact_id)
        return link.contact_id if link is not None else None

    def _tenant(self, org_id: UUID):
        return XeroTenantRepository(self.db).get_connected(org_id)

    def _synced_copies(self, org_id: UUID, tenant_id: str) -> list[XeroContact]:
        """Contacts the sync brought in from this Xero organisation and nobody has linked."""
        return (
            self.db.query(XeroContact)
            .filter(
                XeroContact.org_id == org_id,
                XeroContact.source == "xero",
                XeroContact.xero_tenant_id == tenant_id,
                XeroContact.xero_contact_id.isnot(None),
                ~sa.exists().where(
                    CustomerLink.org_id == org_id,
                    CustomerLink.contact_id == XeroContact.id,
                    CustomerLink.status == LINKED,
                ),
            )
            .all()
        )

    @staticmethod
    def _by_detail(copies: list[XeroContact]) -> dict[tuple[str, str], list[XeroContact]]:
        """Contacts by each detail ``compare`` matches on, so a customer is compared only with those that
        share one, not with every contact."""
        index: dict[tuple[str, str], list[XeroContact]] = {}
        for contact in copies:
            for name, key, _yes, _no in _CHECKS:
                if value := key(getattr(contact, name)):
                    index.setdefault((name, value), []).append(contact)
        return index

    @staticmethod
    def _sharing(customer: XeroContact, index) -> list[XeroContact]:
        found = {
            contact.id: contact
            for name, key, _yes, _no in _CHECKS
            for contact in index.get((name, key(getattr(customer, name))), ())
        }
        return list(found.values())

    def _suggest(self, customer, copies, separated) -> list[tuple[XeroContact, dict]]:
        found = []
        for other in copies:
            if other.id == customer.id or (customer.id, other.xero_tenant_id, other.xero_contact_id) in separated:
                continue
            verdict = compare(customer, other)
            if verdict is not None:
                found.append((other, verdict))
        return sorted(found, key=_rank)

    def matches(self, org_id: UUID, contact_id: UUID, *, search: str | None = None) -> dict:
        """The Xero contacts this customer may be, best first; with ``search``, the ones to pick from."""
        customer = self._customer(org_id, contact_id)
        tenant = self._tenant(org_id)
        links = self.links.for_contact(org_id, contact_id)
        body = {
            "customer": {"id": str(customer.id), "name": customer.name},
            "xero_connected": tenant is not None,
            "tenant_name": tenant.xero_tenant_name if tenant else None,
            "linked": bool(tenant and xero_id_in(self.db, customer, tenant.xero_tenant_id)),
            "can_undo": any(link.folded_contact_id is not None for link in links),
            "matches": [],
        }
        if tenant is None or body["linked"]:
            return body
        copies = self._synced_copies(org_id, tenant.xero_tenant_id)
        if search and search.strip():
            term = search.strip().casefold()
            picked = [c for c in copies if term in c.name.casefold() or term in (c.email_address or "").casefold()]
            picked.sort(key=lambda c: c.name.casefold())
            body["matches"] = [_match_body(c, compare(customer, c)) for c in picked[:MAX_MATCHES]]
            return body
        found = self._suggest(customer, copies, self.links.separated(org_id, contact_id))
        body["matches"] = [_match_body(c, v) for c, v in found[:MAX_MATCHES]]
        return body

    def review(self, org_id: UUID) -> dict:
        """Every customer that isn't in the connected Xero organisation, with its likely matches.

        ``clear``: one strong match, which no other customer has as its strong match. Everything else
        needs a person to look. Nothing is linked here."""
        tenant = self._tenant(org_id)
        if tenant is None:
            return {"xero_connected": False, "tenant_name": None, "customers": [], "unmatched": 0}
        tenant_id = tenant.xero_tenant_id
        copies = self._synced_copies(org_id, tenant_id)
        in_tenant = sa.exists().where(
            CustomerLink.org_id == org_id,
            CustomerLink.contact_id == XeroContact.id,
            CustomerLink.xero_tenant_id == tenant_id,
            CustomerLink.status == LINKED,
        )
        customers = (
            self.db.query(XeroContact)
            .filter(
                XeroContact.org_id == org_id,
                XeroContact.is_customer.is_(True),
                XeroContact.xero_contact_id.is_(None) | (XeroContact.xero_tenant_id != tenant_id),
                ~in_tenant,
            )
            .order_by(XeroContact.name, XeroContact.id)
            .all()
        )
        separated = self.links.separated(org_id)
        index = self._by_detail(copies)
        suggested = [(c, self._suggest(c, self._sharing(c, index), separated)) for c in customers]
        wanted: dict[UUID, int] = {}
        for _, found in suggested:
            for other, verdict in found:
                if verdict["strength"] == "strong":
                    wanted[other.id] = wanted.get(other.id, 0) + 1
        rows = []
        for customer, found in suggested:
            if not found:
                continue
            strong = [other for other, verdict in found if verdict["strength"] == "strong"]
            rows.append(
                {
                    "id": str(customer.id),
                    "name": customer.name,
                    "email_address": customer.email_address,
                    "clear": len(strong) == 1 and wanted[strong[0].id] == 1,
                    "matches": [_match_body(c, v) for c, v in found[:MAX_MATCHES]],
                }
            )
        return {
            "xero_connected": True,
            "tenant_name": tenant.xero_tenant_name,
            "customers": rows,
            "unmatched": len(customers) - len(rows),
        }

    # ------------------------------------------------------------------
    # Deciding
    # ------------------------------------------------------------------

    def _lock(self, org_id: UUID, *contact_ids: UUID) -> dict[UUID, UUID]:
        """Take the org's sync lock. Returns the customer organisation each contact is billed as, if any."""
        from app.features.billing.contacts import lock_billed
        from app.features.xero_sync.services.org_lock import take_org_transaction_lock

        billed = lock_billed(self.db, org_id, contact_ids)
        if not take_org_transaction_lock(self.db, org_id, LOCK_WAIT_MS):
            raise IdentityConflictError("A Xero sync is running. Try again in a moment.", "sync_running")
        return billed

    def link(
        self,
        org_id: UUID,
        contact_id: UUID,
        xero_customer_id: UUID,
        *,
        confirm_differences: bool = False,
        actor_id: UUID | None = None,
    ) -> XeroContact:
        """Join a synced Xero contact to a customer. Sending the same pair again changes nothing."""
        billed = self._lock(org_id, contact_id, xero_customer_id)
        customer = self._customer(org_id, contact_id, lock=True)
        already = self.links.for_folded(org_id, xero_customer_id)
        if already is not None:
            if already.contact_id == customer.id:
                self.db.rollback()
                return self._customer(org_id, contact_id)
            raise IdentityConflictError("That Xero contact is already linked to another customer.", "already_linked")
        if contact_id == xero_customer_id:
            raise IdentityError("Choose a different customer to link.")
        other = self._customer(org_id, xero_customer_id, lock=True)
        if other.source != "xero" or not other.xero_contact_id or not other.xero_tenant_id:
            raise IdentityConflictError("That customer didn't come from Xero, so it can't be linked.")
        if self.links.for_contact(org_id, other.id):
            raise IdentityConflictError("That customer has links of its own. Undo them first.", "already_linked")
        if xero_id_in(self.db, customer, other.xero_tenant_id):
            raise IdentityConflictError(
                "This customer is already linked to a contact in that Xero organisation.", "already_linked"
            )
        verdict = compare(customer, other) or {"strength": None, "same": [], "against": []}
        numbers = [reason for reason in verdict["against"] if "number" in reason]
        if numbers and not confirm_differences:
            raise IdentityConflictError(
                f"{' and '.join(numbers)}. Check they are the same business before linking them.",
                "details_differ",
                against=verdict["against"],
            )
        self._fold(org_id, customer, other, billed=billed, evidence=verdict, actor_id=actor_id)
        self.db.commit()
        return customer

    def _fold(
        self, org_id: UUID, customer: XeroContact, other: XeroContact, *, billed: dict[UUID, UUID], evidence, actor_id
    ) -> CustomerLink:
        """Move everything that names ``other`` to ``customer`` and remove ``other``. The caller commits."""
        if self._cca_link(org_id, customer.id) and self._cca_link(org_id, other.id):
            raise IdentityConflictError(
                "Both customers have a controlled area for excise transfers. Remove one of them first.",
                "cca_destination_conflict",
            )
        if customer.id in billed and other.id in billed:
            raise IdentityConflictError(
                "Both customers are billed for a biz-e plan of their own, so they can't be one customer.",
                "billing_conflict",
            )
        tenant_id, xero_id, folded_id = other.xero_tenant_id, other.xero_contact_id, other.id
        moved: dict[str, list[str]] = {}
        for table, column in REFERENCES:
            ids = self._move(table, column, org_id, folded_id, customer.id)
            if ids:
                moved[table] = ids
        if folded_id in billed:
            from app.features.billing.contacts import point_at

            point_at(self.db, billed[folded_id], folded_id, customer.id)
            moved[BILLING] = [str(billed[folded_id])]
        before = _row(customer)
        folded = _row(other)
        adopted = {key: getattr(other, key) for key in ADOPTED if getattr(other, key) not in (None, "", [], {})}
        flags = {"is_customer": customer.is_customer or other.is_customer, "is_supplier": other.is_supplier}
        updated_at, synced_at = other.xero_updated_at, other.last_synced_at
        self.db.expunge(other)
        self.db.execute(sa.delete(XeroContact).where(XeroContact.org_id == org_id, XeroContact.id == folded_id))
        set_xero_identity(self.db, customer, tenant_id, xero_id)
        for key, value in {**adopted, **flags}.items():
            setattr(customer, key, value)
        customer.xero_updated_at, customer.last_synced_at = updated_at, synced_at
        # An earlier attempt to create this customer in Xero no longer matters: it is there.
        customer.xero_push_status = customer.xero_push_error = customer.xero_kept_fields = None
        customer.updated_at = utc_now()
        self._forget_separation(org_id, customer.id, tenant_id, xero_id)
        link = CustomerLink(
            org_id=org_id,
            contact_id=customer.id,
            xero_tenant_id=tenant_id,
            xero_contact_id=xero_id,
            status=LINKED,
            folded_contact_id=folded_id,
            snapshot={"folded": folded, "before": before, "after": _row(customer)},
            moved=moved,
            evidence=evidence,
            decided_by=actor_id,
        )
        self.db.add(link)
        self.db.flush()
        counts = {table: len(ids) for table, ids in moved.items()}
        self._emit(org_id, "crm_contact.linked_to_xero", customer.id, {"moved": counts, **evidence}, actor_id)
        logger.info("crm_customer_linked", org_id=str(org_id), contact_id=str(customer.id), moved=counts)
        return link

    def lock_billing_of_created(self, org_id: UUID, contact_id: UUID, xero_contact_id: str) -> None:
        """Lock the billing of the customer Xero just made, and of a copy a sync brought in. Call it before
        locking the customer: issuing a plan invoice takes the two in that order."""
        from app.features.billing.contacts import lock_billed

        copies = self.db.query(XeroContact.id).filter(
            XeroContact.org_id == org_id, XeroContact.xero_contact_id == xero_contact_id
        )
        lock_billed(self.db, org_id, [contact_id, *(copy_id for (copy_id,) in copies)])

    def adopt_created(self, org_id: UUID, customer: XeroContact, xero_contact_id: str, *, actor_id=None) -> bool:
        """Xero made ``xero_contact_id`` from this customer, but its reply came late and a sync has
        already brought the contact in: fold that copy. False when there is no copy to fold."""
        copy = (
            self.db.query(XeroContact)
            .filter(
                XeroContact.org_id == org_id,
                XeroContact.xero_contact_id == xero_contact_id,
                XeroContact.id != customer.id,
            )
            .one_or_none()
        )
        if copy is None:
            return False
        billed = self._lock(org_id, customer.id, copy.id)
        customer = self._customer(org_id, customer.id, lock=True)
        copy = self._customer(org_id, copy.id, lock=True)
        if xero_id_in(self.db, customer, copy.xero_tenant_id):
            raise IdentityConflictError("This customer was linked to another Xero contact meanwhile.", "already_linked")
        evidence = {"strength": "strong", "same": ["Created in Xero from this customer"], "against": []}
        self._fold(org_id, customer, copy, billed=billed, evidence=evidence, actor_id=actor_id)
        return True

    def keep_separate(
        self, org_id: UUID, contact_id: UUID, xero_customer_id: UUID, *, actor_id: UUID | None = None
    ) -> None:
        """Two different customers: don't suggest this match again. Linking them later still works."""
        customer = self._customer(org_id, contact_id, lock=True)
        other = self._customer(org_id, xero_customer_id)
        if not other.xero_contact_id or not other.xero_tenant_id or other.id == customer.id:
            raise IdentityError("Choose a contact that came from Xero.")
        if (customer.id, other.xero_tenant_id, other.xero_contact_id) in self.links.separated(org_id, customer.id):
            self.db.rollback()
            return
        self.db.add(
            CustomerLink(
                org_id=org_id,
                contact_id=customer.id,
                xero_tenant_id=other.xero_tenant_id,
                xero_contact_id=other.xero_contact_id,
                status=SEPARATE,
                evidence=compare(customer, other),
                decided_by=actor_id,
            )
        )
        self._emit(org_id, "crm_contact.kept_separate", customer.id, {"other_customer_id": str(other.id)}, actor_id)
        self.db.commit()

    def unlink(self, org_id: UUID, contact_id: UUID, *, actor_id: UUID | None = None) -> XeroContact:
        """Undo the link to the connected Xero organisation, or else the latest one: put the Xero contact back as a customer of its own, with its records.

        Every Xero invoice, credit note and return of that contact goes with it, including those that came
        in after the link. Notes and tasks added since stay with this customer."""
        self._lock(org_id, contact_id)
        customer = self._customer(org_id, contact_id, lock=True)
        tenant = self._tenant(org_id)
        links = [ln for ln in self.links.for_contact(org_id, contact_id) if ln.folded_contact_id]
        if not links:
            raise IdentityConflictError("There is no link to undo for this customer.", "not_linked")
        link = next((ln for ln in links if tenant and ln.xero_tenant_id == tenant.xero_tenant_id), links[0])
        snapshot = link.snapshot or {}
        folded_id, tenant_id, xero_id = link.folded_contact_id, link.xero_tenant_id, link.xero_contact_id
        before, after = snapshot.get("before") or {}, snapshot.get("after") or {}
        current = customer.xero_contact_id == xero_id
        if current:
            # Free the Xero contact first: only one row can hold it.
            earlier = next((ln for ln in self.links.for_contact(org_id, contact_id) if ln.id != link.id), None)
            customer.xero_contact_id = earlier.xero_contact_id if earlier else None
            customer.xero_tenant_id = earlier.xero_tenant_id if earlier else None
            if customer.source != "bize" and customer.xero_contact_id is None:
                raise IdentityConflictError("This customer came from Xero, so it can't be left without a contact.")
        now = _row(customer)
        later = links[: links.index(link)]  # the latest is first
        for key in (*ADOPTED, "is_customer", "is_supplier"):
            # Put back what the link changed, unless somebody or Xero has changed it since, or a later link
            # brought the same value.
            supplied = any(((ln.snapshot or {}).get("folded") or {}).get(key) == now.get(key) for ln in later)
            if now.get(key) == after.get(key) and not supplied:
                setattr(customer, key, _value(key, before.get(key)))
        for other in later:
            # Undoing a later link must not bring back a value that came with this one.
            theirs = dict(other.snapshot or {})
            theirs["before"] = {
                key: before.get(key)
                if key in (*ADOPTED, "is_customer", "is_supplier") and value == after.get(key)
                else value
                for key, value in (theirs.get("before") or {}).items()
            }
            other.snapshot = theirs
        kept, status, error = (before.get(k) for k in ("xero_kept_fields", "xero_push_status", "xero_push_error"))
        if customer.xero_contact_id:
            # Still a contact in another Xero organisation: what that one hasn't been sent, before this link
            # or since, stays protected from its next sync.
            kept = sorted({*(kept or []), *(customer.xero_kept_fields or [])}) or None
            if customer.xero_push_status in UNSENT or status not in UNSENT:
                status, error = customer.xero_push_status or status, customer.xero_push_error or error
        customer.xero_kept_fields, customer.xero_push_status, customer.xero_push_error = kept, status, error
        customer.last_synced_at = _value("last_synced_at", before.get("last_synced_at"))
        customer.xero_updated_at = _value("xero_updated_at", before.get("xero_updated_at"))
        customer.updated_at = utc_now()
        link.status = UNLINKED
        link.undone_by, link.undone_at = actor_id, utc_now()
        self.db.flush()
        values = {key: _value(key, value) for key, value in (snapshot.get("folded") or {}).items()}
        self.db.add(XeroContact(**{**values, "id": folded_id, "org_id": org_id, "xero_tenant_id": tenant_id}))
        self.db.flush()
        for table, column in REFERENCES:
            self._move(table, column, org_id, customer.id, folded_id, only=(link.moved or {}).get(table) or [])
        self._return_xero_records(org_id, customer.id, folded_id, tenant_id, xero_id)
        for value in (link.moved or {}).get(BILLING) or []:
            self._return_billing(org_id, UUID(value), customer.id, folded_id)
        self._emit(org_id, "crm_contact.unlinked_from_xero", customer.id, {"customer_id": str(folded_id)}, actor_id)
        # The copy goes back as it was when it was folded; a full sync brings it up to date.
        from app.features.xero_sync.services.queue import enqueue_sync_quietly

        if tenant is not None and tenant.xero_tenant_id == tenant_id:
            enqueue_sync_quietly(self.db, org_id, "full", triggered_by="customer_unlink")
        self.db.commit()
        logger.info("crm_customer_unlinked", org_id=str(org_id), contact_id=str(customer.id))
        return customer

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _cca_link(self, org_id: UUID, contact_id: UUID) -> bool:
        table = _table("cca_destinations", "contact_id")
        found = sa.select(table.c.id).where(table.c.org_id == org_id, table.c.contact_id == contact_id)
        return self.db.execute(found.limit(1)).first() is not None

    def _move(self, name: str, column: str, org_id: UUID, source: UUID, target: UUID, only=None) -> list[str]:
        """Point ``source``'s rows in one table at ``target``; with ``only``, just those ids."""
        if only is not None and not only:
            return []
        table = _table(name, column)
        update = sa.update(table).where(table.c.org_id == org_id, table.c[column] == source)
        if only is not None:
            update = update.where(table.c.id.in_([UUID(str(value)) for value in only]))
        rows = self.db.execute(update.values({column: target}).returning(table.c.id)).scalars().all()
        self.db.expire_all()
        return sorted(str(value) for value in rows)

    def _return_xero_records(self, org_id, customer_id, folded_id, tenant_id, xero_id) -> None:
        from app.features.crm.models.sales_return import SalesReturn
        from app.features.crm.models.xero_credit_note import XeroCreditNote
        from app.features.crm.models.xero_invoice import XeroInvoice

        def give_back(model) -> None:
            self.db.execute(
                sa.update(model)
                .where(
                    model.org_id == org_id,
                    model.source == "xero",
                    model.xero_tenant_id == tenant_id,
                    model.xero_contact_id == xero_id,
                    model.contact_id == customer_id,
                )
                .values(contact_id=folded_id)
                .execution_options(synchronize_session=False)
            )

        give_back(XeroInvoice)
        give_back(XeroCreditNote)
        theirs = sa.select(XeroInvoice.xero_invoice_id).where(
            XeroInvoice.org_id == org_id, XeroInvoice.contact_id == folded_id
        )
        self.db.execute(
            sa.update(SalesReturn)
            .where(
                SalesReturn.org_id == org_id,
                SalesReturn.contact_id == customer_id,
                SalesReturn.xero_invoice_id.in_(theirs),
            )
            .values(contact_id=folded_id)
            .execution_options(synchronize_session=False)
        )
        self.db.expire_all()

    def _return_billing(self, org_id: UUID, billed_org_id: UUID, customer_id: UUID, folded_id: UUID) -> None:
        """Give a billed customer its contact back, with the plan invoices made since the link: it sees the
        invoices of its contact."""
        from app.features.billing.contacts import invoice_ids, point_at

        if point_at(self.db, billed_org_id, customer_id, folded_id):
            made = [str(value) for value in invoice_ids(self.db, billed_org_id)]
            self._move("xero_invoices", "contact_id", org_id, customer_id, folded_id, only=made)

    def _forget_separation(self, org_id, contact_id, tenant_id, xero_id) -> None:
        self.db.query(CustomerLink).filter(
            CustomerLink.org_id == org_id,
            CustomerLink.contact_id == contact_id,
            CustomerLink.xero_tenant_id == tenant_id,
            CustomerLink.xero_contact_id == xero_id,
            CustomerLink.status == SEPARATE,
        ).update({"status": UNLINKED, "undone_at": utc_now()}, synchronize_session=False)

    def _emit(self, org_id, event_type, entity_id, payload, actor_id) -> None:
        EventWriter(self.db, org_id).emit(
            event_type=event_type,
            entity_type="crm_contact",
            entity_id=entity_id,
            payload=payload,
            actor_id=actor_id,
        )


def _table(name: str, column: str):
    from sqlalchemy.dialects.postgresql import UUID as PGUUID

    kind = PGUUID(as_uuid=True)
    return sa.table(name, sa.column("id", kind), sa.column("org_id", kind), sa.column(column, kind))


def _row(contact: XeroContact) -> dict:
    """A contact as JSON (``_value`` reads it back)."""
    out = {}
    for attr in sa.inspect(XeroContact).column_attrs:
        value = getattr(contact, attr.key)
        if isinstance(value, datetime):
            value = value.isoformat()
        elif isinstance(value, UUID):
            value = str(value)
        out[attr.key] = value
    return out


def _value(key: str, value):
    kind = sa.inspect(XeroContact).column_attrs[key].columns[0].type
    if value is None:
        return None
    if isinstance(kind, sa.DateTime):
        return datetime.fromisoformat(value)
    if isinstance(kind, sa.Uuid):
        return UUID(value)
    return value
