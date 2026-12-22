"""Exact floating-point conversion checks for live and emulated PostgreSQL loads."""

from __future__ import annotations

import math
import struct
from collections.abc import Mapping

import polars as pl

from app.connectors.errors import ConnectorError, TransferErrorCode

_INTEGER_POLARS_TYPES = (
    pl.Int8,
    pl.Int16,
    pl.Int32,
    pl.Int64,
    pl.UInt8,
    pl.UInt16,
    pl.UInt32,
    pl.UInt64,
)


def _is_exactly_representable_as_float(value: int | float, target_type: str) -> bool:
    """Check whether a PostgreSQL floating-point conversion preserves a numeric value."""

    try:
        if target_type == "real":
            converted = struct.unpack("!f", struct.pack("!f", value))[0]
        else:
            converted = float(value)
    except (OverflowError, ValueError, struct.error):
        return False
    return converted == value or (
        isinstance(value, float) and math.isnan(value) and math.isnan(converted)
    )


def validate_postgres_float_batch(frame: pl.DataFrame, target_types: Mapping[str, str]) -> None:
    """Reject integer or Float64 values that a floating-point destination would round."""

    for name, target_type in target_types.items():
        dtype = frame.schema.get(name)
        if dtype not in _INTEGER_POLARS_TYPES and not (
            dtype == pl.Float64 and target_type == "real"
        ):
            continue
        if target_type not in {"real", "double precision"}:
            continue
        if any(
            value is not None and not _is_exactly_representable_as_float(value, target_type)
            for value in frame.get_column(name)
        ):
            float_name = "REAL" if target_type == "real" else "DOUBLE PRECISION"
            value_kind = "integer" if dtype in _INTEGER_POLARS_TYPES else "value"
            raise ConnectorError(
                TransferErrorCode.SCHEMA_DRIFT,
                f"Destination column '{name}' cannot store every source {value_kind} exactly as "
                f"{float_name}.",
                retryable=False,
                field_errors={
                    f"Destination column {name}": (
                        "At least one source value would be rounded. Choose a destination type "
                        "with sufficient precision, or set an explicit column type override if the "
                        "conversion is intentional."
                    )
                },
            )
