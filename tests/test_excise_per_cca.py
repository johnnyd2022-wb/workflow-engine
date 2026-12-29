"""An excise entry per CCA licence once a business works at several sites (GL-P07 A5).

Each removal belongs to the licence that covered the stock's place on the day it left, from
the Customs register (premises.licence_for_area); stock outside any licence was duty-paid
already. Each licence is lodged, reminded and listed on its own.
"""

import copy
import os
import random
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event

from app.core.db import engine
from app.core.db.models.organisation import Organisation
from app.core.db.models.site import Site
from app.core.db.models.stock_location import StockLocation
from app.features.compliant.models.customs_premises import CustomsCoverage, CustomsLicence
from app.features.compliant.models.excise import ExciseLodgement
from app.features.compliant.modules.nz_alcohol import excise, premises
from app.features.compliant.modules.nz_alcohol.duty_paid import DutyPaid
from app.features.compliant.service import ComplianceService
from tests.factories import OrganisationFactory, grant_multi_site
from tests.org_purge import purge_orgs
from tests.product_outputs import output_for
from tests.test_compliant_routes import flask_app  # noqa: F401 -- shared fixture
from tests.test_customs_premises import coverage_data, licence_data
from tests.test_excise import GIN, world  # noqa: F401 -- shared fixture
from tests.test_excise_old_rows import BATCH, LOT, NUMBER, make_old

AUG = date(2026, 8, 1)
HISTORIES = int(os.environ.get("EXCISE_HISTORIES", "4"))
TODAY = date(2026, 9, 5)
HOME_CONSUMPTION = {
    "destination_activity": "selling",
    "authority": "home_consumption",
    "evidence_reference": "Excise removal review",
    "measured_abv_percent": "44",
    "measurement_method": "hydrometric",
    "measured_on": "2026-08-20",
    "measurement_reference": "Hydrometer certificate",
    "volume_reference": "700 mL bottle record",
}


@pytest.fixture
def two_ccas(world):  # noqa: F811
    """A distillery under one licence (with a duty-paid shop) and a bond store under another."""
    db, org, client = world["db"], world["org"], world["client"]
    grant_multi_site(db, org.id)
    assert client.put("/api/core/sites/settings", json={"enabled": True}).status_code == 200
    main = db.query(Site).filter(Site.org_id == org.id, Site.is_default.is_(True)).one()
    bond = Site(id=uuid4(), org_id=org.id, name="Bond store", kind="storage", is_active=True)
    db.add(bond)
    db.flush()
    shop = StockLocation(id=uuid4(), org_id=org.id, site_id=main.id, name="Cellar door shop")
    db.add(shop)
    db.flush()
    lma = premises.add_licence(db, org.id, licence_data(number="CCA-1"))
    oss = premises.add_licence(db, org.id, licence_data(number="CCA-2", kind="oss"))
    premises.add_coverage(db, org.id, coverage_data(lma, main))
    premises.add_coverage(db, org.id, coverage_data(oss, bond))
    db.commit()

    def lot(batch, qty, site, location=None):
        return world["repo"].create_inventory_item(
            org_id=org.id,
            name=GIN,
            quantity=str(qty),
            unit="bottles",
            inventory_type="final_product",
            supplier_batch_number=batch,
            extra_data={"abv_percent": "44"},
            site_id=site.id,
            location_id=location.id if location else None,
            source_output_id=output_for(db, org.id, GIN),  # the world's gin, by identity (NAMEID-EXCISE)
        )

    at_main, at_bond, in_shop = lot("MAIN", 100, main), lot("BOND", 50, bond), lot("SHOP", 20, main, shop)
    db.commit()
    invoice = world["sell"](at_main, "10", date(2026, 8, 10), "INV-MAIN")
    world["sell"](at_bond, "5", date(2026, 8, 11), "INV-BOND")
    world["sell"](in_shop, "3", date(2026, 8, 12), "INV-SHOP")
    yield {**world, "lma": lma, "oss": oss, "source": at_main, "destination": at_bond, "invoice": invoice}
    db.rollback()
    from sqlalchemy import text

    from app.core.db.models.inventory_movement import InventoryMovement
    from app.core.db.models.site_transfer import SiteStockReceipt, SiteStockTransfer

    # Test-only evidence purge, as tests/test_site_transfers.py does: receipt proof is immutable.
    db.execute(text("SELECT set_config('app.migration_mode','1',true)"))
    db.query(InventoryMovement).filter(InventoryMovement.org_id == org.id).delete(synchronize_session=False)
    db.execute(
        text(
            "UPDATE inventory_items SET supplier_batch_number = CASE WHEN transfer_receipt_id IS NOT NULL THEN NULL "
            "ELSE supplier_batch_number END, transfer_receipt_id = NULL WHERE org_id = :org"
        ),
        {"org": org.id},
    )
    for model in (SiteStockReceipt, SiteStockTransfer):
        db.query(model).filter(model.org_id == org.id).delete(synchronize_session=False)
    db.query(ExciseLodgement).filter(ExciseLodgement.org_id == org.id).delete(synchronize_session=False)
    for model in (CustomsCoverage, CustomsLicence):
        db.query(model).filter(model.org_id == org.id).delete(synchronize_session=False)
    db.commit()


