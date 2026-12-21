"""Customer and product rankings follow the one revenue rule (spec sales-analytics, wb DR-A3-CUSTOMER-REVENUE).

Before this, the customer breakdown and customer rankings summed Xero ``total`` (GST-inclusive, every
currency, no credit notes) and the product figures summed ``line_amount`` as entered, so they
disagreed with monthly sales. Each test below is one worked case, October 2026, base currency NZD.
The figures under test:

- the customer breakdown (``customer_sales_breakdown``) and ``rankings(entity="customers")``;
- top products (``top_products``) and ``rankings(entity="products")``;
- customers by product (``customer_product_breakdown``) and ``rankings(entity="customers_by_product")``;
- the Sales overview's ``product_sales_summary``.

Every one must come to monthly sales' ``total`` for the month (all lines here are mapped or counted,
and every document has a customer).
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest

from app.features.costing.models import CostingSettings
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.xero_contact import XeroContact
from app.features.crm.models.xero_credit_note import XeroCreditNote
from app.features.crm.models.xero_credit_note_line import XeroCreditNoteLine
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from app.features.crm.repositories.xero_invoice_repo import XeroInvoiceRepository
from app.features.crm.services.crm_service import CRMService
from tests import test_crm as crm_fixtures
from tests.product_outputs import output_for

db = crm_fixtures.db
org = crm_fixtures.org
user = crm_fixtures.user
app_client = crm_fixtures.app_client

D = Decimal
DAY = date(2026, 10, 8)
OCT = (date(2026, 10, 1), date(2026, 11, 1))


@pytest.fixture(autouse=True)
def cleanup_sales_rows(db, org):
    yield
    db.rollback()
    for model in (
        XeroCreditNoteLine,
        XeroCreditNote,
        XeroInvoiceLineItem,
        XeroInvoice,
        ProductMapping,
        XeroContact,
        CostingSettings,
    ):
        db.query(model).filter(model.org_id == org.id).delete(synchronize_session=False)
    db.commit()


@pytest.fixture
def shop(db, org):
    """Two customers and the two products they buy, mapped by workflow output."""
    corner = XeroContact(org_id=org.id, xero_contact_id=f"c-{uuid4()}", xero_tenant_id="t", name="Corner Store")
    harbour = XeroContact(org_id=org.id, xero_contact_id=f"c-{uuid4()}", xero_tenant_id="t", name="Harbour Bar")
    db.add_all([corner, harbour])
    for name in ("Wildflower Gin", "Freight"):
        db.add(
            ProductMapping(
                org_id=org.id,
                biz_e_product_name=name,
                biz_e_source_output_id=output_for(db, org.id, name),
                xero_description_pattern=name,
                match_type="exact",
            )
        )
    db.flush()
    return {"corner": corner, "harbour": harbour}


def _id(shop, who) -> str:
    """A customer as the APIs return it: its id."""
    return str(shop[who].id)


def _invoice(db, org, contact, lines, *, inclusive, status="AUTHORISED", currency="NZD", day=DAY):
    """``lines`` are (description, quantity, line_amount, tax). Tax-inclusive lines carry their GST."""
    amounts = sum((D(a) for _d, _q, a, _t in lines), D("0"))
    tax = sum((D(t) for _d, _q, _a, t in lines), D("0"))
    invoice = XeroInvoice(
        org_id=org.id,
        xero_invoice_id=f"inv-{uuid4()}",
        xero_tenant_id="t",
        invoice_type="ACCREC",
        status=status,
        date=day,
        currency_code=currency,
        sub_total=amounts - tax if inclusive else amounts,
        total_tax=tax,
        total=amounts if inclusive else amounts + tax,
        contact_id=contact.id,
    )
    db.add(invoice)
    db.flush()
    for description, quantity, amount, line_tax in lines:
        db.add(
            XeroInvoiceLineItem(
                org_id=org.id,
                invoice_id=invoice.id,
                description=description,
                quantity=D(str(quantity)),
                line_amount=D(amount),
                tax_amount=D(line_tax),
            )
        )
    db.flush()
    return invoice


def _credit(
    db,
    org,
    contact,
    description,
    amount,
    tax,
    *,
    status="AUTHORISED",
    currency="NZD",
    day=DAY,
    inclusive=False,
    line_tax=True,
):
    """A credit note of one line: ``amount`` ex GST plus ``tax``, the line entered tax-exclusive or
    (``inclusive``) as the GST-inclusive amount, as Xero's snapshot stores it. Without ``line_tax`` the
    snapshot predates per-line tax, so only the note's tax is known."""
    line = str(D(amount) + D(tax)) if inclusive else amount
    note = XeroCreditNote(
        org_id=org.id,
        xero_credit_note_id=f"cn-{uuid4()}",
        xero_tenant_id="t",
        xero_contact_id=contact.xero_contact_id,
        contact=contact.name,
        status=status,
        date=day,
        total=D(amount) + D(tax),
        currency=currency,
        raw_fields={
            "sub_total": amount,
            "total_tax": tax,
            "line_amounts": {"l1": line},
            **({"line_tax_amounts": {"l1": tax}} if line_tax else {}),
        },
    )
    db.add(note)
    db.flush()
    db.add(
        XeroCreditNoteLine(
            org_id=org.id,
            credit_note_id=note.id,
            line_key="l1",
            description=description,
            quantity=D("1"),
            line_amount=D(line),
        )
    )
    db.flush()
    return note


