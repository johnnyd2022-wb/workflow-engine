"""wb NAMEID-STEP-OUTPUTS (audit F7): a step's outputs, their lots and Library stock match by id.

A step can have two outputs of one name. Each keeps its own part-filled remainder (Library stock)
and its own definition's settings; renaming an output keeps the match; an output with no id
(legacy) is left unmatched instead of borrowing another output's figures.
"""

from decimal import Decimal
from uuid import uuid4

from app.core.db.models.inventory_item import InventoryItem, InventoryType
from app.core.db.models.organisation import Organisation
from app.core.db.repositories.execution_repo import ExecutionRepository
from app.core.db.repositories.process_repo import ProcessRepository
from app.core.domain.library_stock import library_output_id
from tests.dag_traversal_helpers import clear_org_synthetic_data
from tests.test_compliant_routes import _admin_client, flask_app  # noqa: F401 -- fixture re-export


def _workflow(db, org_id, outputs):
    repo = ProcessRepository(db)
    process = repo.create_process(org_id=org_id, name=f"Gin {uuid4().hex[:6]}", description="", is_draft=False)
    repo.add_step(
        process_id=process.id,
        org_id=org_id,
        step_number=1,
        position=1000,
        name="Bottle",
        inputs=[],
        outputs=outputs,
        execution_prompts=[],
    )
    db.commit()
    execution = ExecutionRepository(db).create_execution(org_id=org_id, process_id=process.id)
    db.commit()
    es = execution.execution_steps[0]
    return f"/api/core/executions/{execution.id}/steps/{es.id}/complete"


def _complete(client, url, actual_outputs):
    return client.post(url, json={"actual_inputs": [], "execution_data": {}, "actual_outputs": actual_outputs})


def _lots(db, org_id):
    return db.query(InventoryItem).filter(InventoryItem.org_id == org_id).all()


def _cleanup(db, org):
    clear_org_synthetic_data(db, org.id)
    db.query(Organisation).filter(Organisation.id == org.id).delete(synchronize_session=False)
    db.commit()


def test_trace_can_read_new_output_recorded_by_an_older_client(db, flask_app):  # noqa: F811
    org, client = _admin_client(db, flask_app)
    output_id = uuid4()
    try:
        url = _workflow(db, org.id, [{"id": str(output_id), "name": "Gin", "quantity": 5, "unit": "bottles"}])
        response = _complete(client, url, [{"name": "Gin", "quantity": 5, "unit": "bottles"}])
        assert response.status_code == 200, response.data
        (lot,) = _lots(db, org.id)
        assert lot.source_output_id == output_id

        trace = client.get(f"/api/core/inventory/trace-backward/{lot.id}")
        assert trace.status_code == 200, trace.data
        assert trace.get_json()["traced_item"]["step_data"]["recorded_output"] == {
            "matched": True,
            "quantity": 5,
            "unit": "bottles",
        }
    finally:
        _cleanup(db, org)


def test_trace_reads_an_output_id_sent_in_another_uuid_spelling(db, flask_app):  # noqa: F811
    """A client may send the declared id as 32-character hex; the step accepts it, so the
    recorded row must carry the canonical id the lot carries (NAMEID-SOURCEMAP-HISTORY)."""
    org, client = _admin_client(db, flask_app)
    output_id = uuid4()
    try:
        url = _workflow(db, org.id, [{"id": str(output_id), "name": "Gin", "quantity": 5, "unit": "bottles"}])
        response = _complete(
            client, url, [{"name": "Gin", "quantity": 5, "unit": "bottles", "output_id": output_id.hex}]
        )
        assert response.status_code == 200, response.data
        (lot,) = _lots(db, org.id)
        assert lot.source_output_id == output_id

        trace = client.get(f"/api/core/inventory/trace-backward/{lot.id}")
        assert trace.status_code == 200, trace.data
        assert trace.get_json()["traced_item"]["step_data"]["recorded_output"] == {
            "matched": True,
            "quantity": 5,
            "unit": "bottles",
        }
    finally:
        _cleanup(db, org)


