"""Stable column-cast choices shared by pipeline authoring and execution."""

from __future__ import annotations

import json
from collections.abc import Sequence

COLUMN_TYPE_CHOICES = (
    ("auto", "Use detected type"),
    ("text", "Text"),
    ("boolean", "Boolean"),
    ("smallint", "Small integer"),
    ("integer", "Integer"),
    ("bigint", "Big integer"),
    ("real", "Float (32-bit)"),
    ("double", "Float (64-bit)"),
    ("decimal", "Decimal"),
    ("date", "Date"),
    ("timestamp", "Timestamp"),
    ("time", "Time"),
    ("interval", "Interval / duration"),
    ("binary", "Binary"),
)

COLUMN_TYPE_OVERRIDE_DATA_TYPES = {
    "text": "String",
    "boolean": "Boolean",
    "smallint": "Int16",
    "integer": "Int32",
    "bigint": "Int64",
    "real": "Float32",
    "double": "Float64",
    "decimal": "Decimal(precision=None, scale=None)",
    "date": "Date",
    "timestamp": "Datetime(time_unit='us')",
    "time": "Time",
    "interval": "Duration(time_unit='us')",
    "binary": "Binary",
}

# PostgreSQL types, as information_schema names them, that keep their own type
# in transit. Every other type travels as the server's exact text form.
_POSTGRES_NATIVE_TYPES = frozenset(
    {
        "bigint",
        "boolean",
        "bytea",
        "character",
        "character varying",
        "date",
        "decimal",
        "double precision",
        "integer",
        "interval",
        "money",
        "numeric",
        "real",
        "smallint",
        "text",
        "time with time zone",
        "time without time zone",
        "timestamp with time zone",
        "timestamp without time zone",
    }
)

_ALLOWED_FORM_TYPES = frozenset({"auto", *COLUMN_TYPE_OVERRIDE_DATA_TYPES})


def postgres_transfer_type(data_type: str) -> str:
    """Return the type a PostgreSQL source column has while it is transferred."""

    if data_type in {"ARRAY", "USER-DEFINED"}:
        return "text"
    # PostgreSQL names are lower case. Schemas that already hold Polars names,
    # such as Int64 or Decimal(precision=12, scale=2), need no translation.
    if data_type in _POSTGRES_NATIVE_TYPES or data_type[:1].isupper():
        return data_type
    return "text"


def parse_column_type_override_values(values: Sequence[str]) -> dict[str, str]:
    """Decode repeated schema-select values into a validated override map."""

    overrides: dict[str, str] = {}
    seen: set[str] = set()
    for raw_value in values:
        try:
            payload = json.loads(raw_value)
        except (TypeError, ValueError) as exc:
            raise ValueError("A column type selection is invalid.") from exc
        if (
            not isinstance(payload, list)
            or len(payload) != 2
            or not all(isinstance(item, str) for item in payload)
        ):
            raise ValueError("A column type selection is invalid.")
        column, selected_type = payload
        if not column or selected_type not in _ALLOWED_FORM_TYPES:
            raise ValueError("A column type selection is invalid.")
        if column in seen:
            raise ValueError("A column can have only one cast type.")
        seen.add(column)
        if selected_type != "auto":
            if len(column) > 256:
                raise ValueError("Cast column names must be 256 characters or fewer.")
            overrides[column] = selected_type
    return overrides