def _figures(db, org):
    """Every ranking figure for October, keyed by what it shows, as Decimals."""
    repo = XeroInvoiceRepository(db)
    service = CRMService(db)
    start, end = OCT

    def by_contact(rows, field):
        return {row["contact_id"]: D(str(row[field])).quantize(D("0.01")) for row in rows}  # by id, never name

    def by_product(rows):
        out: dict = {}
        for row in rows:
            key = row["description"]
            out[key] = out.get(key, D("0")) + D(str(row["total_revenue"])).quantize(D("0.01"))
        return out

    (month,) = repo.monthly_sales_totals(org.id, months=1)
    return {
        "monthly": D(month["total"]),
        "monthly_row": month,
        "breakdown": by_contact(repo.customer_sales_breakdown(org.id, start_date=start, end_date=end), "total"),
        "customer_rankings": by_contact(
            service.rankings(org.id, entity="customers", direction="top", limit=10, start_date=start, end_date=end),
            "total",
        ),
        "top_products": by_product(repo.top_products(org.id, limit=None, start_date=start, end_date=end)),
        "product_rankings": by_product(
            service.rankings(org.id, entity="products", direction="top", limit=10, start_date=start, end_date=end)
        ),
        "customers_by_product": by_product(
            service.rankings(
                org.id, entity="customers_by_product", direction="top", limit=10, start_date=start, end_date=end
            )
        ),
        "summary": D(str(repo.product_sales_summary(org.id)["total_revenue"])).quantize(D("0.01")),
    }


def _assert_agree_with_monthly(f, customers, products):
    """Each figure equals the worked numbers, and each one adds up to monthly sales' total."""
    assert f["breakdown"] == customers
    assert f["customer_rankings"] == customers
    assert f["top_products"] == products
    assert f["product_rankings"] == products
    assert f["customers_by_product"] == products
    for name in ("breakdown", "customer_rankings", "top_products", "product_rankings", "customers_by_product"):
        assert sum(f[name].values(), D("0")) == f["monthly"], name
    assert f["summary"] == f["monthly"]


def test_gst_registered_sale_ranks_ex_gst(db, org, shop):
    """115 with 15 GST, entered tax-inclusive: every figure is 100, as monthly sales. Before: 115."""
    _invoice(db, org, shop["corner"], [("Wildflower Gin", 1, "115", "15")], inclusive=True)
    db.commit()

    f = _figures(db, org)

    assert f["monthly"] == D("100")
    _assert_agree_with_monthly(f, {_id(shop, "corner"): D("100.00")}, {"Wildflower Gin": D("100.00")})


def test_freight_counts_ex_gst_like_any_other_line(db, org, shop):
    """Gin 115 (15 GST) and freight 57.50 (7.50 GST), tax-inclusive: 100 + 50 = 150. Before: 172.50."""
    _invoice(
        db,
        org,
        shop["corner"],
        [("Wildflower Gin", 1, "115", "15"), ("Freight", 1, "57.50", "7.50")],
        inclusive=True,
    )
    db.commit()

    f = _figures(db, org)

    assert f["monthly"] == D("150")
    _assert_agree_with_monthly(
        f, {_id(shop, "corner"): D("150.00")}, {"Wildflower Gin": D("100.00"), "Freight": D("50.00")}
    )