def test_two_same_named_outputs_each_keep_their_own_library_stock(db, flask_app):  # noqa: F811
    org, client = _admin_client(db, flask_app)
    first, second = uuid4(), uuid4()
    try:
        url = _workflow(
            db,
            org.id,
            [
                {"id": str(first), "name": "Gin", "quantity": "10", "unit": "bottles"},
                {"id": str(second), "name": "Gin", "quantity": "5", "unit": "bottles"},
            ],
        )
        ok = _complete(
            client,
            url,
            [
                {
                    "output_id": str(first),
                    "name": "Gin",
                    "quantity": 10,
                    "unit": "bottles",
                    "library_remainder_ml": "350",
                },
                {
                    "output_id": str(second),
                    "name": "Gin",
                    "quantity": 5,
                    "unit": "bottles",
                    "library_remainder_ml": "120",
                },
            ],
        )
        assert ok.status_code == 200, ok.get_json()

        by_output = {lot.source_output_id: lot for lot in _lots(db, org.id)}
        assert Decimal(str(by_output[first].quantity)) == 10
        assert Decimal(str(by_output[second].quantity)) == 5
        # Each output's remainder, under that output's own Library stock identity.
        assert Decimal(str(by_output[library_output_id(first)].quantity)) == 350
        assert Decimal(str(by_output[library_output_id(second)].quantity)) == 120
        assert by_output[library_output_id(second)].unit == "ml"
        # Each lot records its own row of the step, not the first row named "Gin".
        assert by_output[second].extra_data["variable_output"]["quantity"] == 5
    finally:
        _cleanup(db, org)


def test_a_renamed_output_keeps_its_definition_and_library_stock(db, flask_app):  # noqa: F811
    """The page was drawn before the output was renamed: it sends the old name with the id."""
    org, client = _admin_client(db, flask_app)
    sample = uuid4()
    try:
        url = _workflow(
            db,
            org.id,
            [
                {
                    "id": str(sample),
                    "name": "Gin 700ml",  # renamed from "Gin"
                    "quantity": "10",
                    "unit": "bottles",
                    "extra_data": {"sample_only": True},
                }
            ],
        )
        ok = _complete(
            client,
            url,
            [
                {
                    "output_id": str(sample),
                    "name": "Gin",
                    "quantity": 10,
                    "unit": "bottles",
                    "library_remainder_ml": "90",
                }
            ],
        )
        assert ok.status_code == 200, ok.get_json()

        by_output = {lot.source_output_id: lot for lot in _lots(db, org.id)}
        # The definition's own setting applies, found by id though the names differ.
        assert by_output[sample].inventory_type == InventoryType.WORK_IN_PROGRESS.value
        assert Decimal(str(by_output[library_output_id(sample)].quantity)) == 90
    finally:
        _cleanup(db, org)


def test_legacy_outputs_with_no_id_are_left_unmatched_not_borrowed(db, flask_app):  # noqa: F811
    org, client = _admin_client(db, flask_app)
    try:
        url = _workflow(
            db,
            org.id,
            [
                {"name": "Gin", "quantity": "10", "unit": "bottles", "extra_data": {"sample_only": True}},
                {"name": "Gin", "quantity": "5", "unit": "bottles"},
            ],
        )
        ok = _complete(
            client,
            url,
            [
                {"name": "Gin", "quantity": 10, "unit": "bottles", "library_remainder_ml": "350"},
                {"name": "Gin", "quantity": 5, "unit": "bottles", "library_remainder_ml": "120"},
            ],
        )
        assert ok.status_code == 200, ok.get_json()

        lots = _lots(db, org.id)
        library = sorted(Decimal(str(lot.quantity)) for lot in lots if (lot.extra_data or {}).get("library_stock"))
        # Each row's own remainder; the second never borrows the first's 350.
        assert library == [Decimal("120"), Decimal("350")]
        # No id to go on: no product identity is guessed for either.
        assert all(lot.source_output_id is None for lot in lots)
        # Neither borrows the first definition's sample_only setting by name.
        assert all(lot.inventory_type == InventoryType.FINAL_PRODUCT.value for lot in lots)
    finally:
        _cleanup(db, org)


