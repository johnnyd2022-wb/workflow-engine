from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Annotated
from uuid import UUID, uuid4

import pytest
from flask import Flask, jsonify
from pydantic import Field, StringConstraints, ValidationError

from app.utils.request_validation import CleanName, InvalidInputError, JsonInput, StoredJson, read_json


class Stage(str, Enum):
    OPEN = "open"


class Sample(JsonInput):
    name: Annotated[CleanName, StringConstraints(max_length=15)]
    count: Annotated[int, Field(ge=0, le=100)]
    amount: Annotated[Decimal, Field(ge=0, le=100, max_digits=5, decimal_places=2)]
    stage: Stage
    day: date
    time: datetime
    ids: Annotated[list[UUID], Field(min_length=1, max_length=5)]
    active: bool = False


@pytest.fixture
def sample_client():
    app = Flask(__name__)

    @app.post("/")
    def sample():
        try:
            payload = read_json(Sample)
        except InvalidInputError as error:
            return error.response()
        return jsonify(payload.model_dump(mode="json"))

    return app.test_client()


@pytest.fixture
def payload():
    return {
        "name": "  Batch A  ",
        "count": 0,
        "amount": "10.12",
        "stage": "open",
        "day": "2026-11-27",
        "time": "2026-11-27T02:03:04Z",
        "ids": ["ec7fca0e-5546-4a20-a916-fe795f1544be"],
    }


def test_valid_input(sample_client, payload):
    response = sample_client.post("/", json=payload)
    assert response.status_code == 200
    assert response.json == {**payload, "name": "Batch A", "active": False}


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("name", 12),
        ("name", "   "),
        ("name", "n" * 16),
        ("name", "batch\u0085a"),
        ("name", "batch\n"),
        ("count", "12"),
        ("count", True),
        ("count", 101),
        ("amount", "10.123"),
        ("amount", "NaN"),
        ("amount", "Infinity"),
        ("amount", -1),
        ("amount", True),
        ("stage", "closed"),
        ("day", "2026-02-29"),
        ("day", "2026-11-27T00:00:00"),
        ("time", 123),
        ("ids", []),
        ("ids", ["not an ID"]),
        ("active", "false"),
    ],
)
def test_field_errors(sample_client, payload, field, value):
    response = sample_client.post("/", json={**payload, field: value})
    assert response.status_code == 400
    expected = "ids.0" if field == "ids" and value else field
    assert set(response.json["errors"]) == {expected}


def test_missing_field(sample_client, payload):
    del payload["name"]
    response = sample_client.post("/", json=payload)
    assert response.status_code == 400
    assert response.json["errors"] == {"name": "This field is required."}


def test_extra_field_name_and_value_are_not_reflected(sample_client, payload):
    response = sample_client.post("/", json={**payload, "key-from-caller": "value-from-caller"})
    assert response.status_code == 400
    assert response.json["errors"] == {"_body": "Unknown field."}
    assert b"from-caller" not in response.data


@pytest.mark.parametrize("data", ["", "{", "null", "[]", "1", '"text"'])
def test_json_object_required(sample_client, data):
    response = sample_client.post("/", data=data, content_type="application/json")
    assert response.status_code == 400
    assert set(response.json["errors"]) == {"_body"}


def test_json_content_type_required(sample_client):
    response = sample_client.post("/", data="{}", content_type="text/plain")
    assert response.status_code == 400
    assert set(response.json["errors"]) == {"_body"}


def test_large_unquoted_decimal_preserves_fraction():
    class QuantityInput(JsonInput):
        quantity: Decimal

    parsed = QuantityInput.model_validate_json('{"quantity":12345678901234.5678}')
    assert parsed.quantity == Decimal("12345678901234.5678")


# VAL-FINAL-04 (WB GOLIVE-HARDENING decimals): over-precise unquoted literals reach Decimal fields exactly.


def test_over_precise_literals_stay_exact_inside_lists_and_objects():
    class Line(JsonInput):
        amount: Decimal

    class Order(JsonInput):
        lines: list[Line]
        total: Decimal

    parsed = Order.model_validate_json(
        '{"lines":[{"amount":0.1000000000000000055511151231257827},{"amount":2.5}],"total":98765432109876.54321}'
    )
    assert parsed.lines[0].amount == Decimal("0.1000000000000000055511151231257827")
    assert parsed.lines[1].amount == Decimal("2.5")
    assert parsed.total == Decimal("98765432109876.54321")