def _references(d):
    return sorted(r["reference"] for line in d["lines"] for r in line["removals"])


def test_each_licence_has_its_own_entry_and_duty_paid_stock_is_in_neither(two_ccas):
    db, org, lma, oss = two_ccas["db"], two_ccas["org"], two_ccas["lma"], two_ccas["oss"]
    first = excise.draft(db, org.id, AUG, "monthly", today=TODAY)
    assert first["per_cca"] is True
    assert [c["number"] for c in first["ccas"]] == ["CCA-1", "CCA-2"]
    assert first["cca"]["id"] == str(lma.id)  # the first by number unless one is asked for
    assert _references(first) == ["INV-MAIN"]
    bond = excise.draft(db, org.id, AUG, "monthly", today=TODAY, licence_id=oss.id)
    assert _references(bond) == ["INV-BOND"]
    # The cellar door shop has no licence of its own: its sale was duty-paid stock.
    assert "INV-SHOP" not in _references(first) + _references(bond)
    assert first["entry"]["complete"] is True and first["total_lal"] == "3.08"  # 10 x 0.7 L x 44%


def test_a_licence_from_another_business_or_period_is_refused(two_ccas):
    db, org = two_ccas["db"], two_ccas["org"]
    with pytest.raises(ValueError, match="in force in this period"):
        excise.draft(db, org.id, AUG, "monthly", today=TODAY, licence_id=uuid4())


def test_each_licence_is_lodged_on_its_own(two_ccas):
    db, org, lma, oss = two_ccas["db"], two_ccas["org"], two_ccas["lma"], two_ccas["oss"]
    with pytest.raises(ValueError, match="choose the licence"):
        excise.lodge(db, org.id, AUG, "monthly", date(2026, 9, 5), None, None, today=TODAY)
    record = excise.lodge(db, org.id, AUG, "monthly", date(2026, 9, 5), "E-1", None, today=TODAY, licence_id=lma.id)
    db.commit()
    assert record.licence_id == lma.id and record.snapshot["cca"]["number"] == "CCA-1"
    assert excise.draft(db, org.id, AUG, "monthly", today=TODAY, licence_id=lma.id)["status"] == "lodged"
    bond = excise.draft(db, org.id, AUG, "monthly", today=TODAY, licence_id=oss.id)
    assert bond["status"] == "draft"
    assert [c["lodged"] for c in bond["ccas"]] == [True, False]
    with pytest.raises(ValueError, match="already recorded"):
        excise.lodge(db, org.id, AUG, "monthly", date(2026, 9, 5), None, None, today=TODAY, licence_id=lma.id)
    excise.lodge(db, org.id, AUG, "monthly", date(2026, 9, 6), "E-2", None, today=TODAY, licence_id=oss.id)
    db.commit()
    assert db.query(ExciseLodgement).filter_by(org_id=org.id, period_start=AUG).count() == 2


def test_a_late_sale_is_carried_by_its_own_licence_only(two_ccas):
    db, org, lma, oss = two_ccas["db"], two_ccas["org"], two_ccas["lma"], two_ccas["oss"]
    for licence in (lma, oss):
        excise.lodge(db, org.id, AUG, "monthly", date(2026, 9, 5), None, None, today=TODAY, licence_id=licence.id)
    db.commit()
    bond_lot = next(i for i in two_ccas["repo"].list_inventory_items(org.id) if i.supplier_batch_number == "BOND")
    two_ccas["sell"](bond_lot, "1", date(2026, 8, 30), "INV-LATE")
    sept_bond = excise.draft(db, org.id, date(2026, 9, 1), "monthly", today=date(2026, 10, 5), licence_id=oss.id)
    sept_main = excise.draft(db, org.id, date(2026, 9, 1), "monthly", today=date(2026, 10, 5), licence_id=lma.id)
    assert [a["reference"] for a in sept_bond["adjustments"]] == ["INV-LATE"]
    assert sept_main["adjustments"] == []