def test_same_named_outputs_sent_without_ids_stay_unmatched_with_their_own_remainders(db, flask_app):  # noqa: F811
    """An older client that sends no output_id: neither output is guessed (costing AC52 leaves
    them unresolved), and neither borrows the other's remainder."""
    org, client = _admin_client(db, flask_app)
    try:
        url = _workflow(
            db,
            org.id,
            [
                {"id": str(uuid4()), "name": "Gin", "quantity": "10", "unit": "bottles"},
                {"id": str(uuid4()), "name": "Gin", "quantity": "5", "unit": "bottles"},
            ],
        )
        ok = _complete(
            client,
            url,
            [
                {"name": "Gin", "quantity": 10, "unit": "bottles", "library_remainder_ml": "350"},
                {"name": "Gin", "quantity": 5, "unit": "bottles", "library_remainder_ml": "120"},
            ],
        )
        assert ok.status_code == 200, ok.get_json()
        lots = _lots(db, org.id)
        library = sorted(Decimal(str(lot.quantity)) for lot in lots if (lot.extra_data or {}).get("library_stock"))
        assert library == [Decimal("120"), Decimal("350")]
        assert all(lot.source_output_id is None for lot in lots)
    finally:
        _cleanup(db, org)


def test_an_output_id_from_another_organisation_is_refused(db, flask_app):  # noqa: F811
    """Tenant isolation is unchanged: an id the step doesn't declare matches nothing."""
    other, _ = _admin_client(db, flask_app)
    org, client = _admin_client(db, flask_app)
    foreign = uuid4()
    try:
        _workflow(db, other.id, [{"id": str(foreign), "name": "Gin", "quantity": "1", "unit": "bottles"}])
        url = _workflow(db, org.id, [{"id": str(uuid4()), "name": "Gin", "quantity": "1", "unit": "bottles"}])
        refused = _complete(
            client,
            url,
            [{"output_id": str(foreign), "name": "Gin", "quantity": 1, "unit": "bottles", "library_remainder_ml": "5"}],
        )
        assert refused.status_code == 400
        assert _lots(db, org.id) == []
    finally:
        _cleanup(db, org)
        _cleanup(db, other)


def test_messages_tell_two_same_named_outputs_apart():
    from app.features.execution.step_outputs import apply_whole_unit_rules, output_labels

    assert output_labels([{"name": "Gin"}, {"name": "Vodka"}, {"name": "Gin"}]) == [
        "Gin (1 of 2)",
        "Vodka",
        "Gin (2 of 2)",
    ]
    creations = [
        {"name": "Gin", "quantity": "10", "unit": "bottles", "source_output_id": uuid4()},
        {"name": "Gin", "quantity": "7.5", "unit": "bottles", "source_output_id": uuid4()},
    ]
    errors = apply_whole_unit_rules(creations)
    assert len(errors) == 1 and "Output 'Gin (2 of 2)'" in errors[0]


def test_legacy_output_cannot_borrow_identified_output_with_same_name(db, flask_app):  # noqa: F811
    org, client = _admin_client(db, flask_app)
    identified = uuid4()
    try:
        url = _workflow(
            db,
            org.id,
            [
                {
                    "id": str(identified),
                    "name": "Gin",
                    "unit": "bottles",
                    "extra_data": {"sample_only": True},
                },
                {"name": "Gin", "unit": "bottles"},
            ],
        )
        response = _complete(
            client,
            url,
            [
                {"output_id": str(identified), "name": "Gin", "quantity": 10, "unit": "bottles"},
                {"name": "Gin", "quantity": 5, "unit": "bottles", "library_remainder_ml": "12"},
            ],
        )
        assert response.status_code == 200, response.get_json()
        lots = {int(lot.quantity): lot for lot in _lots(db, org.id)}
        assert lots[10].source_output_id == identified
        assert lots[10].inventory_type == InventoryType.WORK_IN_PROGRESS.value
        assert lots[5].source_output_id is None
        assert lots[5].inventory_type == InventoryType.FINAL_PRODUCT.value
        assert lots[12].source_output_id is None
    finally:
        _cleanup(db, org)


