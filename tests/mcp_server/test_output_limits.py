"""Design review 2026-11-17 M3: tighter output limits and compact projections.

One ``execute`` could return 256 KB (~60-70k tokens of an assistant's context) and records came back
whole. Now:

* every tool result is at most 32 KB of JSON. ``execute`` cuts whole rows from the end of the biggest list
  and says so: ``truncated: true``, how many rows came back of how many, and how to page or narrow. It never
  cuts inside a row and never drops rows without saying. A result with no rows to cut is a ``too_large``
  error; a result marked complete (a trace) is its ``incomplete`` error (M2);
* each heavy operation has a compact shape in the overlay (``x-bize.compact``) that ``execute`` returns by
  default; ``full: true`` on a call returns every field and ``select`` still reads the full result.
"""

from __future__ import annotations

import copy
import json

import pytest

from bize_mcp.server import _success
from bize_mcp.shaping import MAX_RESULT_BYTES, parse_shape, project
from bize_mcp.tools.execute import PARTIAL_LIST
from tests.mcp_server.support import Mcp, fixture_document, json_response, stub_app

INVENTORY = "/api/core/inventory"
INVOICES = "/api/crm/invoices"
PROCESS = "/api/core/processes/"
TRACE = "/api/core/inventory/trace-backward/"
HOLDS = "/api/core/holds"
PROCESSES = "/api/core/processes"
EXECUTIONS = "/api/core/executions"
STOCK_POSITION = "/api/core/stock-position"
ITEM_ID = "8f0b6a52-7a1e-4d55-9d0e-2f7c0d1e9a10"
COMPACT_LOTS = ["total_count", "has_more", {"inventory_items": ["id", "name", "quantity", "unit"]}]


def call(call_id: str, operation_id: str, params: dict | None = None, **extra) -> dict:
    return {"id": call_id, "operation_id": operation_id, "params": params or {}, **extra}


def document(**compact) -> dict:
    """The fixture catalogue with ``x-bize.compact`` on the named operations only, so results are whole elsewhere."""
    doc = copy.deepcopy(fixture_document())
    for item in doc["paths"].values():
        for operation in item.values():
            if isinstance(operation, dict) and "x-bize" in operation:
                operation["x-bize"].pop("compact", None)
                if operation.get("operationId") in compact:
                    operation["x-bize"]["compact"] = compact[operation["operationId"]]
    return doc


def lots(count: int, note_size: int = 1500) -> list[dict]:
    return [
        {
            "id": f"lot-{i:03d}",
            "name": f"Lot {i}",
            "quantity": str(i),
            "unit": "kg",
            "note": "n" * note_size,
            "supplier": None,
        }
        for i in range(count)
    ]


def size(result) -> int:
    return len(result.text.encode())


# ---- the cap ---------------------------------------------------------------------------------------


def test_a_page_over_32_kb_keeps_whole_rows_and_says_how_many_of_how_many():
    rows = lots(50)
    body = {"inventory_items": rows, "total_count": 83, "has_more": True, "next_cursor": "c-next"}
    with Mcp(stub_app({INVENTORY: json_response(200, body)}, document=document())) as mcp:
        result = mcp.execute("bza_x", call("a", "list_inventory"))
    entry = result.results[0]
    assert entry["ok"], entry
    kept = entry["data"]["inventory_items"]
    assert 0 < len(kept) < 50
    assert kept == rows[: len(kept)], "rows are whole and in order: nothing is cut inside a row"
    assert entry["truncated"] is True
    assert entry["returned"] == [{"path": "inventory_items", "returned": len(kept), "total": 83}]
    assert entry["total_count"] == 83 and entry["has_more"] is True
    assert "next_cursor" not in entry and "next_cursor" not in entry["data"], "the app's cursor would skip rows"
    note = next(n for n in entry["notes"] if "32 KB" in n)
    assert f"{len(kept)} of 83" in note
    assert f"limit={len(kept)}" in note and "cursor" in note, "it says how to page through the rest"
    assert not any("pass next_cursor" in n for n in entry["notes"]), "no note offers the cursor that was removed"
    assert size(result) <= MAX_RESULT_BYTES
    one_more = len(json.dumps(rows[len(kept)], separators=(",", ":")))
    assert size(result) + one_more > MAX_RESULT_BYTES, "as many whole rows as fit are kept"