def test_the_reminder_and_api_name_the_licence(two_ccas):
    db, org, client, lma, oss = (two_ccas[k] for k in ("db", "org", "client", "lma", "oss"))
    profile = ComplianceService(db).get_profile(org.id)
    profile.settings = {**profile.settings, "excise_tracking_from": "2026-08-01"}
    db.commit()
    alert = excise.reminder(db, org.id, profile, today=TODAY)
    assert "(CCA-1)" in alert["title"] and "1 other CCA entry is also due" in alert["description"]
    assert alert["href"].endswith(f"&cca={lma.id}")

    got = client.get(f"/api/compliant/nz-alcohol/excise?period=2026-08-01&cca={oss.id}").get_json()["draft"]
    assert got["cca"]["number"] == "CCA-2" and _references(got) == ["INV-BOND"]
    assert client.get("/api/compliant/nz-alcohol/excise?period=2026-08-01&cca=nope").status_code == 400
    # Lodging needs the licence; the API records it.
    refused = client.post(
        "/api/compliant/nz-alcohol/excise/lodge", json={"period_start": "2026-08-01", "period_end": "2026-08-31"}
    )
    assert refused.status_code == 400
    made = client.post(
        "/api/compliant/nz-alcohol/excise/lodge",
        json={
            "period_start": "2026-08-01",
            "period_end": "2026-08-31",
            "lodged_on": "2026-09-05",
            "cca": str(oss.id),
        },
    )
    assert made.status_code == 201, made.get_json()
    assert made.get_json()["draft"]["status"] == "lodged" and made.get_json()["draft"]["cca"]["number"] == "CCA-2"
    periods = client.get(f"/api/compliant/nz-alcohol/excise/periods?cca={oss.id}").get_json()["periods"]
    assert next(p for p in periods if p["period_start"] == "2026-08-01")["status"] == "lodged"
    periods = client.get(f"/api/compliant/nz-alcohol/excise/periods?cca={lma.id}").get_json()["periods"]
    assert next(p for p in periods if p["period_start"] == "2026-08-01")["status"] == "not lodged"
    # The reminder moves on to the licence still to lodge.
    alert = excise.reminder(db, org.id, profile, today=TODAY)
    assert "(CCA-1)" in alert["title"] and "also due" not in alert["description"]


def test_without_licences_nothing_can_be_lodged_or_called_nil(world):  # noqa: F811
    db, org, client = world["db"], world["org"], world["client"]
    grant_multi_site(db, org.id)
    assert client.put("/api/core/sites/settings", json={"enabled": True}).status_code == 200
    d = excise.draft(db, org.id, AUG, "monthly", today=TODAY)
    assert d["entry"] is None and d["nil_return"] is None and d["ccas"] == []
    assert d["problems"][0]["product"] == "CCA licences"
    profile = ComplianceService(db).get_profile(org.id)
    profile.settings = {**profile.settings, "excise_tracking_from": "2026-08-01"}
    db.commit()
    alert = excise.reminder(db, org.id, profile, today=TODAY)
    assert alert["href"] == "/compliant/nz-alcohol/premises" and "nil" not in alert["title"].lower()


def test_a_single_site_business_is_unchanged(world):  # noqa: F811
    db, org = world["db"], world["org"]
    vat = world["lot"]("VAT", 10)
    world["sell"](vat, "2", date(2026, 8, 3), "INV-ONE")
    d = excise.draft(db, org.id, AUG, "monthly", today=TODAY)
    assert d["per_cca"] is False and d["cca"] is None and _references(d) == ["INV-ONE"]
    record = excise.lodge(db, org.id, AUG, "monthly", TODAY, None, None, today=TODAY)
    assert record.licence_id is None


def _dispatch_for_home_consumption(two_ccas, to_shop=True, **approval):
    """Six bottles from the bond store to the duty-paid cellar door shop, through the real NZ policy."""
    from app.core.db.models.user import User
    from app.features.compliant.platform.stock_movements import evaluate_stock_movement, prepare_stock_movement
    from app.features.site_transfers import service

    db, org = two_ccas["db"], two_ccas["org"]
    shop = (
        db.query(StockLocation).filter(StockLocation.org_id == org.id, StockLocation.name == "Cellar door shop").one()
    )
    bond_lot = next(i for i in two_ccas["repo"].list_inventory_items(org.id) if i.supplier_batch_number == "BOND")
    actor = db.query(User).filter(User.org_id == org.id).first()
    transfer, _ = service.dispatch(
        db,
        org.id,
        actor.id,
        str(uuid4()),
        {
            "source_item_id": str(bond_lot.id),
            "destination_site_id": str(shop.site_id),
            "destination_location_id": str(shop.id) if to_shop else None,
            "quantity": "6",
            "carrier": "Own van",
            "consignment_reference": "MV-HOME",
            "occurred_on": "2026-08-20",
            "approval": {**HOME_CONSUMPTION, **approval},
        },
        evaluate_stock_movement,
        prepare_stock_movement,
    )
    db.commit()
    return transfer


def test_a_move_for_further_manufacture_is_registered_and_not_charged(two_ccas):
    from app.features.compliant.modules.nz_alcohol.movement_excise import cca_movement_register

    db, org, oss = two_ccas["db"], two_ccas["org"], two_ccas["oss"]
    transfer = _dispatch_for_home_consumption(
        two_ccas, to_shop=False, authority="further_manufacture", destination_activity="manufacturing"
    )
    register = cca_movement_register(db, org.id, AUG, date(2026, 9, 1))
    (movement,) = [m for g in register["licences"] for m in g["movements"] if m["transfer_id"] == str(transfer.id)]
    assert movement["treatment"] == "recorded_excise_unpaid_transfer" and register["unresolved_movements"] == []
    bond = excise.draft(db, org.id, AUG, "monthly", today=TODAY, licence_id=oss.id)
    assert _references(bond) == ["INV-BOND"]


