"""Expiry and ready-date messages name the New Zealand day in words, never a UTC timestamp
(SCOUT-20261225-EXPIRY-AND-READY-DATE-MESSAGES-SHOW-RAW).

Everything below is made at 9:30am on 1 December 2025 NZ, when the UTC date is still 30 November.
"""

import re
from datetime import UTC, datetime

import pytest

from app.core.db import db_session
from app.core.db.models.inventory_item import InventoryItem, InventoryType
from app.core.db.models.organisation import Organisation
from app.core.db.repositories.execution_repo import ExecutionRepository
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.core.db.repositories.organisation_repo import OrganisationRepository
from app.core.db.repositories.process_repo import ProcessRepository
from app.core.utils.time import nz_date_words
from app.features.compliance_checks.checks.output_expiry_check import run_output_expiry_check
from app.features.compliance_checks.checks.output_ready_date_check import (
    is_inventory_item_ready_for_consumption,
    run_output_ready_date_check,
)
from tests.dag_traversal_helpers import clear_org_synthetic_data

MADE_AT = datetime(2025, 11, 30, 20, 30, 12, tzinfo=UTC)
CENTURY = {"mode": "fixed_duration", "duration_value": 36500, "duration_unit": "days"}  # lands 7 Nov 2125 NZ


def _expiry(**rule):
    return {"custom_expiry": {"enabled": True, **rule}}


def _ready(**rule):
    return {"ready_date": {"enabled": True, **rule}}


@pytest.mark.parametrize(
    ("moment", "with_time", "words"),
    [
        (MADE_AT, False, "1 Dec 2025"),
        (MADE_AT, True, "1 Dec 2025 at 9:30am"),
        (datetime(2025, 11, 30, 11, 5, tzinfo=UTC), True, "1 Dec 2025 at 12:05am"),
        (datetime(2025, 11, 30, 23, 0, tzinfo=UTC), True, "1 Dec 2025 at 12:00pm"),
        (datetime(2025, 6, 30, 12, 30, tzinfo=UTC), False, "1 Jul 2025"),  # NZST, UTC+12
    ],
)
def test_nz_date_words(moment, with_time, words):
    assert nz_date_words(moment, with_time=with_time) == words


@pytest.fixture
def made():
    """One completed step per call: ``made(name, extra_data, actual)`` returns the lot it produced."""
    db = db_session()
    org = OrganisationRepository(db).create_org("Output Date Messages Org")
    org_id = org.id

    def make(name, extra_data, actual=None):
        processes, executions = ProcessRepository(db), ExecutionRepository(db)
        process = processes.create_process(org_id=org_id, name=f"Make {name}", is_draft=False)
        step = processes.add_step(
            process_id=process.id,
            org_id=org_id,
            step_number=1,
            position=1000,
            name="Make",
            inputs=[],
            outputs=[{"name": name, "quantity": 1, "unit": "kg", "extra_data": extra_data}],
            execution_prompts=[],
        )
        execution = executions.create_execution(org_id=org_id, process_id=process.id)
        (execution_step,) = execution.execution_steps
        executions.complete_step(
            execution_step_id=execution_step.id,
            org_id=org_id,
            actual_inputs=[],
            actual_outputs=[{"name": name, "quantity": 10, "unit": "kg"}],
            execution_data={},
            completed_at_override=MADE_AT,
        )
        return InventoryRepository(db).create_inventory_item(
            org_id=org_id,
            name=name,
            quantity="10",
            unit="kg",
            inventory_type=InventoryType.WORK_IN_PROGRESS.value,
            source_execution_id=execution.id,
            source_execution_step_id=execution_step.id,
            source_step_name=step.name,
            extra_data=actual,
        )

    make.db, make.org_id = db, org_id
    yield make

    db.rollback()
    db.query(InventoryItem).filter(InventoryItem.org_id == org_id).delete(synchronize_session=False)
    db.commit()
    clear_org_synthetic_data(db, org_id)
    db.query(Organisation).filter(Organisation.id == org_id).delete(synchronize_session=False)
    db.commit()
    db.close()
    db_session.remove()


def _messages(check, key, made):
    rows = check(made.org_id, made.db).data[key]
    messages = {row["item_name"]: row["message"] for row in rows}
    for message in messages.values():
        assert not re.search(r"T\d\d:|\+00:00", message), message
    return messages


def test_expiry_messages_name_the_nz_day_and_a_time_only_where_it_matters(made):
    made("Cordial", _expiry(mode="fixed_duration", duration_value=5, duration_unit="days"))
    made("Wash", _expiry(mode="fixed_duration", duration_value=5, duration_unit="hours"))
    made(
        "Typed time",
        _expiry(mode="set_at_execution"),
        {"custom_expiry_actual": {"mode": "datetime", "expiry_at": "2025-12-05T20:30:00+00:00"}},
    )
    made(
        "Typed hours",
        _expiry(mode="set_at_execution"),
        {"custom_expiry_actual": {"mode": "duration", "duration_value": 6, "duration_unit": "hours"}},
    )
    made(
        "Typed days",
        _expiry(mode="set_at_execution"),
        {"custom_expiry_actual": {"mode": "duration", "duration_value": 2, "duration_unit": "days"}},
    )
    made("Syrup", _expiry(**CENTURY, warning_value=40000, warning_unit="days"))

    assert _messages(run_output_expiry_check, "output_expiry_items", made) == {
        "Cordial": "Output 'Cordial' expired on 6 Dec 2025. Output must be consumed in 5 days.",
        "Wash": "Output 'Wash' expired on 1 Dec 2025 at 2:30pm. Output must be consumed in 5 hours.",
        "Typed time": "Output 'Typed time' expired on 6 Dec 2025 at 9:30am. Output has an operator-set expiry date/time.",
        "Typed hours": "Output 'Typed hours' expired on 1 Dec 2025 at 3:30pm. Output must be consumed in 6 hours.",
        "Typed days": "Output 'Typed days' expired on 3 Dec 2025. Output must be consumed in 2 days.",
        "Syrup": "Output 'Syrup' expires on 7 Nov 2125. Output must be consumed in 36500 days.",
    }


def test_ready_date_messages_and_the_consumption_guard_name_the_same_nz_day(made):
    waiting = made("Barrel", _ready(**CENTURY))
    made("Nearly", _ready(**CENTURY, warning_value=40000, warning_unit="days"))

    assert _messages(run_output_ready_date_check, "output_ready_date_items", made) == {
        "Barrel": "Output 'Barrel' cannot be used until 7 Nov 2125.",
        "Nearly": "Output 'Nearly' will be ready on 7 Nov 2125.",
    }
    ready, error = is_inventory_item_ready_for_consumption(made.db, waiting)
    assert not ready
    assert error == (
        "Item 'Barrel' is not ready for use until 7 Nov 2125. "
        "Complete the step from the UI and confirm if you intend to use it anyway."
    )
