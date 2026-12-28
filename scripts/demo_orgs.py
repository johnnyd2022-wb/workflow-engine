#!/usr/bin/env python3
"""Load the two demo organisations used by docs/demo-script.md (GL-C06).

  load     create both orgs and print their sign-ins
  status   say whether they exist
  purge    delete them (only the org ids `load` recorded in UI_SHOTS_HOME, never by name)

The orgs:

  Demo · Kōwhai Distillery (new)        signed up a minute ago: no stock, no workflows. For
                                        "how fast do I get value": the setup guide, opening
                                        stock, the first workflow, the first batch.
  Demo · Harbour Spirits (established)  months of history: two sites, stock with suppliers,
                                        prices and expiries, batches costed and traced to Xero
                                        sales, excise periods (two lodged, a backlog), a sale to
                                        a duty free shop, tastings, purchases, NP3 evidence,
                                        licences, contract orders, stocktakes, a team, and the
                                        exception loop: a lot on quality hold, a credit note with
                                        goods back damaged, a credited sale to answer, and a
                                        recall drill half worked. For specific questions.

Both are built from the screenshot harness's seeds (scripts/ui_shots.py), which are realistic
but synthetic. Whistlebird's own replay (scripts/replay_whistlebird.sh) has real customers and
suppliers, so it is not used for demos.

This command works on the local test database only, like the harness:

  env -u ENVIRONMENT uv run python scripts/demo_orgs.py load

The admin site's Demo page (app/admin_site/demo.py) builds and resets the same businesses through
`build`, on a deployed test site too, where `tests/` and the dev packages are missing: nothing
`build` runs may import them (tests/test_admin_demo_reset.py checks).
"""

from __future__ import annotations

import argparse
import json
import secrets
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))

import ui_shots  # noqa: E402 -- the seeds and the purge live there

from app.admin_site.demo_companies import ESTABLISHED as ESTABLISHED_COMPANY  # noqa: E402
from app.admin_site.demo_companies import NEW as NEW_COMPANY  # noqa: E402

PREFIX = "Demo · "
BRAND = "Harbour"  # on every product: a prospect should never see another producer's name
NEW, ESTABLISHED = NEW_COMPANY.name, ESTABLISHED_COMPANY.name
# The established org's history, in the order the seeds depend on each other.
ESTABLISHED_SEEDS = (
    "stock", "lineage", "sales", "customers", "suppliers", "compliance", "excise", "transfers",
    "production", "planner", "board", "contracts", "contract_dispatch", "commitments", "stocktake",
    "tastings", "purchases", "np3", "licensing", "tasks", "people", "cases",
)  # fmt: skip
# After the exceptions, which credit a Xero sale. The second site comes last: from then on stock can't simply
# leave the licensed area, which other seeds do.
LATER_SEEDS = ("bize_invoices", "premises", "moves")