def test_the_entry_uses_the_strength_tested_for_the_dispatch(two_ccas):
    """Customs charges on the tested strength. The lot says 44%; the test before it left said 45%."""
    db, org, oss = two_ccas["db"], two_ccas["org"], two_ccas["oss"]
    transfer = _dispatch_for_home_consumption(two_ccas, measured_abv_percent="45")
    bond = excise.draft(db, org.id, AUG, "monthly", today=TODAY, licence_id=oss.id)
    rows = {r["reference"]: r for line in bond["lines"] for r in line["removals"]}
    moved = rows["Dispatched to Main site (MV-HOME)"]
    assert (moved["abv_percent"], moved["lal"]) == ("45", "1.89")  # 6 x 0.7 L x 45%
    assert transfer.decision_snapshot["removal_basis"]["measured_abv_percent"] == "45"
    assert rows["INV-BOND"]["abv_percent"] == "44"  # a sale still uses the lot's own


def test_a_removal_for_home_consumption_between_sites_is_in_its_source_entry(two_ccas):
    """Dispatched from the bond store to the duty-paid cellar door shop for home consumption:
    a removal from the bond's licence on the dispatch date."""
    db, org, oss = two_ccas["db"], two_ccas["org"], two_ccas["oss"]
    transfer = _dispatch_for_home_consumption(two_ccas)
    bond = excise.draft(db, org.id, AUG, "monthly", today=TODAY, licence_id=oss.id)
    assert _references(bond) == ["Dispatched to Main site (MV-HOME)", "INV-BOND"]
    moved = next(r for line in bond["lines"] for r in line["removals"] if r["reference"].startswith("Dispatched"))
    assert moved["kind"] == "moved_out" and moved["quantity"] == "6" and moved["date"] == "2026-08-20"
    main = excise.draft(db, org.id, AUG, "monthly", today=TODAY, licence_id=two_ccas["lma"].id)
    assert _references(main) == ["INV-MAIN"]  # not the destination's removal
    assert transfer.decision_snapshot["tax_status"] == "home_consumption_excise_due"


def test_an_extra_found_after_lodging_goes_on_the_next_entry_and_the_lodged_one_stays(two_ccas):
    """S2S-SITES-MOVES. Two more bottles arrive than were dispatched in August, once August is lodged: the lodged
    figures stay as filed, and September's draft names the two bottles, their date and the period they belong to."""
    from app.features.compliant.platform.stock_movements import evaluate_stock_movement, prepare_stock_movement
    from app.features.site_transfers import service

    db, org, oss = two_ccas["db"], two_ccas["org"], two_ccas["oss"]
    september = date(2026, 9, 1)

    def draft(start):
        return excise.draft(db, org.id, start, "monthly", today=date(2026, 10, 5), licence_id=oss.id)

    transfer = _dispatch_for_home_consumption(two_ccas)
    excise.lodge(db, org.id, AUG, "monthly", date(2026, 9, 5), "E-1", None, today=TODAY, licence_id=oss.id)
    db.commit()
    lodged = draft(AUG)
    assert lodged["status"] == "lodged" and draft(september)["adjustments"] == []
    service.receive_with_extra(
        db,
        org.id,
        transfer.created_by_user_id,
        transfer.id,
        str(uuid4()),
        {
            "quantity": "8",
            "occurred_on": "2026-08-21",
            "confirm_extra": True,
            "extra_reason": "Miscounted when loading",
            "approval": HOME_CONSUMPTION,
        },
        evaluate_stock_movement,
        prepare_stock_movement,
    )
    db.commit()
    assert draft(AUG) == lodged
    [late] = draft(september)["adjustments"]
    assert (late["quantity"], late["date"], late["belongs_to"]) == ("2", "2026-08-20", "2026-08-01")
    assert late["reference"] == "Dispatched to Main site (MV-HOME)" and late["lal"] == "0.616"  # 2 x 0.7 L x 44%


def test_a_dispatched_lot_is_looked_up_inside_its_own_organisation(two_ccas):
    """EXCISE-SITE-READ-SCOPE. The lookup names the organisation itself, so it holds in the paths the automatic
    tenant filter doesn't cover (workers, the CLI), and another business gets nothing."""
    db, org, oss = two_ccas["db"], two_ccas["org"], two_ccas["oss"]
    _dispatch_for_home_consumption(two_ccas)
    db.expire_all()
    other = OrganisationFactory()
    db.commit()
    reads = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if "FROM inventory_items" in statement:
            reads.append((statement.split("WHERE", 1)[-1], parameters))

    event.listen(engine, "before_cursor_execute", record)
    try:
        mine = excise._site_transfer_removals(db, org.id, AUG, date(2026, 9, 1), oss.id)
        theirs = excise._site_transfer_removals(db, other.id, AUG, date(2026, 9, 1), oss.id)
    finally:
        event.remove(engine, "before_cursor_execute", record)
        purge_orgs(db, [other.id])
    assert [(r.reference, r.item.org_id) for r in mine] == [("Dispatched to Main site (MV-HOME)", org.id)]
    assert theirs == []
    assert reads and all("inventory_items.org_id = " in where for where, _ in reads), reads
    assert all(org.id in values.values() for _, values in reads), reads