def test_a_paged_list_says_to_ask_for_a_smaller_page():
    invoices = [{"id": str(i), "invoice_number": f"INV-{i}", "reference": "r" * 1500} for i in range(50)]
    body = {"invoices": invoices, "total_count": 120, "page": 1, "page_size": 50}
    with Mcp(stub_app({INVOICES: json_response(200, body)}, document=document())) as mcp:
        entry = mcp.execute("bza_x", call("a", "crm_list_invoices")).results[0]
    assert entry["truncated"] is True
    kept = len(entry["data"]["invoices"])
    assert entry["returned"] == [{"path": "invoices", "returned": kept, "total": 120}]
    note = next(n for n in entry["notes"] if "32 KB" in n)
    assert f"page_size={kept}" in note and "page" in note


def test_a_selected_list_is_cut_by_whole_rows_too():
    body = {"inventory_items": lots(50), "total_count": 50}
    with Mcp(stub_app({INVENTORY: json_response(200, body)}, document=document())) as mcp:
        result = mcp.execute("bza_x", call("a", "list_inventory", select="inventory_items[*].{id: id, note: note}"))
    entry = result.results[0]
    assert entry["truncated"] is True and entry["returned"][0]["path"] == "data"
    assert all(set(row) == {"id", "note"} and len(row["note"]) == 1500 for row in entry["data"])
    assert size(result) <= MAX_RESULT_BYTES


def test_five_big_results_share_the_32_kb_and_none_is_emptied():
    body = {"inventory_items": lots(50), "total_count": 50}
    with Mcp(stub_app({INVENTORY: json_response(200, body)}, document=document())) as mcp:
        result = mcp.execute("bza_x", *[call(f"c{i}", "list_inventory") for i in range(5)])
    assert size(result) <= MAX_RESULT_BYTES
    assert all(entry["ok"] and entry["truncated"] for entry in result.results)
    counts = [len(entry["data"]["inventory_items"]) for entry in result.results]
    assert min(counts) > 0, counts
    assert all(entry["returned"][0]["returned"] == len(entry["data"]["inventory_items"]) for entry in result.results)


def test_a_result_with_no_rows_to_cut_is_a_too_large_error_and_the_others_stay():
    record = {"id": "p1", **{f"field_{i}": "x" * 1500 for i in range(30)}}
    routes = {
        PROCESS + ITEM_ID: json_response(200, record),
        INVENTORY: json_response(200, {"inventory_items": lots(2)}),
    }
    with Mcp(stub_app(routes, document=document())) as mcp:
        result = mcp.execute("bza_x", call("a", "get_process", {"process_id": ITEM_ID}), call("b", "list_inventory"))
    big, small = result.results
    assert big["ok"] is False and big["error"]["kind"] == "too_large" and "data" not in big
    assert small["ok"] and len(small["data"]["inventory_items"]) == 2 and "truncated" not in small
    assert size(result) <= MAX_RESULT_BYTES


def test_a_result_under_the_cap_is_not_marked():
    with Mcp(
        stub_app({INVENTORY: json_response(200, {"inventory_items": lots(5), "total_count": 5})}, document=document())
    ) as mcp:
        entry = mcp.execute("bza_x", call("a", "list_inventory")).results[0]
    assert "truncated" not in entry and "returned" not in entry
    assert len(entry["data"]["inventory_items"]) == 5


def test_the_server_refuses_a_result_over_32_kb_whole_rather_than_cutting_it():
    result = _success({"results": [{"text": "x" * (MAX_RESULT_BYTES + 10)}], "ok": True})
    assert result.is_error
    assert result.structured_content == {"error": {"kind": "too_large", "limit_bytes": MAX_RESULT_BYTES}}
    assert "32 KB" in result.content[0].text
    fine = _success({"results": [{"text": "x" * 100}], "ok": True})
    assert not fine.is_error and json.loads(fine.content[0].text)["results"][0]["text"] == "x" * 100


# ---- compact projections ---------------------------------------------------------------------------