def _seed_exceptions(db, org_id, user) -> None:
    """The exception loop (GL-C06): a quality hold and one released, a credit note with goods
    back damaged and one line still to decide, and a recall drill half worked. Built through
    the real services, on stock and sales the other seeds made."""
    from datetime import UTC, datetime, timedelta
    from decimal import Decimal

    from app.core.db.models.inventory_item import InventoryItem
    from app.core.services import lot_holds
    from app.features.crm.models.product_mapping import ProductMapping
    from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
    from app.features.crm.models.xero_credit_note import XeroCreditNote
    from app.features.crm.models.xero_credit_note_line import XeroCreditNoteLine
    from app.features.crm.models.xero_invoice import XeroInvoice
    from app.features.crm.repositories.xero_contact_repo import XeroContactRepository
    from app.features.crm.services import sales_returns
    from app.features.recalls import service as recalls
    from app.features.recalls.models import RecallContact

    now = datetime.now(UTC)
    sold = (
        db.query(SalesFifoAllocation, XeroInvoice)
        .join(
            XeroInvoice,
            (XeroInvoice.org_id == SalesFifoAllocation.org_id)
            & (XeroInvoice.xero_invoice_id == SalesFifoAllocation.xero_invoice_id),
        )
        .filter(SalesFifoAllocation.org_id == org_id, SalesFifoAllocation.tasting_allocation_id.is_(None))
        .order_by(SalesFifoAllocation.created_at.desc())
        .all()
    )
    finished = (
        db.query(InventoryItem)
        .filter(
            InventoryItem.org_id == org_id,
            InventoryItem.inventory_type == "final_product",
            InventoryItem.quantity > 0,
        )
        .order_by(InventoryItem.created_at)
        .all()
    )
    sold_lots = {a.inventory_item_id for a, _ in sold}

    # Quality: one lot on hold now, one held last month and released with a note.
    unsold = [i for i in finished if i.id not in sold_lots] or finished
    if unsold:
        lot_holds.place_hold(db, org_id, unsold[0].id, "Haze after bottling; waiting on a lab turbidity check", user.id)
    if len(unsold) > 1:
        old = lot_holds.place_hold(db, org_id, unsold[1].id, "Label batch code smudged", user.id)[0]
        old.placed_at = now - timedelta(days=30)
        released = lot_holds.release_hold(db, org_id, old.id, "Relabelled and checked by the duty manager", user.id)
        # release_hold stamps now; the script calls it last month's hold, so date it then.
        released.released_at = now - timedelta(days=25)
    db.flush()

    # Money and goods: a credit note on a real sale, two cases' worth credited, one back damaged.
    # The script promises one bottle back damaged and one still to decide: that needs a sale
    # of at least two. Fail loudly rather than seed a demo that contradicts its own script.
    returnable = [(a, inv) for a, inv in sold if Decimal(str(a.quantity)) >= 2]
    if sold and not returnable:
        raise RuntimeError("demo seed: no sale of 2+ bottles to credit; the exception loop needs one")
    if returnable:
        allocation, invoice = returnable[0]
        customer = XeroContactRepository(db).get_by_id(invoice.contact_id, org_id) if invoice.contact_id else None
        xero_contact_id = invoice.xero_contact_id or (customer.xero_contact_id if customer else None)
        # The sale's own mapping, by id; else one for the sold lot's product by identity (NAMEID-FIFO).
        mapping = (
            db.query(ProductMapping)
            .filter(ProductMapping.org_id == org_id, ProductMapping.id == allocation.product_mapping_id)
            .first()
            if allocation.product_mapping_id
            else None
        )
        sold_lot = db.get(InventoryItem, allocation.inventory_item_id)
        if mapping is None and sold_lot is not None and sold_lot.source_output_id is not None:
            # The seeds already matched some products, and a second match of the same one is refused.
            mapping = (
                db.query(ProductMapping)
                .filter(ProductMapping.org_id == org_id)
                .filter(ProductMapping.biz_e_source_output_id == sold_lot.source_output_id)
                .first()
            )
        if mapping is None:
            mapping = ProductMapping(
                org_id=org_id,
                biz_e_product_name=allocation.product_name,
                biz_e_source_output_id=sold_lot.source_output_id if sold_lot is not None else None,
                xero_description_pattern=allocation.product_name,
                match_type="exact",
            )
            db.add(mapping)
            db.flush()
        qty = Decimal("2")
        note = XeroCreditNote(
            org_id=org_id,
            xero_credit_note_id=f"demo-cn-{uuid.uuid4().hex[:8]}",
            xero_tenant_id=invoice.xero_tenant_id,
            xero_contact_id=xero_contact_id,
            number="CN-0007",
            contact=customer.name if customer else None,
            date=(now - timedelta(days=3)).date(),
            status="AUTHORISED",
            total=Decimal("96.00"),
            allocated_invoice_ids=[invoice.xero_invoice_id],
        )
        db.add(note)
        db.flush()
        line = XeroCreditNoteLine(
            org_id=org_id,
            credit_note_id=note.id,
            line_key="demo-line-1",
            description=allocation.product_name,
            quantity=qty,
            line_amount=Decimal("96.00"),
            product_mapping_id=mapping.id,
        )
        db.add(line)
        db.flush()
        sales_returns.record_return(
            db,
            org_id,
            user.id,
            condition="damaged",
            quantity="1",
            received_on=(now - timedelta(days=1)).date(),
            note="Carton crushed in transit",
            credit_note_line_id=line.id,
        )
    db.flush()

    # A recall drill on a sold lot: two customers' notices sent, one acknowledged.
    if sold:
        drill = recalls.open_recall(
            db,
            org_id,
            user,
            lot_id=sold[-1][0].inventory_item_id,
            reason="Supplier warns of possible glass in one pallet of bottles (drill)",
            risk="health",
            owner_id=user.id,
            due_at=now + timedelta(days=2),
            is_drill=True,
        )
        contacts = (
            db.query(RecallContact)
            .filter(RecallContact.org_id == org_id, RecallContact.recall_id == drill.id)
            .order_by(RecallContact.customer_name, RecallContact.product_name)
            .all()
        )
        for contact in contacts[:2]:
            recalls.record_notice_sent(db, org_id, user.id, drill.id, contact.id, channel="email", sent_at=now)
        if contacts:
            recalls.record_acknowledgement(
                db, org_id, user.id, drill.id, contacts[0].id, by="Store manager", note="Pulled from shelf", at=now
            )
    db.commit()


