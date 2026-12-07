"""NAMEID-SOURCEMAP-HISTORY: the Source Map's historical output quantities are matched by
output id, never by the recorded output name.

Each produced inventory item carries ``source_output_id`` (the step-output definition it was
made from) and each row of the producing step's ``actual_outputs`` carries ``output_id``. The
trace payload's ``step_data.recorded_output`` must pair them by that id, so:

- two outputs of one step that share a name each show their own recorded quantity;
- an item whose name no longer matches the recorded row (a renamed output) still finds it;
- a record with no output id is reported as unmatched, never guessed from the name.

The Source Map page renders ``recorded_output`` (``sourcemap.js``); before this fix it searched
``actual_outputs`` for the first row with the item's name.
"""

from uuid import UUID, uuid4

import pytest

from app.core.db.models.execution_step import ExecutionStep
from app.core.db.models.inventory_item import InventoryItem
from app.features.traceability.dagtraversal import recorded_output_row
from tests.dag_traversal_helpers import build_same_name_outputs
from tests.test_traceability import app_client, org, user  # noqa: F401 - shared fixtures


@pytest.fixture
def produced(db, org):  # noqa: F811
    return build_same_name_outputs(db, org.id)


EXPECTED = {
    "gin_a": {"matched": True, "quantity": 10, "unit": "bottles"},
    "gin_b": {"matched": True, "quantity": 4, "unit": "bottles"},
    "renamed": {"matched": True, "quantity": 7, "unit": "L"},
    "legacy": {"matched": False, "quantity": None, "unit": None},
}


def _by_id(items):
    return {item["id"]: item for item in items if item.get("id")}


def _assert_recorded_outputs(items_by_id, produced):
    for key, expected in EXPECTED.items():
        item = items_by_id[produced[key]]
        assert item["step_data"]["recorded_output"] == expected, key


class TestTracePayloadRecordedOutput:
    """API contract: every hydrated item's step_data.recorded_output pairs by output id."""

    def test_forward_trace(self, app_client, produced):  # noqa: F811
        resp = app_client.get(f"/api/core/inventory/trace/{produced['raw_id']}")
        assert resp.status_code == 200, resp.data
        _assert_recorded_outputs(_by_id(resp.get_json()["all_items"]), produced)

    def test_trace_graph(self, app_client, produced):  # noqa: F811
        resp = app_client.get(f"/api/core/inventory/trace-graph/{produced['raw_id']}")
        assert resp.status_code == 200, resp.data
        _assert_recorded_outputs(_by_id(resp.get_json()["all_items"]), produced)

    @pytest.mark.parametrize("key", list(EXPECTED))
    def test_backward_trace_traced_item(self, app_client, produced, key):  # noqa: F811
        resp = app_client.get(f"/api/core/inventory/trace-backward/{produced[key]}")
        assert resp.status_code == 200, resp.data
        traced = resp.get_json()["traced_item"]
        assert traced["step_data"]["recorded_output"] == EXPECTED[key]

    def test_items_carry_their_output_id_and_raw_material_has_no_step(self, app_client, produced):  # noqa: F811
        resp = app_client.get(f"/api/core/inventory/trace-graph/{produced['raw_id']}")
        items = _by_id(resp.get_json()["all_items"])
        assert items[produced["legacy"]]["source_output_id"] is None
        assert items[produced["gin_a"]]["source_output_id"] != items[produced["gin_b"]]["source_output_id"]
        assert items[produced["raw_id"]]["step_data"] is None

    def test_variable_output_fallback_is_by_output_id(self, app_client, produced):  # noqa: F811
        """dagtraversal fills extra_data.variable_output for items created without it; it
        too must pick the item's own row, not the first row of the same name."""
        resp = app_client.get(f"/api/core/inventory/trace-graph/{produced['raw_id']}")
        items = _by_id(resp.get_json()["all_items"])
        assert items[produced["gin_b"]]["extra_data"]["variable_output"]["quantity"] == 4
        assert items[produced["renamed"]]["extra_data"]["variable_output"]["quantity"] == 7
        assert "variable_output" not in items[produced["legacy"]]["extra_data"]

    def test_historical_uuid_spelling_and_existing_prompts(self, app_client, db, produced):  # noqa: F811
        item = db.get(InventoryItem, UUID(produced["gin_b"]))
        step = db.get(ExecutionStep, item.source_execution_step_id)
        step.actual_outputs = [
            {**row, "output_id": UUID(row["output_id"]).hex} if row.get("output_id") else row
            for row in step.actual_outputs
        ]
        item.extra_data = {"execution_prompts": {"Batch number": "B-77"}}
        db.commit()

        response = app_client.get(f"/api/core/inventory/trace-graph/{produced['raw_id']}")
        assert response.status_code == 200
        traced = _by_id(response.get_json()["all_items"])[produced["gin_b"]]
        assert traced["step_data"]["recorded_output"] == EXPECTED["gin_b"]
        assert traced["extra_data"]["variable_output"]["quantity"] == 4

    def test_variable_output_fallback_with_no_step_data_prompts(self, app_client, db, produced):  # noqa: F811
        item = db.get(InventoryItem, UUID(produced["gin_b"]))
        step = db.get(ExecutionStep, item.source_execution_step_id)
        step.execution_data = {}
        db.commit()

        response = app_client.get(f"/api/core/inventory/trace-graph/{produced['raw_id']}")
        assert response.status_code == 200
        traced = _by_id(response.get_json()["all_items"])[produced["gin_b"]]
        assert traced["extra_data"]["variable_output"]["quantity"] == 4


class TestRecordedOutputRow:
    rows = [
        {"name": "Gin", "quantity": 10, "output_id": "AAAAAAAA-0000-0000-0000-000000000001"},
        {"name": "Gin", "quantity": 4, "output_id": "aaaaaaaa-0000-0000-0000-000000000002"},
        {"name": "Gin", "quantity": 3},
    ]

    @staticmethod
    def match(output_id, rows):
        from app.features.traceability.dagtraversal import index_recorded_outputs

        return recorded_output_row(output_id, index_recorded_outputs(rows))

    def test_matches_by_id_case_insensitively(self):
        assert self.match("aaaaaaaa-0000-0000-0000-000000000001", self.rows)["quantity"] == 10
        assert self.match("AAAAAAAA-0000-0000-0000-000000000002", self.rows)["quantity"] == 4

    def test_no_id_never_matches_by_name(self):
        assert self.match(None, self.rows) is None
        assert self.match("", self.rows) is None

    def test_unknown_or_duplicated_id_is_unmatched(self):
        assert self.match(str(uuid4()), self.rows) is None
        first_id = UUID(self.rows[0]["output_id"])
        dup = [self.rows[0], {**self.rows[0], "output_id": first_id.hex}]
        assert self.match(first_id, dup) is None

    def test_tolerates_malformed_rows(self):
        output_id = uuid4()
        assert self.match(output_id, None) is None
        assert self.match(output_id, ["junk", None, {"output_id": None}]) is None