def test_the_compact_shape_is_the_default_and_full_returns_every_field():
    rows = lots(3, note_size=10)
    rows[1].pop("unit")
    body = {"inventory_items": rows, "total_count": 3, "has_more": False, "next_cursor": None}
    transport = stub_app({INVENTORY: json_response(200, body)}, document=document(list_inventory=COMPACT_LOTS))
    with Mcp(transport) as mcp:
        compact, full, selected = mcp.execute(
            "bza_x",
            call("a", "list_inventory"),
            call("b", "list_inventory", full=True),
            call("c", "list_inventory", select="inventory_items[*].note"),
        ).results
    assert compact["shape"] == "compact"
    assert compact["data"] == {
        "total_count": 3,
        "has_more": False,
        "inventory_items": [
            {"id": "lot-000", "name": "Lot 0", "quantity": "0", "unit": "kg"},
            {"id": "lot-001", "name": "Lot 1", "quantity": "1"},  # an absent field stays absent, never null
            {"id": "lot-002", "name": "Lot 2", "quantity": "2", "unit": "kg"},
        ],
    }
    assert "shape" not in full and full["data"] == body
    assert "shape" not in selected and selected["data"] == ["n" * 10] * 3, "select reads the full result"


def test_a_trace_too_big_in_full_comes_back_whole_in_its_compact_shape():
    items = [{"id": f"i{i}", "name": f"Lot {i}", "extra_data": {"blob": "b" * 1900}} for i in range(30)]
    body = {
        "traced_item": items[0],
        "all_items": items,
        "connections": [{"from_id": f"i{i}", "to_id": f"i{i + 1}"} for i in range(29)],
    }
    compact = [{"traced_item": ["id", "name"]}, {"all_items": ["id", "name"]}, "connections"]
    transport = stub_app(
        {TRACE + ITEM_ID: json_response(200, body)}, document=document(trace_inventory_backward=compact)
    )
    with Mcp(transport) as mcp:
        default, full = mcp.execute(
            "bza_x",
            call("a", "trace_inventory_backward", {"inventory_item_id": ITEM_ID}),
            call("b", "trace_inventory_backward", {"inventory_item_id": ITEM_ID}, full=True),
        ).results
    assert default["ok"], default
    assert len(default["data"]["all_items"]) == 30 and len(default["data"]["connections"]) == 29
    assert "truncated" not in default, "a complete operation is never cut"
    assert full["ok"] is False and full["error"]["kind"] == "incomplete"
    assert "leave out full" in full["error"]["message"]


def test_docs_shows_the_compact_shape():
    transport = stub_app({}, document=document(list_inventory=COMPACT_LOTS))
    with Mcp(transport) as mcp:
        shaped = mcp.docs("bza_x", operation_id="list_inventory").data
        whole = mcp.docs("bza_x", operation_id="list_executions").data
    assert shaped["compact_shape"] == COMPACT_LOTS
    assert whole["compact_shape"] is None


def test_project_keeps_named_fields_inside_lists_and_leaves_non_objects_alone():
    shape = parse_shape(["a", {"rows": ["x", {"lines": ["q"]}]}, {"maybe": ["y"]}])
    value = {
        "a": 1,
        "b": 2,
        "rows": [{"x": 1, "z": 2, "lines": [{"q": 1, "r": 2}]}, {"z": 3}],
        "maybe": None,
    }
    assert project(value, shape) == {"a": 1, "rows": [{"x": 1, "lines": [{"q": 1}]}, {}], "maybe": None}


@pytest.mark.parametrize("bad", [[], "id", [1], [{"rows": "x"}], [{"rows": []}], None])
def test_a_malformed_compact_shape_means_the_whole_result(bad):
    assert parse_shape(bad) is None


# ---- review of !819 ------------------------------------------------------------------------------


@pytest.mark.parametrize("pad", range(640, 670))
def test_a_result_cut_close_to_32_kb_still_fits_once_wrapped(pad):
    """The cut counts the ``{"results":...,"ok":...}`` around the results: before, about one row size in
    forty landed within those bytes of the limit, and the server then refused the whole execute."""
    rows = [{"id": f"r{i}", "t": "x" * pad} for i in range(50)]
    with Mcp(stub_app({HOLDS: json_response(200, {"holds": rows})}, document=document())) as mcp:
        result = mcp.execute("bza_x", call("a", "list_open_holds"))
    assert not result.is_error, result.text[:200]
    assert size(result) <= MAX_RESULT_BYTES
    assert result.results[0]["truncated"] is True