# What a unit costs to buy, by the words in its name, first match wins; and what a bottle sells for, ex GST.
UNIT_COSTS = (
    ("neutral grain spirit", "4.20"), ("juniper", "38"), ("coriander", "16"), ("angelica", "95"), ("orris", "140"),
    ("orange peel", "42"), ("cardamom", "88"), ("kawakawa", "60"), ("lemon myrtle", "120"), ("lemons", "4.50"),
    ("sugar", "2.10"), ("water", "0.02"), ("bottle", "1.85"), ("cork", "0.42"), ("label", "0.35"), ("seal", "0.08"),
    ("carton", "2.40"), ("gift box", "3.80"),
)  # fmt: skip
BOTTLE_COST = "13.50"  # finished stock bought or brought in, so with no batch to cost it from
SELLS_FOR = (("dry gin", "52"), ("limoncello", "38"), ("wildflower", "64"), ("tour", "35"))


def _seed_prices(db, org_id) -> None:
    """Costs for the stock and prices on the Xero sales, so Costs and Margins have figures to show."""
    from decimal import Decimal

    from app.core.db.models.inventory_item import InventoryItem
    from app.core.db.repositories.inventory_repo import InventoryRepository
    from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile
    from app.features.costing.backfill import backfill_flows
    from app.features.costing.service import CostingError, set_lot_price
    from app.features.crm.models.product_mapping import ProductMapping
    from app.features.crm.models.xero_invoice import XeroInvoice
    from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem

    def price_of(name, table):
        return next((Decimal(price) for word, price in table if word in (name or "").lower()), None)

    # The limoncello's sales come with no product behind them, which would leave every month's margin unknown.
    limoncello = (
        db.query(ProductMapping).filter_by(org_id=org_id, biz_e_product_name=f"{BRAND} Limoncello 500 mL").one()
    )
    limoncello.biz_e_source_output_id = ui_shots.product_output(db, org_id, limoncello.biz_e_product_name)
    setups = db.query(AlcoholProductProfile).filter_by(org_id=org_id, inventory_name=limoncello.biz_e_product_name)
    for setup in setups:  # loaded, not a bulk update: a change to a setup is recorded
        setup.output_id = limoncello.biz_e_source_output_id
    InventoryRepository(db).create_inventory_item(
        org_id,
        name=limoncello.biz_e_product_name,
        quantity="180",
        unit="units",
        inventory_type="final_product",
        source_output_id=limoncello.biz_e_source_output_id,
    )
    # The pink gin the business invoices from biz-e: the same duty as its dry gin, so its margin is known too.
    gin = db.query(AlcoholProductProfile).filter_by(org_id=org_id, inventory_name=f"{BRAND} Dry Gin 700 mL").one()
    pink = db.query(ProductMapping).filter_by(org_id=org_id, biz_e_product_name="Pink gin 700ml").one()
    db.add(
        AlcoholProductProfile(
            org_id=org_id,
            inventory_name=pink.biz_e_product_name,
            output_id=pink.biz_e_source_output_id,
            product_type=gin.product_type,
            pack_volume_ml=gin.pack_volume_ml,
            abv_percent=gin.abv_percent,
            excise_category=gin.excise_category,
        )
    )
    # The seeds say what went into each batch; this records it as used, which is what gives a batch its cost.
    backfill_flows(db, org_id)

    for lot in db.query(InventoryItem).filter(InventoryItem.org_id == org_id).all():
        bought = lot.inventory_type == "raw_material"
        unit_cost = price_of(lot.name, UNIT_COSTS) if bought else Decimal(BOTTLE_COST)
        if unit_cost is None or lot.inventory_type not in ("raw_material", "final_product"):
            continue
        if lot.unit in ("g", "mL"):
            unit_cost /= 1000
        try:
            with db.begin_nested():
                set_lot_price(db, org_id, lot.id, amount=str(unit_cost * 1000), quantity="1000")
        except CostingError:
            continue  # made, moved or a customer's: its cost comes from there, not from a price

    sales = db.query(XeroInvoice).filter(
        XeroInvoice.org_id == org_id, XeroInvoice.source == "xero", XeroInvoice.invoice_type == "ACCREC"
    )
    for sale in sales.all():
        lines = db.query(XeroInvoiceLineItem).filter_by(org_id=org_id, invoice_id=sale.id).all()
        prices = [price_of(line.description, SELLS_FOR) for line in lines]
        if not lines or None in prices:
            continue
        for line, price in zip(lines, prices, strict=True):
            line.unit_amount, line.line_amount = price, price * line.quantity
        unpaid = sale.status != "PAID" and (sale.amount_due is None or sale.amount_due > 0)
        sale.sub_total = sum(line.line_amount for line in lines)
        sale.total_tax = sale.sub_total * Decimal("0.15")
        sale.total = sale.sub_total + sale.total_tax
        sale.amount_due = sale.total if unpaid else Decimal(0)
        sale.amount_paid = sale.total - sale.amount_due
    db.commit()