def test_licensed_status_comes_from_the_register_not_the_area_flag(two_ccas):
    """With several sites the Customs register decides what is inside the licensed area: the
    cellar door shop has no record of its own, so it is outside even if its flag says inside."""
    db, org, client = two_ccas["db"], two_ccas["org"], two_ccas["client"]
    shop = (
        db.query(StockLocation).filter(StockLocation.org_id == org.id, StockLocation.name == "Cellar door shop").one()
    )
    shop.inside_licensed_area = True  # a stale flag
    db.commit()
    main = next(s for s in client.get("/api/core/sites/choices").get_json()["sites"] if s["is_default"])
    assert main["main_area_licensed"] is True
    assert {a["name"]: a["inside_licensed_area"] for a in main["areas"]} == {"Cellar door shop": False}
    # Moving from the licensed main floor into the shop crosses the boundary: refused as one step.
    main_lot = next(i for i in two_ccas["repo"].list_inventory_items(org.id) if i.supplier_batch_number == "MAIN")
    with pytest.raises(ValueError, match="licensed area"):
        two_ccas["repo"].move_lot(org.id, main_lot.id, "1", shop.id, date(2026, 9, 1))


@pytest.mark.parametrize("lodged", [False, True])
@pytest.mark.parametrize("seed", [0, 1, 2])
def test_random_resales_after_a_declared_sale_changes_licence(two_ccas, seed, lodged):
    import random

    from app.core.backend.event_writer import EventWriter
    from app.core.domain.inventory_quantity_guard import allow_inventory_quantity_write
    from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
    from tests.test_excise_duty_paid import charged, free

    db, org = two_ccas["db"], two_ccas["org"]
    source, destination = two_ccas["source"], two_ccas["destination"]
    main, bond = two_ccas["lma"], two_ccas["oss"]
    invoice = two_ccas["invoice"]
    sept, later = date(2026, 9, 1), date(2027, 2, 5)
    rng = random.Random(seed)

    def lodge(month):
        for licence in rng.sample([main, bond], 2):
            excise.lodge(db, org.id, month, "monthly", later, None, None, today=later, licence_id=licence.id)
            db.commit()

    def adjust(item, sale, delta):
        reason = "sales_fifo_reversal" if delta > 0 else "sales_fifo_consumption"
        with allow_inventory_quantity_write(reason):
            item.quantity += delta
            db.flush()
        EventWriter(db, org.id).emit(
            event_type="inventory_item.quantity_adjusted",
            entity_type="inventory_item",
            entity_id=item.id,
            payload={"reason": reason, "delta": str(delta), "reference": f"xero:{sale.xero_invoice_id}:l1"},
        )
        db.commit()

    adjust(source, invoice, -10)
    lodge(AUG)
    adjust(source, invoice, 10)
    old = db.query(SalesFifoAllocation).filter_by(org_id=org.id, xero_invoice_id=invoice.xero_invoice_id).one()
    db.delete(old)
    db.flush()
    db.add(
        SalesFifoAllocation(
            org_id=org.id,
            xero_invoice_id=invoice.xero_invoice_id,
            xero_line_key="l1",
            inventory_item_id=destination.id,
            product_name=destination.name,
            quantity=10,
            unit=destination.unit,
        )
    )
    adjust(destination, invoice, -10)
    assert charged(excise.draft(db, org.id, sept, "monthly", today=later, licence_id=bond.id)) == 10
    if lodged:
        lodge(sept)
    first = rng.randint(1, 10)
    for units in (first, 12 - first):
        sale = two_ccas["sell"](source, str(units), date(2027, 1, 10))
        adjust(source, sale, -units)
    draft = excise.draft(db, org.id, date(2027, 1, 1), "monthly", today=later, licence_id=main.id)
    assert (charged(draft), free(draft)) == (2, 10)


def _resell(two_ccas, day, *parts):
    """The sale as it is now: ``(batch, units)`` for each of its lines."""
    from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation

    db, invoice = two_ccas["db"], two_ccas["invoice"]
    mine = {"org_id": two_ccas["org"].id, "xero_invoice_id": invoice.xero_invoice_id}
    db.query(SalesFifoAllocation).filter_by(**mine).delete()
    invoice.date = day
    for line, (item, units) in enumerate(parts):
        db.add(
            SalesFifoAllocation(
                **mine,
                xero_line_key=f"l{line}",
                inventory_item_id=item.id,
                product_name=item.name,
                quantity=units,
                unit=item.unit,
            )
        )
    db.commit()


def test_a_sale_an_entry_found_already_declared_is_still_sold_afterwards(two_ccas):
    """Ten in August; then five, from another batch, in September. September's entry lists the other five as a credit.
    The five sold are on no line of it, yet October has no credit for them."""
    db, org, main = two_ccas["db"], two_ccas["org"], two_ccas["lma"].id
    second = two_ccas["repo"].create_inventory_item(
        org_id=org.id,
        name=GIN,
        quantity="100",
        unit="bottles",
        inventory_type="final_product",
        supplier_batch_number="MAIN-2",
        extra_data={"abv_percent": "44"},
        site_id=two_ccas["source"].site_id,
        source_output_id=two_ccas["source"].source_output_id,
    )
    later, said = date(2026, 12, 5), []
    for month in (AUG, date(2026, 9, 1)):
        entry = excise.lodge(db, org.id, month, "monthly", later, None, None, today=later, licence_id=main)
        said.append([row["quantity"] for row in entry.snapshot["returns"]])
        _resell(two_ccas, date(2026, 9, 17), (second, 5))
    october = excise.draft(db, org.id, date(2026, 10, 1), "monthly", today=later, licence_id=main)
    assert (said, october["returns"], october["adjustments"]) == ([[], ["5"]], [], [])


