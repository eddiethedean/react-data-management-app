"""Stable transfer error codes. UI and audit rows receive only these plus a sanitized summary."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum

import polars as pl

from app.domain.csv_inference import CsvTimestampPrecisionError
from app.domain.feedback import DataImpact

# Polars reports a Rust panic with an exception that does not inherit from
# Exception. Work boundaries must catch it too, or one value can end the worker.
TRANSFER_FAILURES = (Exception, pl.exceptions.PanicException)


class TransferErrorCode(StrEnum):
    CREDENTIALS_MISSING = "credentials_missing"
    CREDENTIALS_STALE = "credentials_stale"
    AUTHENTICATION_FAILED = "authentication_failed"
    PERMISSION_DENIED = "permission_denied"
    ENDPOINT_BLOCKED = "endpoint_blocked"
    TLS_FAILED = "tls_failed"
    CONNECTION_TIMEOUT = "connection_timeout"
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    RATE_LIMITED = "rate_limited"
    SOURCE_NOT_FOUND = "source_not_found"
    DESTINATION_NOT_FOUND = "destination_not_found"
    SCHEMA_DRIFT = "schema_drift"
    SENSITIVE_DATA_GUARDRAIL_BLOCKED = "sensitive_data_guardrail_blocked"
    UNSUPPORTED_TYPE = "unsupported_type"
    SOURCE_LIMIT_EXCEEDED = "source_limit_exceeded"
    SPOOL_LIMIT_EXCEEDED = "spool_limit_exceeded"
    RUN_TIMEOUT = "run_timeout"
    DESTINATION_CONFLICT = "destination_conflict"
    COMPUTE_NOT_READY = "compute_not_ready"
    METADATA_INCOMPLETE = "metadata_incomplete"
    PARTIAL_WRITE = "partial_write"
    PUBLISH_UNCERTAIN = "publish_uncertain"
    VERIFICATION_FAILED = "verification_failed"
    DIAGNOSTIC_FIXTURE_MISMATCH = "diagnostic_fixture_mismatch"
    CANCELLED_BY_USER = "cancelled_by_user"
    WORKER_LOST = "worker_lost"
    INTERNAL_ERROR = "internal_error"


RETRYABLE_CODES = frozenset(
    {
        TransferErrorCode.PROVIDER_UNAVAILABLE,
        TransferErrorCode.RATE_LIMITED,
        TransferErrorCode.CONNECTION_TIMEOUT,
        TransferErrorCode.RUN_TIMEOUT,
        TransferErrorCode.WORKER_LOST,
    }
)


def unmatched_columns_message(names: Sequence[str]) -> str:
    """Name the source columns that a destination table has no place for."""
    shown = ", ".join(f"“{name[:63]}”" for name in names[:5])
    more = f" and {len(names) - 5} more" if len(names) > 5 else ""
    noun, verb = ("column", "is") if len(names) == 1 else ("columns", "are")
    return f"The source {noun} {shown}{more} {verb} not in the destination table."


@dataclass
class ConnectorError(Exception):
    code: TransferErrorCode
    summary: str
    retryable: bool | None = None
    provider_correlation_id: str = ""
    http_status: int | None = None
    sqlstate: str = ""
    data_impact: DataImpact | None = None
    field_errors: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.retryable is None:
            self.retryable = self.code in RETRYABLE_CODES

    def __str__(self) -> str:
        return self.summary


class UnsupportedCsvTimestampError(ConnectorError):
    """Keep the precision failure identifiable across the connector boundary."""

    def __init__(self, error: CsvTimestampPrecisionError) -> None:
        super().__init__(TransferErrorCode.UNSUPPORTED_TYPE, str(error), retryable=False)


class DiagnosticConnectorError(ConnectorError):
    """A provider error with a safe, diagnostic-only report code."""

    def __init__(
        self,
        code: TransferErrorCode,
        summary: str,
        *,
        diagnostic_code: str,
        retryable: bool | None = None,
    ) -> None:
        super().__init__(code, summary, retryable=retryable)
        self.diagnostic_code = diagnostic_code