def test_explicitly_unmatched_output_never_borrows_settings(db, flask_app):  # noqa: F811
    org, client = _admin_client(db, flask_app)
    try:
        url = _workflow(
            db,
            org.id,
            [
                {
                    "name": "Gin",
                    "unit": "bottles",
                    "extra_data": {"ready_date": {"enabled": True, "mode": "set_at_execution"}},
                },
            ],
        )
        response = _complete(client, url, [{"output_id": None, "name": "Gin", "quantity": 5, "unit": "bottles"}])
        assert response.status_code == 200, response.get_json()
        (lot,) = _lots(db, org.id)
        assert lot.source_output_id is None
        assert lot.inventory_type == InventoryType.FINAL_PRODUCT.value
    finally:
        _cleanup(db, org)


def test_skipped_output_still_validates_id_and_allows_retry(db, flask_app):  # noqa: F811
    org, client = _admin_client(db, flask_app)
    first, other_step = uuid4(), uuid4()
    try:
        url = _workflow(db, org.id, [{"id": str(first), "name": "Gin", "unit": "bottles"}])
        _workflow(db, org.id, [{"id": str(other_step), "name": "Gin", "unit": "bottles"}])
        response = _complete(
            client, url, [{"output_id": str(other_step), "name": "Gin", "quantity": 0, "unit": "bottles"}]
        )
        assert response.status_code == 400
        assert _lots(db, org.id) == []
        response = _complete(client, url, [{"output_id": str(first), "name": "Gin", "quantity": 1, "unit": "bottles"}])
        assert response.status_code == 200, response.get_json()
        (lot,) = _lots(db, org.id)
        assert lot.source_output_id == first
    finally:
        _cleanup(db, org)


def test_lot_date_rules_follow_output_identity_after_rename(db, flask_app):  # noqa: F811
    from datetime import UTC, datetime

    from app.features.compliance_checks.checks.output_expiry_check import run_output_expiry_check
    from app.features.compliance_checks.checks.output_ready_date_check import (
        get_operator_ready_instant_for_item,
        is_inventory_item_ready_for_consumption,
        run_output_ready_date_check,
    )

    org, client = _admin_client(db, flask_app)
    first, second = uuid4(), uuid4()
    try:
        url = _workflow(
            db,
            org.id,
            [
                {"id": str(first), "name": "Gin", "unit": "bottles"},
                {
                    "id": str(second),
                    "name": "Gin",
                    "unit": "bottles",
                    "extra_data": {
                        "ready_date": {"enabled": True, "mode": "fixed_duration", "duration_value": 1},
                        "custom_expiry": {"enabled": True, "mode": "fixed_duration", "duration_value": 2},
                    },
                },
            ],
        )
        response = _complete(
            client,
            url,
            [
                {"output_id": str(first), "name": "Gin", "quantity": 10, "unit": "bottles"},
                {"output_id": str(second), "name": "Old Gin Label", "quantity": 5, "unit": "bottles"},
            ],
        )
        assert response.status_code == 200, response.get_json()
        lots = {lot.source_output_id: lot for lot in _lots(db, org.id)}
        now = datetime.now(UTC)
        assert is_inventory_item_ready_for_consumption(db, lots[first], now) == (True, None)
        assert is_inventory_item_ready_for_consumption(db, lots[second], now)[0] is False
        assert get_operator_ready_instant_for_item(db, lots[first]) is None
        assert get_operator_ready_instant_for_item(db, lots[second]) > now

        for check, key in (
            (run_output_ready_date_check, "output_ready_date_items"),
            (run_output_expiry_check, "output_expiry_items"),
        ):
            rows = check(org.id, db).data[key]
            assert [row["inventory_item_id"] for row in rows] == [str(lots[second].id)]
    finally:
        _cleanup(db, org)
