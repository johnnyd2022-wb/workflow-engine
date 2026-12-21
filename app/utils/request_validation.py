"""Field validation at the HTTP boundary.

Declare endpoint schemas with the same constraints as their domain and storage. JSON
uses strict Pydantic types. Dates, UUIDs, decimal strings and enum values use their
standard JSON representations. Schemas reject extra fields by default.
"""

import json
from datetime import datetime
from decimal import Decimal, InvalidOperation
from math import isfinite
from types import NoneType, UnionType
from typing import Annotated, TypeAliasType, Union, get_args, get_origin
from unicodedata import category

from flask import jsonify, request
from pydantic import (
    AliasChoices,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    ValidationError,
)
from pydantic.fields import FieldInfo


def _check_name(value):
    if isinstance(value, str) and any(category(character) in {"Cc", "Cs"} for character in value):
        raise ValueError("Control characters are not allowed.")
    return value


CleanText = Annotated[str, StringConstraints(strip_whitespace=True), BeforeValidator(_check_name)]
CleanName = Annotated[CleanText, StringConstraints(min_length=1)]


def _parse_optional_iso_datetime(value: object) -> datetime | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError("Enter an ISO date or datetime.")
    return datetime.fromisoformat(value)


OptionalIsoDateTime = Annotated[datetime | None, BeforeValidator(_parse_optional_iso_datetime)]


def validate_json_storage(value):
    """Reject values PostgreSQL JSONB cannot represent, including in nested metadata."""
    if isinstance(value, dict):
        for key, item in value.items():
            validate_json_storage(key)
            validate_json_storage(item)
    elif isinstance(value, list):
        for item in value:
            validate_json_storage(item)
    elif isinstance(value, str) and ("\x00" in value or any(category(char) == "Cs" for char in value)):
        raise ValueError("Use valid text without null characters.")
    elif isinstance(value, float) and not isfinite(value):
        raise ValueError("Enter a finite number.")
    return value


StoredJson = Annotated[JsonValue, BeforeValidator(validate_json_storage)]


class _ExactLiteral(str):
    """A JSON number literal a float cannot hold exactly, carried on as its own text."""


def _destinations(annotation) -> list:
    """The concrete types a field accepts, with aliases, ``Annotated`` and unions unwrapped."""
    if isinstance(annotation, TypeAliasType):
        return _destinations(annotation.__value__)
    origin = get_origin(annotation)
    if origin is Annotated:
        return _destinations(get_args(annotation)[0])
    if origin in (Union, UnionType):
        return [found for choice in get_args(annotation) for found in _destinations(choice)]
    return [annotation]


def _spellings(name: str, field: FieldInfo) -> set[str]:
    """Every key a body may use for a field, including each ``AliasChoices`` alternative."""
    accepted = field.validation_alias
    choices = accepted.choices if isinstance(accepted, AliasChoices) else [accepted]
    return {name, *(choice for choice in (field.alias, *choices) if isinstance(choice, str))}


def _place_literals(value, destinations: list):
    """Settle each ``_ExactLiteral`` by where it lands. Returns the value and whether one was kept exact.

    A Decimal field gets the literal's text; everything else gets the float it would have got anyway.
    A field that also takes text or a float is left alone: quoting there would change what it stores.
    """
    if isinstance(value, _ExactLiteral):
        if Decimal in destinations and str not in destinations and float not in destinations:
            return str(value), True
        return float(value), False
    exact = False
    if isinstance(value, dict):
        models = [d for d in destinations if isinstance(d, type) and issubclass(d, BaseModel)]
        mappings = [get_args(d)[1] for d in destinations if get_origin(d) is dict]
        placed = {}
        for key, item in value.items():
            targets = [found for annotation in mappings for found in _destinations(annotation)]
            for model in models:
                for name, field in model.model_fields.items():
                    if key in _spellings(name, field):
                        targets += _destinations(field.annotation)
            placed[key], kept = _place_literals(item, targets)
            exact = exact or kept
        return placed, exact
    if isinstance(value, list):
        targets = [
            found
            for destination in destinations
            if get_origin(destination) in (list, tuple, set, frozenset)
            for annotation in get_args(destination)
            for found in _destinations(annotation)
        ]
        placed = []
        for item in value:
            item, kept = _place_literals(item, targets)
            placed.append(item)
            exact = exact or kept
        return placed, exact
    return value, False