def test_a_foreign_currency_invoice_is_counted_not_added(db, org, shop):
    """Corner 100 NZD + 15 GST; Harbour 500 USD. Before, Harbour ranked first on 500 and gin showed 600."""
    _invoice(db, org, shop["corner"], [("Wildflower Gin", 1, "100", "15")], inclusive=False)
    _invoice(db, org, shop["harbour"], [("Wildflower Gin", 5, "500", "0")], inclusive=False, currency="USD")
    db.commit()

    f = _figures(db, org)
    ranked = CRMService(db).rankings(
        org.id, entity="customers", direction="top", limit=10, start_date=OCT[0], end_date=OCT[1]
    )

    assert f["monthly"] == D("100")
    assert f["monthly_row"]["not_converted"] == 1
    assert [row["contact_id"] for row in ranked] == [_id(shop, "corner"), _id(shop, "harbour")]
    harbour = ranked[1]
    assert (harbour["total"], harbour["not_converted"], harbour["invoice_count"]) == (0.0, 1, 1)
    assert f["breakdown"] == {_id(shop, "corner"): D("100.00"), _id(shop, "harbour"): D("0.00")}
    assert f["top_products"] == {"Wildflower Gin": D("100.00")}
    assert f["product_rankings"] == {"Wildflower Gin": D("100.00")}
    assert f["summary"] == D("100.00")
    for name in ("breakdown", "customer_rankings", "top_products", "product_rankings", "customers_by_product"):
        assert sum(f[name].values(), D("0")) == f["monthly"], name
    # Units sold are units in any currency: the 5 USD bottles still count.
    (gin,) = XeroInvoiceRepository(db).top_products(org.id, limit=None, start_date=OCT[0], end_date=OCT[1])
    assert gin["total_qty"] == 6.0


def test_a_credit_note_comes_off_its_customer_and_product_ex_gst(db, org, shop):
    """Corner: gin 100 + 15 GST, then a credit of 20 + 3 GST for gin. 80 everywhere. Before: 115 and 100."""
    _invoice(db, org, shop["corner"], [("Wildflower Gin", 1, "100", "15")], inclusive=False)
    _credit(db, org, shop["corner"], "Wildflower Gin", "20", "3")
    db.commit()

    f = _figures(db, org)

    assert f["monthly"] == D("80")
    _assert_agree_with_monthly(f, {_id(shop, "corner"): D("80.00")}, {"Wildflower Gin": D("80.00")})
    (row,) = XeroInvoiceRepository(db).customer_sales_breakdown(org.id)
    assert (row["invoice_count"], row["invoiced_inc_gst"]) == (1, 92.0)  # 115 - 23: the old figure, kept


@pytest.mark.parametrize("line_tax", [True, False], ids=["line-tax", "note-tax-only"])
def test_a_tax_inclusive_credit_note_comes_off_ex_gst(db, org, shop, line_tax):
    """Gin 115 inc 15 GST; a credit line entered as 23 inc 3 GST comes off as 20: 80. Before: 115 and 115.
    A one-line note synced before per-line tax was kept takes the note's tax as the line's."""
    _invoice(db, org, shop["corner"], [("Wildflower Gin", 1, "115", "15")], inclusive=True)
    _credit(db, org, shop["corner"], "Wildflower Gin", "20", "3", inclusive=True, line_tax=line_tax)
    db.commit()

    f = _figures(db, org)

    assert f["monthly"] == D("80")
    _assert_agree_with_monthly(f, {_id(shop, "corner"): D("80.00")}, {"Wildflower Gin": D("80.00")})
    (gin,) = XeroInvoiceRepository(db).top_products(org.id, limit=None)
    assert gin["invoiced_inc_gst"] == 92.0  # 115 - 23


def test_voided_invoices_and_credit_notes_add_nothing(db, org, shop):
    """Gin 115 inc 15 GST authorised; a voided 9000 invoice and a voided 50 credit add nothing: 100."""
    _invoice(db, org, shop["corner"], [("Wildflower Gin", 1, "115", "15")], inclusive=True)
    _invoice(db, org, shop["corner"], [("Wildflower Gin", 90, "9000", "0")], inclusive=False, status="VOIDED")
    _invoice(db, org, shop["harbour"], [("Freight", 1, "500", "0")], inclusive=False, status="DELETED")
    _credit(db, org, shop["corner"], "Wildflower Gin", "50", "7.50", status="VOIDED")
    db.commit()

    f = _figures(db, org)

    assert f["monthly"] == D("100")
    _assert_agree_with_monthly(f, {_id(shop, "corner"): D("100.00")}, {"Wildflower Gin": D("100.00")})
    (row,) = XeroInvoiceRepository(db).customer_sales_breakdown(org.id)
    assert (row["invoice_count"], row["invoiced_inc_gst"]) == (1, 115.0)