@pytest.mark.parametrize("seed", range(HISTORIES))
def test_each_licence_declares_what_it_sold_and_no_bottle_twice(two_ccas, seed):
    """One sale, split, resized, redated and moved between two batches of each licence, around both licences' entries.

    After every step, for each licence and so for the business: what it charged for is all it sold, and any more than
    that is listed as a possible credit."""
    from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
    from tests.test_excise_duty_paid import charged

    db, org, invoice = two_ccas["db"], two_ccas["org"], two_ccas["invoice"]
    main, bond = two_ccas["lma"].id, two_ccas["oss"].id
    rng, later = random.Random(seed), date(2027, 2, 5)
    months = [date(2026, month, 1) for month in (8, 9, 10, 11)]
    lots = {main: [two_ccas["source"]], bond: [two_ccas["destination"]]}
    for licence, (item,) in list(lots.items()):
        lots[licence].append(
            two_ccas["repo"].create_inventory_item(
                org_id=org.id,
                name=GIN,
                quantity="100",
                unit="bottles",
                inventory_type="final_product",
                supplier_batch_number=f"{item.supplier_batch_number}-2",
                extra_data={"abv_percent": "44"},
                site_id=item.site_id,
                source_output_id=item.source_output_id,
            )
        )
    other = (
        two_ccas["db"]
        .query(SalesFifoAllocation)
        .filter(SalesFifoAllocation.org_id == org.id, SalesFifoAllocation.xero_invoice_id != invoice.xero_invoice_id)
    )
    other.delete(synchronize_session=False)
    db.commit()
    sold, lowest = {main: 10, bond: 0}, {main: 10, bond: 0}
    entries, todo, told = {main: [], bond: []}, {main: list(months), bond: list(months)}, []

    def draft(licence, month):
        return excise.draft(db, org.id, month, "monthly", today=later, licence_id=licence)

    def units(rows):
        return sum((Decimal(row["quantity"]) for row in rows), Decimal(0))

    for _step in range(12):
        if rng.random() < 0.45:
            licence = rng.choice([main, bond])
            if len(todo[licence]) == 1:
                continue
            month = todo[licence].pop(0)
            entry = excise.lodge(db, org.id, month, "monthly", later, None, None, today=later, licence_id=licence)
            entries[licence].append(entry.snapshot)
            told.append(f"lodge {'main' if licence == main else 'bond'} {month}")
        else:
            sold, parts = {main: 0, bond: 0}, []
            day = rng.choice(months).replace(day=rng.randint(1, 28))
            for _line in range(rng.randint(1, 3)):
                licence, quantity = rng.choice([main, bond]), rng.randint(1, 6)
                parts.append((rng.choice(lots[licence]), quantity))
                sold[licence] += quantity
            _resell(two_ccas, day, *parts)
            told.append(f"{day} {[(item.supplier_batch_number, quantity) for item, quantity in parts]}")
        db.commit()
        for licence in (main, bond):
            following, *others = [draft(licence, month) for month in todo[licence]]
            assert draft(licence, todo[licence][0]) == following  # reading it changes nothing
            own = [Decimal(line["units"]) for d in others for line in d["lines"]]
            paid = sum(map(charged, [*entries[licence], following])) + sum(own)
            credit = sum(units(d["returns"]) for d in [*entries[licence], following])
            now = sold[licence]
            lowest[licence] = min(lowest[licence], now)
            story = f"{told} licence {'main' if licence == main else 'bond'}: sold {now}, paid {paid}, credit {credit}"
            assert paid >= now and paid - now <= credit <= paid - lowest[licence], story


def _lodged_as_one_site(two_ccas, shape):
    """August lodged before several sites were switched on, on an entry that names sales by number alone. Returns what
    it said when it was lodged."""
    db, org = two_ccas["db"], two_ccas["org"]
    db.query(Organisation).filter_by(id=org.id).update({"multiple_sites_enabled": False})
    db.commit()
    entry = excise.lodge(db, org.id, AUG, "monthly", TODAY, None, None, today=TODAY)
    said = copy.deepcopy(entry.snapshot)
    make_old(entry, shape)
    db.query(Organisation).filter_by(id=org.id).update({"multiple_sites_enabled": True})
    db.commit()
    return said