def exact_decimal_literals(schema: type[BaseModel], data: str | bytes | bytearray) -> str | bytes | bytearray:
    """Keep the JSON numbers a float would round exact for ``schema``'s Decimal fields (VAL-FINAL-04).

    Pydantic reads every JSON number through a 64-bit float before a Decimal field sees it, so an
    unquoted ``12345678901234.5678`` arrived as ``12345678901234.568``. Where such a literal lands on a
    Decimal field it becomes a JSON string of its exact text, which Decimal fields already accept. Text,
    float and stored-JSON fields are validated as before, and a body with nothing to keep exact is
    returned as it came. An exponent no Decimal can hold is a field error, not a rounded zero.
    """
    raw = data.decode("utf-8", errors="strict") if isinstance(data, (bytes, bytearray)) else data
    lossy = False

    def parse_float(literal: str):
        nonlocal lossy
        number = float(literal)
        if not isfinite(number):
            return number  # too large for a float: still refused as non-finite
        try:
            exact = Decimal(repr(number)) == Decimal(literal)
        except InvalidOperation:  # an exponent beyond Decimal's own range, which a float rounds to zero
            exact = False
        if exact:
            return number
        lossy = True
        return _ExactLiteral(literal)

    try:
        parsed = json.loads(raw, parse_float=parse_float)
        if not lossy:
            return data
        placed, kept = _place_literals(parsed, [schema])
    except (ValueError, RecursionError):
        return data  # Pydantic reports the malformed body exactly as before.
    if not kept:
        return data
    return json.dumps(placed, allow_nan=True)  # ASCII escapes, so text reaches Pydantic as it was sent


class JsonInput(BaseModel):
    """Base for route-specific JSON object schemas."""

    model_config = ConfigDict(
        strict=True, extra="forbid", allow_inf_nan=False, validate_default=True, loc_by_alias=False
    )

    @classmethod
    def model_validate_json(cls, json_data, **kwargs):
        """Validate JSON with over-precise number literals kept exact (``exact_decimal_literals``)."""
        try:
            json_data = exact_decimal_literals(cls, json_data)
        except UnicodeDecodeError:
            pass  # Pydantic reports the undecodable body as before.
        return super().model_validate_json(json_data, **kwargs)


class _ServiceInput(JsonInput):
    """Validate JSON storage types when the called service already owns the schema."""

    model_config = ConfigDict(extra="allow")
    __pydantic_extra__: dict[str, StoredJson] = Field(init=False)


_MESSAGES = {
    "missing": "This field is required.",
    "string_too_short": "This text is too short.",
    "string_too_long": "This text is too long.",
    "string_pattern_mismatch": "Use the required format.",
    "string_type": "Enter text.",
    "int_type": "Enter a whole number.",
    "bool_type": "Use true or false.",
    "list_type": "Use a list.",
    "too_short": "Include more items.",
    "too_long": "Include fewer items.",
    "finite_number": "Enter a finite number.",
    "decimal_max_places": "Use fewer decimal places.",
    "decimal_max_digits": "Use fewer digits.",
    "greater_than": "This value is below the allowed range.",
    "greater_than_equal": "This value is below the allowed range.",
    "less_than": "This value is above the allowed range.",
    "less_than_equal": "This value is above the allowed range.",
    "enum": "Choose an allowed value.",
    "literal_error": "Choose an allowed value.",
    "extra_forbidden": "Unknown field.",
    "json_invalid": "Send a valid JSON object.",
    "model_type": "Send a JSON object.",
}


