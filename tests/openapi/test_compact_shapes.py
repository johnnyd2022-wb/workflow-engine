"""Design review M3: ``x-bize.compact``, the default shape an assistant gets from a heavy operation.

The overlay loader refuses a malformed shape, and the coverage check refuses a shape that names a field the
response does not document, so a typo cannot silently drop a field from every assistant answer.
"""

from __future__ import annotations

import copy

import pytest

from app.api.openapi.coverage import mcp_problems
from app.api.openapi.overlay import OverlayError, load_overlay

# The operations whose full results run to tens of KB on a Whistlebird-sized organisation (MR measurements).
HEAVY = (
    "core_list_inventory",
    "core_list_executions",
    "core_get_execution",
    "core_list_processes",
    "crm_crm_api_get_org_invoices",
    "core_trace_inventory_backward",
    "core_trace_raw_material",
    "core_trace_inventory_to_sale_graph",
)


def _operation(doc, operation_id):
    return next(op for item in doc["paths"].values() for op in item.values() if op.get("operationId") == operation_id)


def _load(tmp_path, compact: str):
    text = f"operations:\n  a:\n    x-bize:\n      mcp: true\n      compact: {compact}\n"
    (tmp_path / "x.yaml").write_text(text, encoding="utf-8")
    return load_overlay(tmp_path)


def test_a_well_formed_shape_loads(tmp_path):
    overlay = _load(tmp_path, "[total_count, {rows: [id, {lines: [q]}]}]")
    assert overlay.operations["a"]["x-bize"]["compact"] == ["total_count", {"rows": ["id", {"lines": ["q"]}]}]


@pytest.mark.parametrize(
    "compact,message",
    [
        ("[]", "nonempty list"),
        ("id", "nonempty list"),
        ("[id, id]", "twice"),
        ("[id, {id: [x]}]", "twice"),
        ("[[id, name]]", "not a field name or a mapping"),
        ("['a.b']", "plain field name"),
        ("[{rows: []}]", "nonempty list"),
        ("[{rows: name}]", "nonempty list"),
    ],
)
def test_a_malformed_shape_is_refused(tmp_path, compact, message):
    with pytest.raises(OverlayError, match=message):
        _load(tmp_path, compact)


def test_every_heavy_operation_has_a_compact_shape_with_documented_fields(full_doc):
    for operation_id in HEAVY:
        assert _operation(full_doc, operation_id)["x-bize"].get("compact"), operation_id
    problems = [p for found in mcp_problems(full_doc).values() for p in found if "compact" in p]
    assert not problems, problems


@pytest.mark.parametrize(
    "operation_id,compact,bad",
    [
        ("core_list_inventory", ["total_count", {"inventory_items": ["id", "nmae"]}], "inventory_items.nmae"),
        ("core_list_inventory", ["totl_count"], "totl_count"),
        ("core_trace_inventory_to_sale_graph", [{"traced_item": ["id", "no_such"]}], "traced_item.no_such"),
        # An open (additionalProperties) object is still checked: the shape must name documented fields.
        (
            "core_list_inventory",
            [{"inventory_items": [{"quality_hold": ["reason"]}]}],
            "inventory_items.quality_hold.reason",
        ),
    ],
)
def test_a_shape_naming_an_undocumented_field_is_a_coverage_problem(full_doc, operation_id, compact, bad):
    doc = copy.deepcopy(full_doc)
    _operation(doc, operation_id)["x-bize"]["compact"] = compact
    assert any(f"compact field {bad!r}" in p for p in mcp_problems(doc)[operation_id])


def test_the_to_sale_shape_leaves_customer_contact_details_to_full(full_doc):
    """Design review S6: a recall needs who bought the lot, not their email, phone or address."""
    shape = _operation(full_doc, "core_trace_inventory_to_sale_graph")["x-bize"]["compact"]
    items = next(entry["all_items"] for entry in shape if isinstance(entry, dict) and "all_items" in entry)
    assert {"customer_id", "customer_name", "invoice_number", "sale_date"} <= set(items)
    assert not {"customer_email", "customer_phone", "customer_address"} & set(items)