def test_a_sale_an_old_one_site_entry_may_have_is_listed_by_its_licence(two_ccas):
    """Codex on !1074: INV-MAIN had 10 bottles on August's entry. As INV-NEW with 16 it was on neither licence's
    September entry: 6 bottles, $119.52, with nothing said."""
    db, org, later = two_ccas["db"], two_ccas["org"], date(2026, 11, 5)
    _lodged_as_one_site(two_ccas, LOT)
    two_ccas["invoice"].invoice_number = "INV-NEW"
    _resell(two_ccas, date(2026, 9, 10), (two_ccas["source"], 16))

    def listed(month, key):
        draft = excise.draft(db, org.id, month, "monthly", today=later, licence_id=two_ccas[key].id)
        return [(row["reference"], row["quantity"]) for row in draft["to_check"]]

    september, october = date(2026, 9, 1), date(2026, 10, 1)
    assert (listed(september, "lma"), listed(september, "oss")) == ([("INV-NEW", "16")], [])
    # Still, once this licence has an entry of its own.
    excise.lodge(db, org.id, september, "monthly", later, None, None, today=later, licence_id=two_ccas["lma"].id)
    db.commit()
    assert (listed(october, "lma"), listed(october, "oss")) == ([("INV-NEW", "16")], [])


@pytest.mark.parametrize("switched", [False, True], ids=["by licence", "switched on"])
def test_a_sale_to_check_no_entry_can_show_is_listed_until_it_is_settled(two_ccas, switched):
    """Codex on !1074: CCA-1 ended with August, which was lodged by licence or, before several sites, as one. INV-MAIN's
    10 bottles became INV-NEW's 16, and no entry was left to say so: $119.52 neither charged nor flagged."""
    db, org, lma, later = two_ccas["db"], two_ccas["org"], two_ccas["lma"], date(2026, 11, 5)
    if switched:
        _lodged_as_one_site(two_ccas, LOT)
    else:
        make_old(excise.lodge(db, org.id, AUG, "monthly", TODAY, None, None, today=TODAY, licence_id=lma.id), LOT)
    lma.valid_until = date(2026, 8, 31)
    two_ccas["invoice"].invoice_number = "INV-NEW"
    _resell(two_ccas, date(2026, 8, 10), (two_ccas["source"], 16))
    profile = SimpleNamespace(
        settings={"excise_frequency": "monthly", "excise_tracking_from": "2026-08-01"}, created_at=None
    )
    (left,) = excise.position(db, org.id, profile, today=later)["on_no_entry"]
    assert (left["reference"], left["quantity"], left["still"], left["licence"]) == (
        "INV-NEW",
        "16",
        "to_check",
        "CCA-1",
    )
    for month in (AUG, date(2026, 9, 1), date(2026, 10, 1)):
        for entry in excise.entries(db, org.id, month, "monthly", today=later):
            assert "INV-NEW" not in [row["reference"] for row in entry["adjustments"]] and not (
                entry["status"] == "draft" and entry["to_check"]
            )
    assert "1 sale is on no excise entry" in excise.reminder(db, org.id, profile, today=later)["description"]
    # With every other entry lodged, that is all the reminder is for.
    for month in (AUG, date(2026, 9, 1), date(2026, 10, 1)):
        for entry in excise.entries(db, org.id, month, "monthly", today=later):
            if entry["status"] == "draft":
                excise.lodge(
                    db, org.id, month, "monthly", later, None, None, today=later, licence_id=UUID(entry["cca"]["id"])
                )
    alert = excise.reminder(db, org.id, profile, today=later)
    assert (alert["id"], alert["title"]) == ("excise-on-no-entry", "1 sale is on no excise entry")


def test_a_sale_to_check_is_listed_before_any_licence_is_registered(two_ccas):
    """Several sites on, no licence yet: the only draft says to register one."""
    db, org = two_ccas["db"], two_ccas["org"]
    _lodged_as_one_site(two_ccas, LOT)
    for model in (CustomsCoverage, CustomsLicence):
        db.query(model).filter_by(org_id=org.id).delete()
    two_ccas["invoice"].invoice_number = "INV-NEW"
    _resell(two_ccas, date(2026, 8, 10), (two_ccas["source"], 16))
    (left,) = excise.not_on_an_entry(db, org.id, "monthly", date(2026, 11, 5), DutyPaid(db, org.id))
    assert (left["reference"], left["still"], left["licence"]) == ("INV-NEW", "to_check", None)


def test_an_entry_with_only_a_sale_to_check_is_no_nil_return(two_ccas):
    db, org, lma = two_ccas["db"], two_ccas["org"], two_ccas["lma"]
    september, later = date(2026, 9, 1), date(2026, 11, 5)
    make_old(excise.lodge(db, org.id, AUG, "monthly", TODAY, None, None, today=TODAY, licence_id=lma.id), LOT)
    two_ccas["invoice"].invoice_number = "INV-NEW"
    _resell(two_ccas, date(2026, 8, 10), (two_ccas["source"], 16))
    entry = excise.lodge(db, org.id, september, "monthly", later, None, None, today=later, licence_id=lma.id)
    assert entry.snapshot["to_check"] and not entry.snapshot["lines"] and entry.nil_return is False


