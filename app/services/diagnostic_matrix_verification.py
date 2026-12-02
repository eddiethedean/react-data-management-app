"""Bounded typed fixture verification shared by execution and provider fences."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from app.connectors.base import TransferBatch
from app.connectors.errors import ConnectorError, TransferErrorCode
from app.domain.catalogs import ObjectSchema
from app.services.diagnostic_matrix_catalog import Scenario, rows_match


@dataclass(frozen=True)
class MatrixFence:
    case: Scenario
    seed: bool
    expected_identity: str | None
    limits: dict[str, int]
    sibling: dict | None = None
    sibling_identity: str | None = None
    authorization_check: Callable[[], None] | None = None

    def authorize(self) -> None:
        if self.authorization_check is not None:
            self.authorization_check()

    @property
    def creates(self) -> bool:
        return self.seed or not self.case.seed


def schema_matches(schema: ObjectSchema, case: Scenario, *, seed: bool = False) -> bool:
    from app.services.transfer_engine import _normalized_source_type

    names = tuple(col.name for col in schema.columns)
    if names != case.columns(seed=seed):
        return False
    types = tuple(_normalized_source_type(col.data_type) for col in schema.columns)
    expected = tuple(
        {"integer": "int64", "text": "string", "decimal": "decimal(5,2)", "boolean": "boolean"}[
            kind
        ]
        for kind in case.types(seed=seed)
    )
    return types == expected


def bounded_rows(
    batches: Iterable[TransferBatch], *, columns: tuple[str, ...], max_rows: int, max_bytes: int
) -> list[tuple]:
    rows: list[tuple] = []
    size = 0
    iterator = iter(batches)
    try:
        for batch in iterator:
            size += batch.byte_count
            if (
                len(rows) + batch.row_count > max_rows
                or size > max_bytes
                or tuple(batch.frame.columns) != columns
                or batch.frame.height != batch.row_count
            ):
                raise ConnectorError(
                    TransferErrorCode.SOURCE_LIMIT_EXCEEDED,
                    "The diagnostic fixture exceeded its bounded schema, rows or bytes.",
                    retryable=False,
                )
            rows.extend(batch.frame.rows())
    finally:
        closer = getattr(iterator, "close", None)
        if callable(closer):
            closer()
    return rows


def verify_input(
    schema: ObjectSchema, batches: Iterable[TransferBatch], fence: MatrixFence
) -> None:
    case, seed = fence.case, fence.seed
    if not schema_matches(schema, case, seed=seed):
        raise ConnectorError(
            TransferErrorCode.DIAGNOSTIC_FIXTURE_MISMATCH,
            "The approved synthetic source schema did not match.",
            retryable=False,
        )
    rows = bounded_rows(
        batches,
        columns=case.columns(seed=seed),
        max_rows=fence.limits["rows"],
        max_bytes=fence.limits["bytes"],
    )
    if not rows_match(rows, case.input_rows(seed=seed)):
        raise ConnectorError(
            TransferErrorCode.DIAGNOSTIC_FIXTURE_MISMATCH,
            "The approved synthetic source values did not match. No destination load was started.",
            retryable=False,
        )


def read_fixture(
    reader, credentials, locator, *, case: Scenario, seed: bool, limits: dict[str, int]
) -> dict[str, Any]:
    expected = case.expected(seed=seed)
    schema = reader.inspect_object(credentials, locator)
    if not schema_matches(schema, case, seed=seed):
        return {
            "diagnostic_schema_match": False,
            "diagnostic_readback_state": "mismatch",
            "diagnostic_readback_reason": "readback_schema_mismatch",
        }
    rows = bounded_rows(
        reader.extract(
            credentials,
            locator,
            batch_rows=min(limits["rows"] + 1, 32),
            batch_bytes=limits["bytes"],
        ),
        columns=case.columns(seed=seed),
        max_rows=limits["rows"],
        max_bytes=limits["bytes"],
    )
    verified = rows_match(rows, expected)
    return {
        "diagnostic_schema_match": True,
        "diagnostic_values_match": verified,
        "diagnostic_observed_rows": len(rows),
        "diagnostic_readback_state": "verified" if verified else "mismatch",
        **({} if verified else {"diagnostic_readback_reason": "readback_value_mismatch"}),
    }


def require_verified_baseline(facts: dict) -> None:
    if facts.get("diagnostic_readback_state") != "verified":
        raise ConnectorError(
            TransferErrorCode.DESTINATION_CONFLICT,
            "The suite-owned scratch baseline changed before publication.",
            retryable=False,
        )
