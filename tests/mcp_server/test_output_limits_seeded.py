# ruff: noqa: F811
"""Design review M3 on real data: a Whistlebird-sized organisation answers every operation within 32 KB.

Twelve botanicals go into eight gin batches, with sixty more lots and sixty invoices. Before M3 the forward
trace of one juniper lot was 95 KB and a page of lots 57 KB. Each operation's compact shape now brings the
traces back whole, and a full page still comes back cut by whole rows, with the counts, instead of 57 KB.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from app.features.crm.models.xero_invoice import XeroInvoice
from bize_mcp.shaping import MAX_RESULT_BYTES
from tests.costing_helpers import complete, login, lot, price, produced_lots, workflow
from tests.mcp_oauth.conftest import flask_app  # noqa: F401 - used by showcase_world
from tests.mcp_oauth.support import make_client, mint_grant
from tests.mcp_server.support import FlaskTransport, Mcp
from tests.openapi.seeds import SEEDS, showcase_world  # noqa: F401 - shared test data

BOTANICALS = ["Juniper", "Coriander", "Angelica", "Orris", "Cassia", "Lemon peel", "Orange peel", "Cardamom"]
BOTANICALS += ["Licorice", "Cubeb", "Kawakawa", "Horopito"]
BATCHES = 8


@pytest.fixture(scope="module")
def sized_org(showcase_world):
    world, db, org = showcase_world, showcase_world.db, showcase_world.org
    # showcase_world holds the app context open: a nested one would end the session it shares on exit.
    session = login(world.app, world.admin.email)
    botanicals = []
    for i, name in enumerate(BOTANICALS):
        item = lot(db, org.id, name, 100, "kg", supplier="Botanical Supplies", supplier_batch_number=f"SB-{i:04d}")
        price(db, org.id, item.id, 50 + i, 100)
        botanicals.append(item)
    for _ in range(BATCHES):
        execution, (macerate_step, gin_step) = workflow(
            db, org.id, [[{"name": "Macerate", "unit": "L"}], [{"name": "Gin", "unit": "bottles"}]]
        )
        outputs = [{"name": "Macerate", "quantity": 100, "unit": "L"}]
        complete(session, execution, macerate_step, [(b, 1, "kg") for b in botanicals], outputs)
        (macerate,) = produced_lots(db, org.id, macerate_step.id)
        outputs = [{"name": "Gin", "quantity": 140, "unit": "bottles"}]
        complete(session, execution, gin_step, [(macerate, 100, "L")], outputs)
        (gin,) = produced_lots(db, org.id, gin_step.id)
    for i in range(60):
        lot(db, org.id, f"Bottle 700 mL carton {i}", 120, "each", supplier="Glass Co", supplier_batch_number=f"G{i}")
    for i in range(60):
        db.add(
            XeroInvoice(
                org_id=org.id,
                xero_invoice_id=f"sized-{org.id}-{i}",
                xero_tenant_id="sized",
                invoice_number=f"SIZED-{i:04d}",
                invoice_type="ACCREC",
                status="AUTHORISED",
                sub_total=300,
                total_tax=45,
                total=345,
                amount_due=345,
                currency_code="NZD",
                date=date.today() - timedelta(days=i * 3),
            )
        )
    db.commit()
    world.ids.update(gin_lot=str(gin.id), juniper=str(botanicals[0].id), execution=str(execution.id))
    with Mcp(FlaskTransport(world.app)) as harness:
        yield world, harness


def _token(world) -> str:
    """A grant for one test: execute is limited to 30 calls a minute per grant."""
    _grant, access, _refresh = mint_grant(world.db, world.admin, make_client(world.db))
    return access


def _params(world, operation_id: str) -> dict:
    seeded = SEEDS[operation_id](world)
    query = {k: int(v) if isinstance(v, str) and v.isdigit() else v for k, v in seeded.query.items()}
    return {**seeded.params, **query}


def test_every_assistant_operation_fits_in_32_kb_and_none_fails(sized_org):
    """One call per execute: each operation's own result, not a share of five (the cap is per tool result)."""
    world, harness = sized_org
    token = _token(world)
    sizes = {}
    for operation_id in SEEDS:
        result = harness.execute(
            token, {"id": "a", "operation_id": operation_id, "params": _params(world, operation_id)}
        )
        sizes[operation_id] = len(result.text.encode())
        entry = result.results[0]
        assert entry["ok"], (operation_id, entry["error"])
        assert "truncated" not in entry, (operation_id, entry["returned"])
    assert max(sizes.values()) <= MAX_RESULT_BYTES, sizes


def test_the_traces_come_back_whole_in_their_compact_shape(sized_org):
    world, harness = sized_org
    token = _token(world)
    forward, back = harness.execute(
        token,
        {"id": "f", "operation_id": "core_trace_raw_material", "params": {"raw_material_id": world.ids["juniper"]}},
        {
            "id": "b",
            "operation_id": "core_trace_inventory_backward",
            "params": {"inventory_item_id": world.ids["gin_lot"]},
        },
    ).results
    assert forward["ok"] and forward["shape"] == "compact", forward.get("error")
    assert [item["name"] for item in forward["data"]["finals"]] == ["Gin"] * BATCHES
    assert "extra_data" not in forward["data"]["finals"][0] and "step_data" not in forward["data"]["finals"][0]
    assert back["ok"], back.get("error")
    assert sorted(item["name"] for item in back["data"]["raw_materials"]) == sorted(BOTANICALS)
    assert {item["supplier_batch_number"] for item in back["data"]["raw_materials"]} >= {"SB-0000", "SB-0011"}


def test_a_full_page_of_lots_is_cut_by_whole_rows_with_the_counts(sized_org):
    world, harness = sized_org
    token = _token(world)
    compact, full = harness.execute(
        token,
        {"id": "c", "operation_id": "core_list_inventory", "params": {}},
        {"id": "f", "operation_id": "core_list_inventory", "params": {}, "full": True},
    ).results
    assert compact["ok"] and full["ok"]
    total = compact["total_count"]
    assert total > 80
    assert len(compact["data"]["inventory_items"]) == 50 and "truncated" not in compact
    assert full["truncated"] is True
    kept = len(full["data"]["inventory_items"])
    assert 0 < kept < 50
    assert full["returned"] == [{"path": "inventory_items", "returned": kept, "total": total}]
    assert "next_cursor" not in full and full["has_more"] is True
    assert [row["id"] for row in full["data"]["inventory_items"]] == [
        row["id"] for row in compact["data"]["inventory_items"][:kept]
    ]