def test_rankings_and_breakdown_report_not_converted_beside_the_rows(app_client, db, org, shop):
    _invoice(db, org, shop["corner"], [("Wildflower Gin", 1, "115", "15")], inclusive=True)
    _invoice(db, org, shop["harbour"], [("Wildflower Gin", 5, "500", "0")], inclusive=False, currency="USD")
    _credit(db, org, shop["harbour"], "Wildflower Gin", "50", "0", currency="AUD")
    db.commit()
    window = "start_date=2026-10-01&end_date=2026-10-31"

    expected = {
        "currency": "NZD",
        "total": "100.00",
        "invoiced_inc_gst": "565.00",  # 115 + 500 - 50, every currency: the old figure
        "invoice_count": 2,
        "not_converted": 2,
        "ex_gst_unknown": 0,
        "without_customer": {  # every document here has a customer
            "total": "0.00",
            "invoiced_inc_gst": "0.00",
            "invoice_count": 0,
            "currency": "NZD",
            "not_converted": 0,
            "ex_gst_unknown": 0,
        },
    }
    for entity in ("customers", "products", "customers_by_product"):
        body = app_client.get(f"/api/crm/analytics/rankings?entity={entity}&{window}").get_json()
        assert body["revenue"] == expected, entity
    breakdown = app_client.get("/api/crm/analytics/customer-breakdown").get_json()
    assert breakdown["revenue"] == expected
    assert [(r["contact_id"], r["total"], r["not_converted"]) for r in breakdown["customers"]] == [
        (_id(shop, "corner"), 100.0, 0),
        (_id(shop, "harbour"), 0.0, 2),
    ]
    by_store = app_client.get(f"/api/crm/analytics/product-sales-by-store?{window}").get_json()
    assert by_store["revenue"] == expected


def test_the_sales_overview_rankings_follow_the_rule(db, org, shop):
    _invoice(db, org, shop["corner"], [("Wildflower Gin", 1, "115", "15")], inclusive=True)
    _invoice(db, org, shop["harbour"], [("Wildflower Gin", 5, "500", "0")], inclusive=False, currency="USD")
    db.commit()

    overview = CRMService(db).get_overview(org.id)

    assert [(r["contact_id"], r["total"]) for r in overview["top_customers"]] == [
        (_id(shop, "corner"), 100.0),
        (_id(shop, "harbour"), 0.0),
    ]
    assert [(r["description"], r["total_revenue"]) for r in overview["top_products"]] == [("Wildflower Gin", 100.0)]
    assert overview["product_sales_summary"]["total_revenue"] == 100.0
    assert overview["ranking_revenue"]["not_converted"] == 1
    assert overview["ranking_revenue"]["total"] == "100.00"


def test_documents_with_no_customer_are_reported_beside_the_customer_rankings(app_client, db, org, shop):
    """Corner gin 100 + 15 GST, credit 20 + 3 GST with no Xero ContactID, credit 10 + 1.50 GST for a
    ContactID no contact here has. Monthly sales and products: 100 - 20 - 10 = 70. Customers can't hold
    the two orphan credits: Corner 100. ``revenue.without_customer`` (-30) is what closes the gap."""
    _invoice(db, org, shop["corner"], [("Wildflower Gin", 1, "100", "15")], inclusive=False)
    _credit(db, org, shop["corner"], "Wildflower Gin", "20", "3").xero_contact_id = None
    _credit(db, org, shop["corner"], "Wildflower Gin", "10", "1.50").xero_contact_id = f"gone-{uuid4()}"
    db.commit()

    f = _figures(db, org)
    body = app_client.get("/api/crm/analytics/rankings?entity=customers&start_month=2026-10&end_month=2026-10")
    revenue = body.get_json()["revenue"]

    assert f["monthly"] == D("70")
    assert f["top_products"] == {"Wildflower Gin": D("70.00")}
    assert f["breakdown"] == f["customer_rankings"] == {_id(shop, "corner"): D("100.00")}
    assert revenue["total"] == "70.00"
    orphans = revenue["without_customer"]
    assert (orphans["total"], orphans["invoice_count"]) == ("-30.00", 0)
    assert sum(f["breakdown"].values(), D("0")) + D(orphans["total"]) == D(revenue["total"])