def test_ordinary_bodies_pass_through_untouched():
    from app.utils.request_validation import exact_decimal_literals

    class QuantityInput(JsonInput):
        quantity: Decimal
        note: str

    for body in (
        b'{"quantity":1.5,"count":3}',
        '{"a":[0.1,0.2,1e5]}',
        b"not json",
        b'{"quantity":1e400}',
        b'{"note":12345678901234.5678}',
    ):
        assert exact_decimal_literals(QuantityInput, body) is body


def test_only_decimal_fields_change_how_an_over_precise_literal_is_read():
    class Line(JsonInput):
        amount: Decimal | None
        label: str = ""

    class Mixed(JsonInput):
        amount: Decimal
        reading: float
        data: StoredJson
        lines: list[Line]
        rates: dict[str, Decimal]
        either: str | Decimal

    long = "12345678901234.5678"
    body = (
        f'{{"amount":{long},"reading":{long},"data":{{"n":{long},"l":[{long}]}},'
        f'"lines":[{{"amount":{long}}},{{"amount":null}}],"rates":{{"nzd":{long}}},"either":{long}}}'
    )
    parsed = Mixed.model_validate_json(body)
    assert parsed.amount == parsed.lines[0].amount == parsed.rates["nzd"] == Decimal(long)
    assert parsed.lines[1].amount is None
    rounded = 12345678901234.568
    assert parsed.reading == rounded
    assert parsed.data == {"n": rounded, "l": [rounded]}, "stored JSON keeps a number a number"
    assert not isinstance(parsed.either, str), "a number never turns into accepted text"


@pytest.mark.parametrize("spelling", ["output_quantity", "quantity"])
def test_every_spelling_of_a_reconciled_quantity_stays_exact(spelling):
    from app.features.reconciliation.routes.reconciliation_routes import ReconcileExecutionInput

    ids = ",".join(f'"{name}":"{uuid4()}"' for name in ("untracked_item_id", "process_id", "step_id"))
    body = f'{{{ids},"name":"Gin","unit":"L","{spelling}":12345678901234.5678}}'
    assert ReconcileExecutionInput.model_validate_json(body).output_quantity == Decimal("12345678901234.5678")


def test_a_number_is_still_refused_as_text_beside_an_exact_decimal():
    class Named(JsonInput):
        amount: Decimal
        name: str
        tags: list[str] = []

    long = "12345678901234.5678"
    for extra in (f'"name":{long}', f'"name":"ok","tags":[{long}]'):
        with pytest.raises(ValidationError, match="string_type"):
            Named.model_validate_json(f'{{"amount":{long},{extra}}}')


@pytest.mark.parametrize("literal", ["1e-10000000000000000000", "-1.5e-99999999999999999999"])
def test_an_exponent_no_decimal_can_hold_is_a_field_error(literal):
    class QuantityInput(JsonInput):
        quantity: Decimal

    app = Flask(__name__)
    with app.test_request_context(
        "/", method="POST", data=f'{{"quantity":{literal}}}', content_type="application/json"
    ):
        with pytest.raises(InvalidInputError) as refused:
            read_json(QuantityInput)
    assert (refused.value.status, list(refused.value.errors)) == (400, ["quantity"])


def test_a_literal_too_large_for_a_float_is_still_refused():
    class QuantityInput(JsonInput):
        quantity: Decimal

    with pytest.raises(ValidationError):
        QuantityInput.model_validate_json('{"quantity":1e400}')


def test_read_json_keeps_an_unquoted_quantity_exact():
    from flask import Flask

    from app.utils.request_validation import read_json

    class QuantityInput(JsonInput):
        quantity: Decimal

    app = Flask(__name__)
    with app.test_request_context(
        "/", method="POST", data='{"quantity":12345678901234.5678}', content_type="application/json"
    ):
        assert read_json(QuantityInput).quantity == Decimal("12345678901234.5678")


def test_text_escapes_reach_validation_unchanged_beside_an_exact_literal():
    class Noted(JsonInput):
        quantity: Decimal
        note: str

    parsed = Noted.model_validate_json('{"quantity":12345678901234.5678,"note":"caf\\u00e9 \\ud83d\\ude00"}')
    assert parsed.note == "café 😀"
    with pytest.raises(ValidationError, match="hex escape"):  # a lone surrogate fails as it always did
        Noted.model_validate_json('{"quantity":12345678901234.5678,"note":"\\ud800"}')