@pytest.mark.parametrize("switched", [False, True], ids=["by licence", "switched on"])
@pytest.mark.parametrize("seed", range(int(os.environ.get("EXCISE_HISTORIES", "8"))))
def test_every_bottle_is_on_an_entry_charged_for_or_asked_about(two_ccas, seed, switched):
    """Sales of old entries are renumbered, resized and moved, and licences end, in a random order. After every step, for
    every sale and exactly: what left is on an entry, or charged for or to check on one people can still open, or on the
    summary's list of what no entry shows. Licences end before, at and after their first separate entry."""
    db, org, rng, later = two_ccas["db"], two_ccas["org"], random.Random(seed), date(2027, 1, 5)
    months = [date(2026, month, 1) for month in (8, 9, 10, 11, 12)]
    lots = {"lma": two_ccas["source"], "oss": two_ccas["destination"]}
    sales, early = {two_ccas["invoice"]: ("lma", 10)}, rng.random() < 0.5
    for step in range(3):
        key, units = rng.choice(["lma", "oss"]), rng.randint(1, 9)
        day = rng.choice(months[:1] if early else months[:4]).replace(day=rng.randint(1, 28))
        sales[two_ccas["sell"](lots[key], str(units), day, f"INV-{step}")] = key, units
    shape = rng.choice([LOT, BATCH, NUMBER])
    declared, told = defaultdict(Decimal), [shape, *((i.invoice_number, i.date, *what) for i, what in sales.items())]

    def count(into, rows):
        for row in rows:
            into[row["invoice_id"]] += Decimal(row["quantity"])

    def charges(entry):
        return [*(row for line in entry["lines"] for row in line["removals"]), *entry["adjustments"]]

    def still_to_lodge():
        paid, found = DutyPaid(db, org.id), defaultdict(list)
        for month in months:
            for entry in excise.entries(db, org.id, month, "monthly", today=later, paid=paid):
                if entry["status"] != "lodged" and entry["cca"]:  # no licence at all by then: nobody's
                    found[entry["cca"]["id"]].append(entry)
        return found

    def lodge(month, licence):
        entry = excise.lodge(db, org.id, month, "monthly", later, None, None, today=later, licence_id=licence)
        count(declared, charges(entry.snapshot))
        return entry

    if switched:
        count(declared, charges(_lodged_as_one_site(two_ccas, shape)))
    else:
        for key in lots:
            make_old(lodge(AUG, two_ccas[key].id), shape)
        db.commit()
    if early:  # before any separate entry when several sites were switched on since, else right after the first
        key = rng.choice(["lma", "oss"])
        two_ccas[key].valid_until = date(2026, 8, 31)
        told.append(("end", key, two_ccas[key].valid_until))
        db.commit()
    for step in range(10):
        what = rng.choice(["number", "size", "size", "date", "lodge", "end"])
        invoice = rng.choice(list(sales))
        key, units = sales[invoice]
        ends = two_ccas[key].valid_until
        if what == "lodge":
            entries = rng.choice(list(still_to_lodge().values()) or [[]])
            if entries:
                month = date.fromisoformat(entries[0]["period_start"])
                lodge(month, UUID(entries[0]["cca"]["id"]))
                told.append(("lodge", month, entries[0]["cca"]["number"]))
        elif what == "end":
            last = max(i.date for i, (at, _units) in sales.items() if at == key)
            two_ccas[key].valid_until = ends or rng.choice([m for m in months[1:] if m > last]) - timedelta(days=1)
            told.append(("end", key, two_ccas[key].valid_until))
        else:
            if what == "number":
                invoice.invoice_number = f"NEW-{step}"
            elif what == "size":
                units = rng.randint(1, 16)
            day = invoice.date
            if what == "date":
                day = rng.choice([m for m in months[:4] if not ends or m < ends]).replace(day=rng.randint(1, 28))
            _resell({**two_ccas, "invoice": invoice}, day, (lots[key], units))
            sales[invoice] = key, units
            told.append((what, invoice.invoice_number, day, key, units))
        db.commit()
        charged, asked, listed = defaultdict(Decimal), defaultdict(Decimal), []
        for drafts in still_to_lodge().values():
            # What is late or to check is on each until one is lodged: the last has all of it.
            count(charged, [row for draft in drafts for line in draft["lines"] for row in line["removals"]])
            count(charged, drafts[-1]["adjustments"])
            count(asked, drafts[-1]["to_check"])
            listed += [row["record"] for row in drafts[-1]["to_check"]]
        for row in excise.not_on_an_entry(db, org.id, "monthly", later, DutyPaid(db, org.id)):
            count(charged if row["still"] == "to_charge" else asked, [row])
            listed.append(row["record"])
        assert len(listed) == len(set(listed)), told
        for invoice, (_key, units) in sales.items():
            there, owed, open_ones = (rows[invoice.xero_invoice_id] for rows in (declared, charged, asked))
            missing = max(units - there, 0)
            counts = f"{invoice.invoice_number}: {units} left, {there} on an entry, {owed} charged, {open_ones} asked"
            story = "\n".join(map(str, ["", counts, *told]))
            assert missing <= owed + open_ones, story
            # Until !1058, a month lodged as one site is offered to each licence again.
            assert switched or (owed <= missing and owed + open_ones <= units), story