def test_an_undated_invoice_is_in_no_ranking_as_it_is_in_no_month(db, org, shop):
    """An authorised invoice with no date is in no month, so no all-time ranking or summary adds it."""
    _invoice(db, org, shop["corner"], [("Wildflower Gin", 1, "100", "15")], inclusive=False)
    _invoice(db, org, shop["corner"], [("Wildflower Gin", 4, "400", "60")], inclusive=False, day=None)
    db.commit()
    repo = XeroInvoiceRepository(db)

    (row,) = repo.customer_sales_breakdown(org.id)
    (gin,) = repo.top_products(org.id, limit=None)

    assert repo.revenue_basis(org.id)["total"] == "100.00"
    assert (row["total"], row["invoice_count"]) == (100.0, 1)
    assert (gin["total_revenue"], gin["total_qty"]) == (100.0, 1.0)
    assert repo.product_sales_summary(org.id)["total_revenue"] == 100.0


def test_product_revenue_excludes_an_invoice_with_unknown_document_revenue(db, org, shop):
    invoice = _invoice(db, org, shop["corner"], [("Wildflower Gin", 1, "100", "15")], inclusive=False)
    invoice.sub_total = invoice.total_tax = None
    db.flush()
    repo = XeroInvoiceRepository(db)
    basis = repo.revenue_basis(org.id)
    assert (basis["total"], basis["ex_gst_unknown"]) == ("0.00", 1)
    assert repo.product_sales_summary(org.id) == {
        "total_revenue": 0.0,
        "total_qty": 1.0,
        "invoiced_inc_gst": 115.0,
    }
    (product,) = repo.top_products(org.id)
    assert (product["description"], product["total_revenue"], product["total_qty"]) == ("Wildflower Gin", 0.0, 1.0)


def test_unknown_credit_does_not_reduce_product_revenue(db, org, shop):
    _invoice(db, org, shop["corner"], [("Wildflower Gin", 1, "100", "15")], inclusive=False)
    note = _credit(db, org, shop["corner"], "Wildflower Gin", "20", "3")
    note.raw_fields = {"line_amounts": {"l1": "20"}, "line_tax_amounts": {"l1": "3"}}
    db.flush()
    repo = XeroInvoiceRepository(db)
    basis = repo.revenue_basis(org.id)
    assert (basis["total"], basis["ex_gst_unknown"]) == ("100.00", 1)
    summary = repo.product_sales_summary(org.id)
    assert summary == {"total_revenue": 100.0, "total_qty": 1.0, "invoiced_inc_gst": 92.0}
    (customer_product,) = repo.customer_product_breakdown(org.id)
    assert (customer_product["contact_id"], customer_product["description"], customer_product["total_revenue"]) == (
        _id(shop, "corner"),
        "Wildflower Gin",
        100.0,
    )


def test_invoice_without_subtotal_adds_product_revenue_when_tax_is_known(db, org, shop):
    invoice = _invoice(db, org, shop["corner"], [("Wildflower Gin", 1, "100", "15")], inclusive=False)
    invoice.sub_total = None
    db.flush()
    repo = XeroInvoiceRepository(db)

    basis = repo.revenue_basis(org.id)
    assert (basis["total"], basis["ex_gst_unknown"]) == ("100.00", 0)
    assert repo.product_sales_summary(org.id)["total_revenue"] == 100.0


def test_credit_without_subtotal_reduces_product_revenue_when_tax_is_known(db, org, shop):
    _invoice(db, org, shop["corner"], [("Wildflower Gin", 1, "100", "15")], inclusive=False)
    note = _credit(db, org, shop["corner"], "Wildflower Gin", "20", "3")
    note.raw_fields = {key: value for key, value in note.raw_fields.items() if key != "sub_total"}
    db.flush()
    repo = XeroInvoiceRepository(db)

    basis = repo.revenue_basis(org.id)
    assert (basis["total"], basis["ex_gst_unknown"]) == ("80.00", 0)
    assert repo.product_sales_summary(org.id)["total_revenue"] == 80.0