def _rename_namesake(db, org_id) -> None:
    """A contract customer in the seeds is also called Harbour Spirits, so the demo would be its own customer."""
    from app.core.db.models.inventory_item import InventoryItem
    from app.features.contract_manufacturing.models.dispatch import ContractDispatchLine
    from app.features.contract_manufacturing.models.orders import ContractCustomer, ContractOrderLine

    customer = db.query(ContractCustomer).filter_by(org_id=org_id, name="Harbour Spirits Co.").one()
    customer.name = "Halfmoon Spirits Co."
    for model, column in ((ContractOrderLine, "product_name"), (ContractDispatchLine, "product_name")):
        for row in db.query(model).filter(model.org_id == org_id, getattr(model, column).like("Harbour %")):
            setattr(row, column, getattr(row, column).replace("Harbour", "Halfmoon"))
    db.query(InventoryItem).filter_by(
        org_id=org_id, name="Harbour Navy Gin 700 mL"
    ).one().name = "Halfmoon Navy Gin 700 mL"
    db.commit()


def _seed_everyday(db, org_id, user) -> None:
    """Smaller things a working business has: one name on its invoices, days it is closed, a product that
    isn't alcohol, and a credited sale still waiting to be answered. Through the real services."""
    from datetime import date, timedelta
    from decimal import Decimal

    from app.core.db.models.site import Site
    from app.core.db.repositories.inventory_repo import InventoryRepository
    from app.features.compliant.modules.nz_alcohol import not_alcohol
    from app.features.crm.models.product_mapping import ProductMapping
    from app.features.crm.models.xero_contact import XeroContact
    from app.features.crm.models.xero_credit_note import XeroCreditNote
    from app.features.crm.models.xero_credit_note_line import XeroCreditNoteLine
    from app.features.crm.models.xero_invoice import XeroInvoice
    from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
    from app.features.crm.services.bize_invoices import BizeInvoiceService
    from app.features.crm.services.sales_traceability_service import SalesTraceabilityService
    from app.features.planning import capacity_service

    today = date.today()
    BizeInvoiceService(db).update_settings(
        org_id, {"legal_name": "Harbour Spirits Limited", "trading_name": "Harbour Spirits"}
    )

    site = db.query(Site).filter(Site.org_id == org_id, Site.is_default.is_(True)).one()
    for days, reason in ((9, "Still service"), (23, "Staff training")):
        day = {"day": (today + timedelta(days=days)).isoformat(), "reason": reason}
        capacity_service.save_closed_day(db, org_id, site.id, day, today=today)

    # Sold with the gin, but no excise on it.
    tonic = "Harbour tonic water 200ml"
    tonic_output = ui_shots.product_output(db, org_id, tonic)
    lots = InventoryRepository(db)
    lots.create_inventory_item(
        org_id,
        name=tonic,
        quantity="480",
        unit="bottles",
        inventory_type="final_product",
        source_output_id=tonic_output,
    )
    not_alcohol.mark(db, org_id, tonic_output, user.id)

    # Sold and part credited before it took any stock: did the credited bottles ever go out?
    mapping = (
        db.query(ProductMapping)
        .filter(ProductMapping.org_id == org_id, ProductMapping.biz_e_source_output_id.isnot(None))
        .order_by(ProductMapping.biz_e_product_name)
        .first()
    )
    customer = (
        db.query(XeroContact)
        .filter(XeroContact.org_id == org_id, XeroContact.source == "xero")
        .order_by(XeroContact.name)
    ).first()
    sale = XeroInvoice(
        org_id=org_id,
        xero_invoice_id=str(uuid.uuid4()),
        xero_tenant_id="ui-shots",
        contact_id=customer.id,
        invoice_type="ACCREC",
        invoice_number="INV-1064",
        status="AUTHORISED",
        date=today - timedelta(days=2),
        sub_total=Decimal(348),
        total=Decimal("400.20"),
        amount_due=Decimal("333.50"),
        amount_paid=Decimal(0),
    )
    db.add(sale)
    db.flush()
    db.add(
        XeroInvoiceLineItem(
            org_id=org_id,
            invoice_id=sale.id,
            description=mapping.xero_description_pattern,
            quantity=Decimal(6),
            unit_amount=Decimal(58),
            line_amount=Decimal(348),
        )
    )
    note = XeroCreditNote(
        org_id=org_id,
        xero_credit_note_id=f"demo-cn-{uuid.uuid4().hex[:8]}",
        xero_tenant_id=sale.xero_tenant_id,
        number="CN-0009",
        contact=customer.name,
        date=today - timedelta(days=1),
        status="AUTHORISED",
        total=Decimal("66.70"),
        allocated_invoice_ids=[sale.xero_invoice_id],
    )
    db.add(note)
    db.flush()
    db.add(
        XeroCreditNoteLine(
            org_id=org_id,
            credit_note_id=note.id,
            line_key="demo-line-1",
            description=mapping.xero_description_pattern,
            quantity=Decimal(1),
            line_amount=Decimal(58),
            product_mapping_id=mapping.id,
        )
    )
    db.commit()

    # As a sync would have: every sale that can be matched takes its stock, so what's left on Batch matching is a
    # real question.
    SalesTraceabilityService(db).reconcile_org(org_id)
    db.commit()