class InvalidInputError(ValueError):
    """Field errors safe to display in JSON responses or HTML forms."""

    def __init__(
        self,
        errors: dict[str, str],
        *,
        identify_field: bool = False,
        missing_fields: frozenset[str] = frozenset(),
        status: int = 400,
    ):
        message = "Check the request fields."
        if len(errors) == 1:
            field, message = next(iter(errors.items()))
            if identify_field and field != "_body":
                message = f"{field} needs attention. {message}"
        super().__init__(message)
        self.errors = errors
        self.status = status
        self.missing_fields = missing_fields

    def response(self):
        return jsonify(error=str(self), errors=self.errors), self.status


def read_json[Payload: JsonInput](schema: type[Payload], *, validation_status: int = 400) -> Payload:
    """Read and validate a JSON object without reflecting caller-controlled values."""
    if not request.is_json:
        raise InvalidInputError({"_body": "Send an application/json request."})
    try:
        return schema.model_validate_json(request.get_data())
    except ValidationError as exc:
        raise _format_errors(schema, exc, status=validation_status) from None


def read_service_json() -> dict:
    return read_json(_ServiceInput).model_extra or {}


def read_form[Payload: JsonInput](schema: type[Payload]) -> Payload:
    """Validate a flat HTML form, leaving CSRF handling to Flask-WTF."""
    values = {}
    for name, entries in request.form.lists():
        if name == "csrf_token":
            continue
        if len(entries) != 1:
            field = name if name in schema.model_fields else "_body"
            raise InvalidInputError({field: "Use one value for this field."})
        values[name] = entries[0]
    try:
        return schema.model_validate(values)
    except ValidationError as exc:
        raise _format_errors(schema, exc) from None


def _format_errors(schema: type[JsonInput], exc: ValidationError, *, status: int = 400) -> InvalidInputError:
    errors: dict[str, str] = {}
    missing_fields = set()
    for error in exc.errors(include_url=False, include_context=False, include_input=False):
        kind = error["type"]
        field = _field_path(schema, error["loc"])
        errors.setdefault(field, _MESSAGES.get(kind, "Enter a valid value."))
        if kind == "missing":
            missing_fields.add(field)
    return InvalidInputError(errors, identify_field=True, missing_fields=frozenset(missing_fields), status=status)


def _field_path(schema: type[JsonInput], location: tuple) -> str:
    """Use declared names and list indices. Caller-controlled object keys are omitted."""
    annotation = schema
    path = []
    for part in location:
        if get_origin(annotation) is UnionType:
            variants = tuple(choice for choice in get_args(annotation) if choice is not NoneType)
            if len(variants) == 1:
                annotation = variants[0]
        if get_origin(annotation) is Annotated:
            annotation = get_args(annotation)[0]
        if isinstance(part, int) and get_origin(annotation) is list:
            annotation = get_args(annotation)[0]
        elif isinstance(annotation, type) and issubclass(annotation, JsonInput) and part in annotation.model_fields:
            annotation = annotation.model_fields[part].annotation
        else:
            break
        path.append(str(part))
    return ".".join(path) or "_body"


def query_text(name: str, *, default: str = "", max_length: int = 255) -> str:
    """Read one bounded query string value."""
    values = request.args.getlist(name)
    if not values:
        return default
    if len(values) != 1:
        raise InvalidInputError({name: "Use one value for this parameter."})
    value = values[0]
    if len(value) > max_length or any(category(character) in {"Cc", "Cs"} for character in value):
        raise InvalidInputError({name: f"Enter text of up to {max_length} characters."})
    return value.strip()


def query_int(name: str, *, default: int, minimum: int, maximum: int) -> int:
    """Read a bounded non-negative integer from a URL query string."""
    raw = query_text(name, default=str(default), max_length=24)
    if not raw.isascii() or not raw.isdecimal():
        raise InvalidInputError({name: f"{name} must be an integer."})
    value = int(raw)
    if not minimum <= value <= maximum:
        raise InvalidInputError({name: f"{name} must be between {minimum} and {maximum}."})
    return value
