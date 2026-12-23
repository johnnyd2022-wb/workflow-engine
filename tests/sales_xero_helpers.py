"""A scripted Xero organisation for tests of a business that sold through biz-e and then connects Xero.

Only the remote calls are faked: the sync, matching, routes and database are the real ones. A call this
fake doesn't answer fails the test instead of reaching Xero.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

from app.features.crm.sales_calendar import sales_today
from app.features.crm.services import xero_api_client as xero_api_client_module
from app.features.crm.services.xero_sync_service import XeroSyncService

FULL_SCOPES = "openid accounting.contacts accounting.invoices offline_access"


def remote_contact(name, **fields):
    values = {
        "contact_id": str(uuid4()),
        "name": name,
        "first_name": None,
        "last_name": None,
        "email_address": None,
        "phones": [],
        "addresses": [],
        "payment_terms": None,
        "tax_number": None,
        "account_number": None,
        "contact_status": "ACTIVE",
        "is_customer": True,
        "is_supplier": False,
        "updated_date_utc": datetime.now(UTC),
    }
    phone = fields.pop("phone", None)
    if phone:
        values["phones"] = [SimpleNamespace(phone_type="DEFAULT", phone_number=phone)]
    return SimpleNamespace(**{**values, **fields})


def remote_line(description, quantity, unit_amount="10.00", **fields):
    amount = round(float(quantity) * float(unit_amount), 2)
    values = {
        "line_item_id": str(uuid4()),
        "description": description,
        "item_code": None,
        "quantity": quantity,
        "unit_amount": float(unit_amount),
        "line_amount": amount,
        "account_code": "200",
        "tax_type": "OUTPUT2",
        "tax_amount": round(amount * 0.15, 2),
        "discount_rate": None,
        "tracking": None,
    }
    return SimpleNamespace(**{**values, **fields})


def remote_invoice(contact, lines, **fields):
    sub_total = round(sum(line.line_amount for line in lines), 2)
    tax = round(sum(line.tax_amount for line in lines), 2)
    total = round(sub_total + tax, 2)
    values = {
        "invoice_id": str(uuid4()),
        "contact": contact and SimpleNamespace(contact_id=contact.contact_id, name=contact.name),
        "invoice_number": "INV-0001",
        "reference": None,
        "type": "ACCREC",
        "status": "AUTHORISED",
        "sub_total": sub_total,
        "total_tax": tax,
        "total": total,
        "amount_due": total,
        "amount_paid": 0,
        "currency_code": None,
        "date": sales_today(),
        "due_date": sales_today() + timedelta(days=14),
        "fully_paid_on_date": None,
        "updated_date_utc": datetime.now(UTC),
        "line_items": lines,
    }
    return SimpleNamespace(**{**values, **fields})


class ScriptedXero:
    def __init__(self, tenant_id=None, name="Fake Xero Org"):
        self.tenant_id = tenant_id or str(uuid4())
        self.name = name
        self.contacts: list = []
        self.invoices: list = []
        self.credit_notes: list = []
        self.created_contacts: dict[str, SimpleNamespace] = {}
        self.create_contact_calls: list[tuple[dict, str | None]] = []
        self.updated_contacts: list[tuple[str, dict]] = []
        self.created_invoices: list[dict] = []
        self.lose_replies = 0

    def install(self, monkeypatch):
        client = xero_api_client_module.XeroAPIClient
        fake = self

        def refuse(_client):
            raise AssertionError("a test tried to reach the real Xero API")

        def create_contact(_client, fields, *, idempotency_key=None):
            fake.create_contact_calls.append((dict(fields), idempotency_key))
            made = fake.created_contacts.get(idempotency_key)
            if made is None:
                made = remote_contact(fields["name"], email_address=fields.get("email_address") or None)
                fake.created_contacts[idempotency_key] = made
                fake.contacts.append(made)
            if fake.lose_replies:
                fake.lose_replies -= 1
                raise ConnectionError("the reply was lost")
            return made

        def update_contact(_client, contact_xero_id, fields):
            fake.updated_contacts.append((contact_xero_id, dict(fields)))
            return SimpleNamespace(contact_id=contact_xero_id, updated_date_utc=datetime.now(UTC))

        def create_invoice(_client, **kwargs):
            fake.created_invoices.append(kwargs)
            return SimpleNamespace(
                invoice_id=str(uuid4()), invoice_number="INV-9", status="DRAFT", date=None, due_date=None, total=1
            )

        for name, value in {
            "_get_api_client": refuse,
            "get_all_contacts": lambda _c, **_kw: list(fake.contacts),
            "get_all_invoices": lambda _c, **_kw: list(fake.invoices),
            "fetch_all_credit_notes": lambda _c, **_kw: list(fake.credit_notes),
            "fetch_credit_notes_by_ids": lambda _c, ids: [],
            "get_contact_payment_terms": lambda _c, _id: None,
            "create_contact": create_contact,
            "update_contact": update_contact,
            "create_invoice": create_invoice,
        }.items():
            monkeypatch.setattr(client, name, value)
        return self

    def connect(self, db, org_id, *, counts_from=date(2000, 1, 1)):
        """Connect it, confirming the move when the organisation had another one before."""
        from app.features.crm.repositories.xero_token_repo import XeroTokenRepository
        from app.features.crm.services import xero_switch
        from app.features.crm.services.xero_oauth_service import XeroOAuthService

        review = xero_switch.review(db, org_id, self.tenant_id)
        XeroOAuthService(db).store_tokens(
            org_id,
            {"access_token": "fake", "refresh_token": "fake", "expires_in": 1800, "scope": FULL_SCOPES},
            {"tenantId": self.tenant_id, "tenantName": self.name, "tenantType": "ORGANISATION"},
            switch=review and {"from_id": review["from_id"], "counts_from": counts_from},
        )
        XeroTokenRepository(db).get(org_id).expires_at = datetime.now(UTC) + timedelta(hours=1)
        db.commit()
        return self


def sync(db, org_id, *, full=True):
    service = XeroSyncService(db)
    result = service.full_sync(org_id) if full else service.incremental_sync(org_id)
    assert result.errors == []
    db.expire_all()
    return result