def _old_overview_analytics(db, org_id, today):
    """The Sales overview analytics as built before PERF-CRM-OVERVIEW: one call per figure."""
    from app.features.crm.services.sales_overview import _month_starts

    service = CRMService(db)
    repo = service.invoice_repo
    previous_start, month_start, next_start = _month_starts(today)
    by_month = repo.monthly_revenue_between(org_id, previous_start, next_start)
    current = by_month.get(month_start.strftime("%Y-%m"))
    previous = by_month.get(previous_start.strftime("%Y-%m"))
    top_products, unmapped_products, unmapped_products_count = service._top_mapped_products(org_id, limit=200)
    return {
        "current_month_revenue": current.revenue if current else None,
        "current_month_invoice_count": current.invoice_count if current else 0,
        "previous_month_revenue": previous.revenue if previous else None,
        "outstanding": repo.outstanding_receivables(org_id),
        "monthly_trend": sorted(repo.monthly_sales_totals(org_id, months=6), key=lambda row: row["month"] or ""),
        "top_products": top_products,
        "unmapped_products": unmapped_products,
        "unmapped_products_count": unmapped_products_count,
        "top_customers": repo.customer_sales_breakdown(org_id, top_n=200),
        "product_sales_summary": repo.product_sales_summary(org_id),
        "ranking_revenue": repo.revenue_basis(org_id),
        "authorised_customer_count": repo.authorised_customer_count(org_id),
        "contact_completeness": service.contact_repo.contact_completeness_for_org(org_id),
        "top_customers_by_product": service._top_customers_by_product(org_id, limit=50),
    }


def _statements(db, fn):
    from sqlalchemy import event

    seen = []

    def count(*_args):
        seen.append(1)

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", count)
    try:
        result = fn()
    finally:
        event.remove(engine, "before_cursor_execute", count)
    return result, len(seen)


@pytest.mark.parametrize("today", [date(2026, 10, 20), date(2027, 1, 5)], ids=["october", "january"])
def test_the_overview_reads_the_same_figures_in_fewer_queries(db, org, shop, today):
    """PERF-CRM-OVERVIEW: the overview's analytics take every month, the trend and the all-time basis
    from one invoice and credit-note pass, and read the matching rules once. Every figure must equal
    the one-call-per-figure version, on data that exercises each bucket: nine months (more than the
    trend's six), credit notes, a foreign-currency invoice, unknown ex GST, documents with no customer,
    void and undated documents, and a sale after ``today``."""
    from app.features.crm.services.sales_overview import sales_overview_analytics

    gin = [("Wildflower Gin", 2, "230.00", "30.00")]
    months = [date(2026, m, 12) for m in range(5, 13)] + [date(2027, 1, 3)]
    for i, day in enumerate(months):
        _invoice(db, org, shop["corner" if i % 2 else "harbour"], gin, inclusive=True, day=day)
        _invoice(db, org, shop["harbour"], [("Freight", 1, "20.00", "3.00")], inclusive=False, day=day)
    _credit(db, org, shop["corner"], "Wildflower Gin", "50.00", "7.50", day=date(2026, 10, 2))
    _credit(db, org, shop["harbour"], "Wildflower Gin", "10.00", "1.50", day=date(2026, 9, 30), inclusive=True)
    _invoice(db, org, shop["corner"], gin, inclusive=True, currency="AUD", day=date(2026, 10, 9))
    unknown = _invoice(db, org, shop["corner"], gin, inclusive=True, day=date(2026, 9, 9))
    unknown.sub_total = None
    unknown.total_tax = None
    orphan = _invoice(
        db, org, shop["harbour"], [("Mystery tonic", 1, "40.00", "6.00")], inclusive=False, day=date(2026, 10, 3)
    )
    orphan.contact_id = None
    stranger = XeroContact(org_id=org.id, xero_contact_id=f"c-{uuid4()}", xero_tenant_id="t", name="Gone")
    _credit(db, org, stranger, "Wildflower Gin", "5.00", "0.75", day=date(2026, 10, 4))
    _invoice(db, org, shop["corner"], gin, inclusive=True, status="VOIDED", day=date(2026, 10, 5))
    _invoice(db, org, shop["corner"], gin, inclusive=True, day=None)
    _invoice(db, org, shop["harbour"], gin, inclusive=True, day=date(2027, 3, 1))
    db.commit()

    old, old_queries = _statements(db, lambda: _old_overview_analytics(db, org.id, today))
    new, new_queries = _statements(db, lambda: sales_overview_analytics.uncached(db, org.id, today=today))

    assert new == old
    assert new["ranking_revenue"]["without_customer"]["invoice_count"] == 1
    assert new["ranking_revenue"]["not_converted"] == 1 and new["ranking_revenue"]["ex_gst_unknown"] == 1
    assert len(new["monthly_trend"]) == 6
    assert new_queries == old_queries - 6