def say(*parts) -> None:
    print("demo:", *parts)


def _state_file() -> Path:
    return ui_shots.HOME / "demo-orgs.json"


def _org_ids() -> list[uuid.UUID]:
    """The orgs `load` made. An org is only ever found by these ids: any tenant can be called "Demo · …"."""
    path = _state_file()
    return [uuid.UUID(org_id) for org_id in json.loads(path.read_text())["org_ids"]] if path.exists() else []


def _record(org) -> None:
    path = _state_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"org_ids": [str(org_id) for org_id in (*_org_ids(), org.id)]}))


def _orgs(db):
    from app.core.db.models.organisation import Organisation

    return db.query(Organisation).filter(Organisation.id.in_(_org_ids())).all()


def _make_org(db, name: str, email: str, password: str, on_created=None):
    from app.core.db.models.user import UserRole
    from app.core.db.repositories.feature_subscription_repo import FeatureSubscriptionRepository
    from app.core.db.repositories.organisation_repo import OrganisationRepository
    from app.core.security.auth_service import AuthService

    org = OrganisationRepository(db).create_org(name)
    if on_created:
        on_created(org)
    user = ui_shots.seed_user(db, org.id, email, UserRole.ADMIN)
    user.password_hash = AuthService.hash_password(password)
    # The offer being demonstrated is Compliance (NZ Alcohol).
    FeatureSubscriptionRepository(db).grant(org.id, "compliant")
    db.commit()
    return org, user