def test_one_row_over_32_kb_is_kept_with_the_list_inside_it_cut():
    steps = [{"step_number": i, "text": "y" * 1500} for i in range(30)]
    body = {"processes": [{"id": "p1", "name": "Gin", "steps": steps}], "total_count": 1}
    with Mcp(stub_app({PROCESSES: json_response(200, body)}, document=document())) as mcp:
        result = mcp.execute("bza_x", call("a", "list_processes"))
    entry = result.results[0]
    assert entry["ok"] and entry["truncated"] is True
    (process,) = entry["data"]["processes"]
    kept = len(process["steps"])
    assert 0 < kept < 30 and process["steps"] == steps[:kept], "the row stays, its own list is cut by whole rows"
    assert entry["returned"] == [
        {"path": "processes", "returned": 1, "total": 1},
        {"path": "processes[0].steps", "returned": kept, "total": 30},
    ]
    assert any(f"processes[0].steps has {kept} of 30 rows" in n for n in entry["notes"])
    assert size(result) <= MAX_RESULT_BYTES


def test_a_selected_list_inside_a_row_reports_its_own_total_not_the_operation_total():
    steps = [{"id": f"s{i}", "text": "z" * 1500} for i in range(40)]
    body = {"executions": [{"id": "e1", "execution_steps": steps}], "total_count": 83, "has_more": True}
    with Mcp(stub_app({EXECUTIONS: json_response(200, body)}, document=document())) as mcp:
        entry = mcp.execute("bza_x", call("a", "list_executions", select="executions[0].execution_steps")).results[0]
    kept = len(entry["data"])
    assert entry["returned"] == [{"path": "data", "returned": kept, "total": 40}], "40 steps, not 83 batches"


def test_a_list_the_app_returns_whole_reports_its_full_length_when_cut():
    holds = [{"id": str(i), "t": "h" * 1500} for i in range(130)]
    with Mcp(stub_app({HOLDS: json_response(200, {"holds": holds})}, document=document())) as mcp:
        entry = mcp.execute("bza_x", call("a", "list_open_holds")).results[0]
    record = entry["returned"][0]
    assert record["total"] == 130, "the rows the 50-row cap left out are still rows the assistant has not seen"


def test_a_cut_calculation_says_not_to_add_up_the_rows():
    lines = [{"name": f"Lot {i}", "value": "1.00", "t": "v" * 1500} for i in range(40)]
    body = {"total": "40.00", "lines": lines}
    with Mcp(stub_app({STOCK_POSITION: json_response(200, body)}, document=document())) as mcp:
        entry = mcp.execute("bza_x", call("a", "get_stock_position")).results[0]
    assert entry["truncated"] is True
    assert PARTIAL_LIST in entry["notes"]


def test_the_paging_hint_starts_from_the_page_or_cursor_the_call_asked_for():
    rows = lots(50)
    body = {"inventory_items": rows, "total_count": 200, "has_more": True, "next_cursor": "c-next"}
    invoices = [{"id": str(i), "invoice_number": f"INV-{i}", "reference": "r" * 1500} for i in range(50)]
    paged = {"invoices": invoices, "total_count": 400, "page": 3, "page_size": 50}
    routes = {INVENTORY: json_response(200, body), INVOICES: json_response(200, paged)}
    with Mcp(stub_app(routes, document=document())) as mcp:
        cursor = mcp.execute("bza_x", call("a", "list_inventory", {"cursor": "c-prev"})).results[0]
        page = mcp.execute("bza_x", call("a", "crm_list_invoices", {"page": 3, "page_size": 50})).results[0]
    kept = cursor["returned"][0]["returned"]
    assert f"call again with the same cursor and limit={kept}" in " ".join(cursor["notes"])
    kept = page["returned"][0]["returned"]
    assert f"page_size={kept} and step through page from {100 // kept + 1}" in " ".join(page["notes"])