@contextmanager
def _own_brand():
    usual, ui_shots.BRAND = ui_shots.BRAND, BRAND
    try:
        yield
    finally:
        ui_shots.BRAND = usual


def _seed_history(db, org_id, user) -> None:
    """Everything the established business has beyond an admin and a plan."""
    from app.core.db.repositories.inventory_repo import InventoryRepository

    inv = InventoryRepository(db)

    def seed(kinds):
        for kind in kinds:
            getattr(ui_shots, f"_seed_{kind}")(db, org_id, inv)
            say(f"seeded {kind}")

    with _own_brand():
        seed(ESTABLISHED_SEEDS)
        _seed_exceptions(db, org_id, user)
        say("seeded exceptions (hold, credit and return, recall drill)")
        seed(LATER_SEEDS)
    _rename_namesake(db, org_id)
    _seed_prices(db, org_id)
    _seed_everyday(db, org_id, user)
    say("seeded everyday details (closed days, a product that isn't alcohol, a credited sale)")


def build(db, company: str, name: str, email: str, password: str, *, on_created=None):
    """Make one demo org ("new" or "established") with its history. Returns it and its admin.

    `on_created` is called with the org as soon as it exists, so a build that fails half way can
    still be found and deleted."""
    org, user = _make_org(db, name, email, password, on_created)
    if company == ESTABLISHED_COMPANY.key:
        _seed_history(db, org.id, user)
    return org, user


def cmd_load(_args) -> int:
    ui_shots._require_local()
    from app.core.db import db_session
    from app.core.db.models.organisation import Organisation

    db = db_session()
    if _org_ids():
        say("the demo orgs already exist; run `purge` first")
        return 2
    # Organisation names are unique, so an org loaded under another UI_SHOTS_HOME blocks this one.
    taken = db.query(Organisation.name).filter(Organisation.name.in_((NEW, ESTABLISHED))).all()
    if taken:
        say(f"not recorded in {_state_file()}, so `purge` will not touch it: {', '.join(name for (name,) in taken)}")
        say("run `purge` with the UI_SHOTS_HOME it was loaded with, or rename it, then load again")
        return 2
    run = uuid.uuid4().hex[:6]
    password = secrets.token_urlsafe(12)
    # Each recorded before its history is seeded, so a load that fails half way can still be purged.
    _, new_user = build(db, "new", NEW, f"demo-new-{run}@example.test", password, on_created=_record)
    _, user = build(
        db, "established", ESTABLISHED, f"demo-established-{run}@example.test", password, on_created=_record
    )
    say("ready. Sign in at /, with the password below for both:")
    say(f"  {NEW}: {new_user.email}")
    say(f"  {ESTABLISHED}: {user.email}")
    say(f"  password: {password}")
    return 0


def cmd_status(_args) -> int:
    ui_shots._require_local()
    from app.core.db import db_session
    from app.core.db.models.user import User

    db = db_session()
    orgs = _orgs(db)
    if not orgs:
        say("no demo orgs loaded")
    for org in orgs:
        emails = [u.email for u in db.query(User).filter(User.org_id == org.id)]
        say(f"{org.name}: {', '.join(emails)}")
    return 0


def cmd_purge(_args) -> int:
    ui_shots._require_local()
    from app.core.db import db_session

    org_ids = _org_ids()
    if not org_ids:
        say(f"nothing to purge: no demo orgs recorded in {_state_file()}")
        return 0
    db = db_session()
    names = [org.name for org in _orgs(db)]
    try:
        deleted = ui_shots.purge_seeded_orgs(db, org_ids)
    except Exception as error:  # noqa: BLE001 -- reported, and the ids kept so purge can be run again
        db.rollback()
        say(f"purge FAILED, the demo orgs are still there: {error}")
        return 1
    _state_file().unlink()
    say(f"purged {', '.join(names) or 'orgs that were already gone'} ({sum(deleted.values())} rows)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("load", "status", "purge"))
    args = parser.parse_args()
    return {"load": cmd_load, "status": cmd_status, "purge": cmd_purge}[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
