"""Provider-neutral extract/load orchestration."""

from __future__ import annotations

import hashlib
import hmac
import io
import logging
import os
import re
import struct
import tempfile
from collections.abc import Callable, Mapping
from typing import Literal, TypeVar, cast

import polars as pl
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy.orm import Session

from app.application.ports import Clock, Sleeper, system_clock, system_sleep
from app.config import Settings
from app.connectors.base import (
    AbortResult,
    ColumnSchema,
    DestinationManifest,
    DestinationRowCounter,
    DestinationSchemaInspector,
    DestinationWriter,
    LoadSession,
    ObjectSchema,
    ProviderCapabilities,
    SourceReader,
    TransferBatch,
)
from app.connectors.errors import TRANSFER_FAILURES, ConnectorError, TransferErrorCode
from app.connectors.locators import (
    DatabricksTableLocator,
    DefinitionSnapshot,
    FoundryUploadLocator,
    PostgresAppendPolicy,
    PostgresReplacePolicy,
    PostgresTableLocator,
    PostgresUpsertPolicy,
)
from app.connectors.registry import (
    destination_writer_for,
    route_allowed,
    source_reader_for,
    writer_enabled,
)
from app.domain.feedback import DataImpact
from app.domain.pipelines.guardrails import (
    GuardrailAction,
    SsnScan,
    databricks_guardrail_source_key,
)
from app.models import PipelineRun
from app.services import pipeline_runs
from app.services.catalogs import (
    invalidate_published_databricks_table_cache,
    invalidate_published_foundry_file_cache,
)
from app.services.column_casting import (
    apply_column_type_overrides_to_schema,
    cast_batch_columns,
    source_transfer_schema,
)
from app.services.guardrail_schema import (
    guardrail_review_hmac_key,
    project_schema_for_guardrails,
)
from app.services.pipeline_metadata import manifest_metadata
from app.services.pipeline_state import RunConflictError

CancelCheck = Callable[[], bool]
RoleT = TypeVar("RoleT")
log = logging.getLogger(__name__)


def _require_role(
    candidate: object,
    role: type[RoleT],
    label: str,
    capability: Literal["source", "destination"],
) -> RoleT:
    """Validate an injected adapter before any transfer state changes or I/O."""

    if not isinstance(candidate, role):
        raise ConnectorError(
            TransferErrorCode.INTERNAL_ERROR,
            f"The selected provider does not support {label}.",
            retryable=False,
        )
    capabilities = getattr(candidate, "capabilities", None)
    if not isinstance(capabilities, ProviderCapabilities) or not getattr(capabilities, capability):
        raise ConnectorError(
            TransferErrorCode.INTERNAL_ERROR,
            f"The selected provider does not support {label}.",
            retryable=False,
        )
    return cast(RoleT, candidate)


def _destination_row_count(destination, credentials, locator) -> int | None:
    """Read destination counts as best-effort telemetry, never as a run prerequisite."""

    if (
        not isinstance(destination, DestinationRowCounter)
        or not destination.capabilities.exact_row_counts
    ):
        return None
    try:
        value = destination.count_rows(credentials, locator)
    except ConnectorError:
        return None
    return int(value) if value is not None else None


def _reconcile_write_result(
    snapshot: DefinitionSnapshot,
    *,
    source_rows: int,
    manifest: DestinationManifest,
    destination_rows_before: int | None,
    destination_rows_after: int | None,
    destination: DestinationWriter,
) -> tuple[str, str | None, dict[str, object]]:
    """Compare destination results using the selected write policy's semantics."""

    policy = snapshot.write_policy
    facts: dict[str, object] = {
        "source_rows": source_rows,
        "loaded_rows": manifest.rows,
        "destination_rows_before": destination_rows_before,
        "destination_rows_after": destination_rows_after,
        "destination_row_delta": (
            destination_rows_after - destination_rows_before
            if destination_rows_before is not None and destination_rows_after is not None
            else None
        ),
        "write_policy": policy.kind,
    }
    weak_level = destination.capabilities.verification_level
    if weak_level == "exact":
        weak_level = "provider_write_count"

    if isinstance(policy, PostgresAppendPolicy):
        expected_rows = source_rows
        facts["expected_rows"] = expected_rows
        if manifest.rows != expected_rows:
            return (
                weak_level,
                "Append reconciliation failed: the destination reported "
                f"{manifest.rows} rows for {source_rows} source rows. Inspect the destination before retrying.",
                facts,
            )
        if destination_rows_before is None or destination_rows_after is None:
            return "provider_write_count", None, facts
        expected_delta = destination_rows_after - destination_rows_before
        if expected_delta != expected_rows:
            # The aggregate table count can include writes from other runs or
            # external clients. The statement manifest is per-run evidence;
            # when the global delta disagrees, keep the run successful but
            # downgrade verification because the extra change is unattributable.
            facts["verification_limitation"] = "aggregate_count_changed_during_transfer"
            return "provider_write_count", None, facts
        return "exact", None, facts

    if isinstance(policy, PostgresReplacePolicy):
        expected_rows = source_rows
        facts["expected_rows"] = expected_rows
        if manifest.rows != expected_rows:
            return (
                weak_level,
                "Replace reconciliation failed: the destination reported "
                f"{manifest.rows} rows for {source_rows} source rows. Inspect the destination before retrying.",
                facts,
            )
        if destination_rows_after is None:
            return "provider_write_count", None, facts
        if destination_rows_after != expected_rows:
            return (
                weak_level,
                "Replace reconciliation failed: the destination contains "
                f"{destination_rows_after} rows after replacing it with {expected_rows} source rows. "
                "Inspect the destination before retrying.",
                facts,
            )
        return "exact", None, facts

    if isinstance(policy, PostgresUpsertPolicy):
        expected_rows_text = manifest.details.get("expected_rows")
        if expected_rows_text is not None:
            try:
                expected_rows = int(expected_rows_text)
            except (TypeError, ValueError):
                expected_rows = -1
            facts["expected_rows"] = expected_rows
            if expected_rows < 0 or manifest.rows != expected_rows:
                return (
                    weak_level,
                    "Upsert reconciliation failed: the destination did not apply the expected "
                    f"{expected_rows} distinct source keys (reported {manifest.rows}). "
                    "Inspect the destination before retrying.",
                    facts,
                )
            return "exact", None, facts
        if manifest.rows < 0 or manifest.rows > source_rows:
            return (
                weak_level,
                "Upsert reconciliation failed: the destination reported an impossible row count. "
                "Inspect the destination before retrying.",
                facts,
            )
        # Upsert ignore and key-only upserts may legitimately write fewer rows
        # than the source because existing keys are left untouched.
        return "provider_write_count", None, facts

    return weak_level, None, facts


def _schema_manifest(schema: ObjectSchema) -> dict:
    return {
        "columns": [
            {
                "name": column.name,
                "data_type": column.data_type,
                "nullable": column.nullable,
            }
            for column in schema.columns
        ],
        "primary_key": list(schema.primary_key),
        "unique_constraints": [list(item) for item in schema.unique_constraints],
    }


def _normalized_source_type(data_type: object) -> str:
    """Normalize provider and Polars type labels for scan-time drift checks."""
    value = str(data_type).casefold().strip()
    decimal = re.fullmatch(
        r"(?:decimal|numeric)(?:\(precision=(\d+),\s*scale=(\d+)\)|\s*\((\d+)\s*,\s*(\d+)\))", value
    )
    if decimal:
        precision = decimal.group(1) or decimal.group(3)
        scale = decimal.group(2) or decimal.group(4)
        if int(precision) > 38 or int(scale) > int(precision):
            return "string"
        return f"decimal({precision},{scale})"
    if value in {"numeric", "decimal"}:
        return "string"
    aliases = {
        "string": "string",
        "str": "string",
        "utf8": "string",
        "text": "string",
        "character varying": "string",
        "varchar": "string",
        "char": "string",
        "varchar(100)": "string",
        "character": "string",
        "boolean": "boolean",
        "bool": "boolean",
        "smallint": "int16",
        "int16": "int16",
        "integer": "int32",
        "int": "int32",
        "int32": "int32",
        "bigint": "int64",
        "int64": "int64",
        "real": "float32",
        "float32": "float32",
        "double precision": "float64",
        "float64": "float64",
        "date": "date",
        "time": "time",
        "time without time zone": "time",
        # PostgreSQL transports TIME WITH TIME ZONE as exact text because
        # Polars has no time dtype that can retain the offset.
        "time with time zone": "string",
        "binary": "binary",
        "bytea": "binary",
        "timestamp": "timestamp",
        "timestamp without time zone": "timestamp",
        "datetime(time_unit='us')": "timestamp",
        "datetime(time_unit='us', time_zone=none)": "timestamp",
        "timestamp with time zone": "timestamptz",
        "datetime(time_unit='us', time_zone='utc')": "timestamptz",
        "interval": "string",
        "money": "string",
        "duration(time_unit='us')": "duration(time_unit='us')",
    }
    if value.startswith(("varchar(", "character varying(", "char(", "character(")):
        return "string"
    return aliases.get(value, value)


class _EncryptedBatchSpool:
    """A bounded disk spool that keeps pre-scanned source batches encrypted."""

    _HEADER = struct.Struct(">QQQQ")

    def __init__(self, *, run_id: str, maximum_bytes: int, directory: str | None = None) -> None:
        self._file = tempfile.TemporaryFile(mode="w+b", dir=directory or None)
        self._cipher = AESGCM(AESGCM.generate_key(bit_length=256))
        self._run_id = run_id.encode("utf-8")
        self._maximum_bytes = maximum_bytes
        self._stored_bytes = 0

    def append(self, batch: TransferBatch) -> None:
        payload = io.BytesIO()
        batch.frame.write_ipc(payload, compression="zstd")
        plaintext = payload.getvalue()
        nonce = os.urandom(12)
        associated_data = struct.pack(">QQQ", batch.sequence, batch.row_count, batch.byte_count)
        ciphertext = self._cipher.encrypt(nonce, plaintext, self._run_id + associated_data)
        record_size = self._HEADER.size + len(nonce) + len(ciphertext)
        if self._stored_bytes + record_size > self._maximum_bytes:
            raise ConnectorError(
                TransferErrorCode.SPOOL_LIMIT_EXCEEDED,
                "The encrypted pre-write scan spool exceeded its configured size limit.",
                retryable=False,
            )
        self._file.write(
            self._HEADER.pack(batch.sequence, batch.row_count, batch.byte_count, len(ciphertext))
        )
        self._file.write(nonce)
        self._file.write(ciphertext)
        self._stored_bytes += record_size

    def batches(self):
        self._file.flush()
        self._file.seek(0)
        while True:
            header = self._file.read(self._HEADER.size)
            if not header:
                return
            if len(header) != self._HEADER.size:
                raise ConnectorError(
                    TransferErrorCode.INTERNAL_ERROR,
                    "The encrypted source scan spool could not be read.",
                    retryable=False,
                )
            sequence, row_count, byte_count, ciphertext_size = self._HEADER.unpack(header)
            nonce = self._file.read(12)
            ciphertext = self._file.read(ciphertext_size)
            if len(nonce) != 12 or len(ciphertext) != ciphertext_size:
                raise ConnectorError(
                    TransferErrorCode.INTERNAL_ERROR,
                    "The encrypted source scan spool could not be read.",
                    retryable=False,
                )
            associated_data = struct.pack(">QQQ", sequence, row_count, byte_count)
            try:
                plaintext = self._cipher.decrypt(nonce, ciphertext, self._run_id + associated_data)
                frame = pl.read_ipc(io.BytesIO(plaintext))
            except Exception as exc:
                raise ConnectorError(
                    TransferErrorCode.INTERNAL_ERROR,
                    "The encrypted source scan spool could not be verified.",
                    retryable=False,
                ) from exc
            yield TransferBatch(
                frame=frame,
                row_count=int(row_count),
                byte_count=int(byte_count),
                sequence=int(sequence),
            )

    def close(self) -> None:
        self._file.close()


def _metadata_guardrail_findings(schema: ObjectSchema) -> list[dict[str, object]]:
    is_databricks = isinstance(schema.locator, DatabricksTableLocator)
    detector = "databricks_metadata" if is_databricks else "foundry_metadata"
    source = "Databricks metadata" if is_databricks else "Foundry metadata"
    findings: dict[str, dict[str, object]] = {}
    for name, markers in schema.column_sensitivity_markers:
        if markers:
            findings[name] = {
                "detector": detector,
                "source": source,
                "column": name,
                "count": None,
            }
    for column in schema.columns:
        if column.sensitivity_markers:
            findings[column.name] = {
                "detector": detector,
                "source": source,
                "column": column.name,
                "count": None,
            }
    return [findings[name] for name in sorted(findings)]


def _guardrail_document(
    findings: list[dict[str, object]],
    *,
    actions: list[GuardrailAction],
    outcome: str,
    scan_complete: bool,
    scanned_rows: int = 0,
    scanned_bytes: int = 0,
    removed_columns: tuple[str, ...] = (),
    hashed_columns: tuple[str, ...] = (),
    blocked_reason: str = "",
) -> dict[str, object]:
    return {
        "version": 1,
        "outcome": outcome,
        "execution_outcome": "not_started",
        "destination_outcome": "unchanged" if outcome == "blocked" else "pending",
        "scan_complete": scan_complete,
        "scanned_rows": scanned_rows,
        "scanned_bytes": scanned_bytes,
        "findings": findings,
        "actions": [action.model_dump(mode="json") for action in actions],
        "removed_columns": list(removed_columns),
        "hashed_columns": list(hashed_columns),
        "blocked_reason": blocked_reason,
    }


def _effective_actions(
    findings: list[dict[str, object]],
    actions: list[GuardrailAction],
) -> tuple[dict[str, str], list[dict[str, object]]]:
    by_finding = {(action.detector, action.column): action for action in actions}
    effective: dict[str, set[str]] = {}
    resolved_findings: list[dict[str, object]] = []
    for finding in findings:
        detector = str(finding.get("detector") or "")
        column = str(finding.get("column") or "")
        saved = by_finding.get((detector, column))
        selected = saved.action if saved else None
        resolved = dict(finding)
        review_key = resolved.pop("review_key", None)
        if saved and saved.action == "keep" and review_key not in (None, saved.review_key):
            # The person reviewed other values, so their decision does not cover these.
            selected = None
            resolved["review_changed"] = True
        resolved["action"] = selected
        resolved["outcome"] = "applied" if selected else "review_required"
        resolved_findings.append(resolved)
        # A kept column was reviewed as not sensitive, so it needs no transform.
        if selected and selected != "keep":
            effective.setdefault(column, set()).add(selected)
    resolved_actions = {
        column: "remove" if "remove" in values else "hash" for column, values in effective.items()
    }
    for finding in resolved_findings:
        column = str(finding.get("column") or "")
        if finding.get("action"):
            finding["effective_action"] = resolved_actions.get(column)
    return resolved_actions, resolved_findings


def _transform_schema_for_guardrails(schema: ObjectSchema, actions: dict[str, str]) -> ObjectSchema:
    return project_schema_for_guardrails(schema, actions)


def _guardrail_hmac_key(
    settings: Settings, run: PipelineRun, snapshot: DefinitionSnapshot
) -> bytes:
    key = settings.api_token_key_ring[settings.api_token_active_key_id]
    context = (
        b"data-mover-sensitive-guardrail-v1\x00"
        + str(run.user_id).encode("utf-8")
        + b"\x00"
        + (snapshot.pipeline_id or run.pipeline_definition_id or "").encode("utf-8")
    )
    return hmac.new(key, context, hashlib.sha256).digest()


def _transform_batch_for_guardrails(
    batch: TransferBatch,
    actions: dict[str, str],
    *,
    hmac_key: bytes,
) -> TransferBatch:
    removed = [name for name, action in actions.items() if action == "remove"]
    hashed = [name for name, action in actions.items() if action == "hash"]
    frame = batch.frame
    for name in hashed:
        if name not in frame.columns:
            raise ConnectorError(
                TransferErrorCode.SCHEMA_DRIFT,
                "A guarded source column changed during the pre-write scan.",
                retryable=False,
            )
        values: list[str | None] = []
        for value in frame.get_column(name).to_list():
            if value is None:
                values.append(None)
                continue
            encoded = (
                value if isinstance(value, bytes) else str(value).encode("utf-8", errors="replace")
            )
            digest = hmac.new(
                hmac_key,
                name.encode("utf-8") + b"\x00" + encoded,
                hashlib.sha256,
            ).hexdigest()
            values.append(digest)
        frame = frame.with_columns(pl.Series(name=name, values=values, dtype=pl.String))
    if removed:
        frame = frame.drop(removed)
    return TransferBatch(
        frame=frame,
        row_count=batch.row_count,
        byte_count=int(frame.estimated_size()),
        sequence=batch.sequence,
    )


def _destination_schema_projection(
    destination_schema_after: ObjectSchema | None,
    source_schema: ObjectSchema,
) -> tuple[ObjectSchema, bool, str]:
    """Choose the persisted destination schema and accurately label its provenance."""

    selected = destination_schema_after or source_schema
    available = bool(selected.columns)
    if not available:
        provenance = "unavailable"
    elif destination_schema_after is not None:
        provenance = "captured"
    else:
        provenance = "local_manifest"
    return selected, available, provenance


def _inspect_destination_schema(destination, credentials, locator) -> ObjectSchema | None:
    if (
        not isinstance(destination, DestinationSchemaInspector)
        or not destination.capabilities.schema_inspection
    ):
        return None
    try:
        inspected = destination.inspect_object(credentials, locator)
    except ConnectorError:
        return None
    return inspected if inspected.columns else None


def _demo_stage_pause(settings: Settings, *, sleeper: Sleeper = system_sleep) -> None:
    """Keep local demo stages visible without slowing tests or real transfers."""

    if settings.is_demo_mode and settings.app_env != "test":
        sleeper(0.7)


def _abort_quietly(destination, session) -> AbortResult:
    try:
        result = destination.abort(session)
        if result == AbortResult.ROLLED_BACK:
            return AbortResult.ROLLED_BACK
        # Cleanup is safe only when the connector explicitly confirms the
        # rollback.  None, False, and unknown connector values are all
        # treated as unresolved so callers cannot offer an unsafe retry.
        return AbortResult.UNCERTAIN
    except TRANSFER_FAILURES as exc:
        exception_type = type(exc).__name__
        log.warning(
            "Destination cleanup failed (%s)",
            exception_type,
            extra={"exception_type": exception_type},
        )
        return AbortResult.UNCERTAIN


def _refresh_published_destination_cache(
    db: Session, run: PipelineRun, snapshot: DefinitionSnapshot
) -> None:
    if not isinstance(snapshot.destination, (FoundryUploadLocator, DatabricksTableLocator)):
        return
    try:
        if isinstance(snapshot.destination, DatabricksTableLocator):
            invalidate_published_databricks_table_cache(
                db, user_id=run.user_id, locator=snapshot.destination
            )
        else:
            invalidate_published_foundry_file_cache(
                db,
                user_id=run.user_id,
                provider=snapshot.destination_provider,
                dataset_rid=snapshot.destination.dataset_rid,
                branch=snapshot.destination.branch,
                file_name=snapshot.destination.file_name,
            )
    except Exception as exc:
        # Publication and the run result were already persisted. A cache
        # failure must not change the transfer outcome or require review.
        try:
            db.rollback()
        except Exception as rollback_exc:
            log.warning(
                "Destination catalog cache rollback failed (%s)", type(rollback_exc).__name__
            )
        log.warning("Destination catalog cache refresh failed (%s)", type(exc).__name__)


def _cancel_after_abort(db, run: PipelineRun, *, lease_token: str, destination, session) -> None:
    aborted = _abort_quietly(destination, session)
    if aborted == AbortResult.UNCERTAIN:
        impact = DataImpact.UNCERTAIN
    elif run.loaded_rows:
        impact = DataImpact.ROLLED_BACK
    else:
        impact = DataImpact.UNCHANGED
    pipeline_runs.cancel_claimed_run(
        db,
        run,
        lease_token=lease_token,
        data_impact=impact,
    )


def _validate_upsert_policy(
    destination,
    credentials,
    snapshot: DefinitionSnapshot,
    source_schema: ObjectSchema,
    destination_schema: ObjectSchema | None,
) -> ObjectSchema | None:
    policy = snapshot.write_policy
    if not isinstance(policy, PostgresUpsertPolicy):
        return destination_schema
    if destination_schema is None and (
        not isinstance(destination, DestinationSchemaInspector)
        or not destination.capabilities.schema_inspection
    ):
        raise ConnectorError(
            TransferErrorCode.SCHEMA_DRIFT,
            "Destination schema inspection is required for PostgreSQL upsert.",
            retryable=False,
        )
    inspected = destination_schema or destination.inspect_object(credentials, snapshot.destination)
    conflict_columns = tuple(policy.conflict_columns)
    eligible = {tuple(inspected.primary_key), *map(tuple, inspected.unique_constraints)}
    eligible.discard(())
    if conflict_columns not in eligible:
        raise ConnectorError(
            TransferErrorCode.SCHEMA_DRIFT,
            "The saved upsert key is no longer a primary or unique destination constraint.",
            retryable=False,
        )
    source_columns = {column.name for column in source_schema.columns}
    if not set(conflict_columns).issubset(source_columns):
        raise ConnectorError(
            TransferErrorCode.SCHEMA_DRIFT,
            "The source does not contain every column required by the destination upsert key.",
            retryable=False,
        )
    return inspected


def execute_transfer(
    db: Session,
    *,
    run: PipelineRun,
    lease_token: str,
    snapshot: DefinitionSnapshot,
    source_credentials: dict[str, str],
    destination_credentials: dict[str, str],
    settings: Settings,
    cancel_requested: CancelCheck,
    lease_lost: CancelCheck = lambda: False,
    # Resolvers are typed ports and are also validated at runtime before the
    # transfer starts so dynamic composition cannot bypass role capabilities.
    source_resolver: Callable[[str], SourceReader] | None = None,
    destination_resolver: Callable[[str], DestinationWriter] | None = None,
    route_policy: Callable[[str, str], bool] | None = None,
    writer_policy: Callable[[str], bool] | None = None,
    diagnostic_limits: Mapping[str, int] | None = None,
    diagnostic_authorization_check: Callable[[], None] | None = None,
    diagnostic_create_only: bool = False,
    diagnostic_matrix_fence=None,
    clock: Clock = system_clock,
    sleeper: Sleeper = system_sleep,
) -> None:
    if diagnostic_limits is not None:
        max_rows = diagnostic_limits.get("rows")
        max_bytes = diagnostic_limits.get("bytes")
        if (
            type(max_rows) is not int
            or type(max_bytes) is not int
            or not 1 <= max_rows <= 10_000
            or not 1 <= max_bytes <= 20_971_520
        ):
            raise ConnectorError(
                TransferErrorCode.PERMISSION_DENIED,
                "The accepted diagnostic transfer limits are invalid.",
                retryable=False,
            )
    else:
        max_rows = max_bytes = None
    is_route_allowed = route_policy or route_allowed
    is_writer_enabled = writer_policy or (
        lambda provider: writer_enabled(provider, settings=settings)
    )
    if not is_route_allowed(snapshot.source_provider, snapshot.destination_provider):
        raise ConnectorError(
            TransferErrorCode.PERMISSION_DENIED,
            "This source and destination route is not approved for execution.",
            retryable=False,
        )
    source = _require_role(
        (
            source_resolver(snapshot.source_provider)
            if source_resolver is not None
            else source_reader_for(snapshot.source_provider)
        ),
        SourceReader,
        "source extraction",
        "source",
    )
    destination = _require_role(
        (
            destination_resolver(snapshot.destination_provider)
            if destination_resolver is not None
            else destination_writer_for(snapshot.destination_provider)
        ),
        DestinationWriter,
        "destination writes",
        "destination",
    )
    # The resolved policy is authoritative in every mode.  The default policy
    # already accounts for demo capabilities, while injected policies must not
    # be bypassed by the executor.
    if not is_writer_enabled(snapshot.destination_provider):
        raise ConnectorError(
            TransferErrorCode.PERMISSION_DENIED,
            "This destination writer is not enabled.",
            retryable=False,
        )
    if lease_lost():
        raise RunConflictError("This worker no longer holds the run lease.")
    if cancel_requested():
        pipeline_runs.cancel_claimed_run(db, run, lease_token=lease_token)
        return

    pipeline_runs.heartbeat(
        db, run, lease_token=lease_token, lease_seconds=settings.pipeline_lease_seconds
    )
    _demo_stage_pause(settings, sleeper=sleeper)
    source.test_connection(source_credentials)
    destination.test_connection(destination_credentials)
    destination_rows_before = _destination_row_count(
        destination, destination_credentials, snapshot.destination
    )
    destination_schema_before = _inspect_destination_schema(
        destination, destination_credentials, snapshot.destination
    )
    source_schema = source.inspect_object(source_credentials, snapshot.source)
    if isinstance(snapshot.source, DatabricksTableLocator):
        if (
            not snapshot.source.object_id
            or not snapshot.source.schema_fingerprint
            or not snapshot.source.sensitivity_fingerprint
            or not isinstance(source_schema.locator, DatabricksTableLocator)
            or source_schema.locator.object_id != snapshot.source.object_id
            or source_schema.schema_fingerprint != snapshot.source.schema_fingerprint
            or source_schema.sensitivity_fingerprint != snapshot.source.sensitivity_fingerprint
        ):
            raise ConnectorError(
                TransferErrorCode.SCHEMA_DRIFT,
                "The Databricks source identity, schema, or sensitivity policy changed after review. Select the source and review its actions again.",
                retryable=False,
            )
        expected_review_key = databricks_guardrail_source_key(snapshot.source, owner_id=run.user_id)
        if any(
            action.detector == "foundry_metadata" or action.source_key != expected_review_key
            for action in snapshot.guardrail_actions
        ):
            raise ConnectorError(
                TransferErrorCode.SCHEMA_DRIFT,
                "A saved sensitive-data action is bound to an older Databricks review. Review the source actions again.",
                retryable=False,
            )
    if isinstance(snapshot.source, DatabricksTableLocator) and (
        source_schema.metadata_coverage != "verified"
        or not source_schema.schema_fingerprint
        or not source_schema.sensitivity_fingerprint
    ):
        raise ConnectorError(
            TransferErrorCode.METADATA_INCOMPLETE,
            "Databricks schema and sensitivity metadata coverage is incomplete.",
            retryable=False,
        )
    if lease_lost():
        raise RunConflictError("This worker no longer holds the run lease.")
    if cancel_requested():
        pipeline_runs.cancel_claimed_run(db, run, lease_token=lease_token)
        return
    if source_schema.sensitivity_markers:
        is_databricks = isinstance(snapshot.source, DatabricksTableLocator)
        table_identity = (
            f"{snapshot.source.catalog}.{snapshot.source.schema_name}.{snapshot.source.table}"
            if isinstance(snapshot.source, DatabricksTableLocator)
            else getattr(snapshot.source, "dataset_rid", "")
        )
        table_finding = {
            "detector": "databricks_metadata" if is_databricks else "foundry_metadata",
            "source": "Databricks metadata" if is_databricks else "Foundry metadata",
            "column": "Table-level sensitivity",
            "count": None,
            "action": None,
            "outcome": "blocked",
            "table_level": True,
            "table": table_identity or "Selected source table",
        }
        guardrail = _guardrail_document(
            [table_finding],
            actions=[],
            outcome="blocked",
            scan_complete=False,
            scanned_rows=0,
            scanned_bytes=0,
            blocked_reason="Table-level sensitivity requires a different approved source.",
        )
        pipeline_runs.block_run(
            db,
            run,
            lease_token=lease_token,
            summary=(
                "Sensitive-data guardrails blocked the run before destination writes because "
                f"source table {table_finding['table']} has a table-level sensitivity marking."
            ),
            guardrail=guardrail,
        )
        return
    pipeline_runs.transition(
        db,
        run,
        "extracting",
        lease_token=lease_token,
        message="Source and destination connections validated.",
    )
    _demo_stage_pause(settings, sleeper=sleeper)

    started = clock()
    schema = source_transfer_schema(source_schema)
    source_schema_columns: tuple[str, ...] = ()
    scanned_rows = 0
    scanned_bytes = 0
    metadata_findings = _metadata_guardrail_findings(source_schema)
    metadata_sensitive_columns = {
        str(finding["column"]) for finding in metadata_findings if finding.get("column")
    }
    ssn_scan = SsnScan(
        guardrail_review_hmac_key(settings, run.user_id),
        ignored_columns=metadata_sensitive_columns,
    )
    spool = _EncryptedBatchSpool(
        run_id=run.id,
        maximum_bytes=settings.pipeline_max_spool_bytes,
        directory=settings.pipeline_spool_root,
    )
    source_iterator = None
    session = None
    destination_committed = False
    try:
        if diagnostic_authorization_check is not None:
            diagnostic_authorization_check()
        pipeline_runs.append_event(
            db,
            run,
            "Scanning the complete source before destination staging.",
            stage="guardrails",
        )
        db.commit()
        source_iterator = iter(
            source.extract(
                source_credentials,
                snapshot.source,
                batch_rows=min(settings.pipeline_batch_rows, max_rows + 1)
                if max_rows is not None
                else settings.pipeline_batch_rows,
                batch_bytes=min(settings.pipeline_batch_target_bytes, max_bytes)
                if max_bytes is not None
                else settings.pipeline_batch_target_bytes,
            )
        )
        last_heartbeat = started
        for extracted_batch in source_iterator:
            if lease_lost():
                raise RunConflictError("This worker no longer holds the run lease.")
            if cancel_requested():
                pipeline_runs.cancel_claimed_run(db, run, lease_token=lease_token)
                return
            if (clock() - started).total_seconds() > settings.pipeline_max_run_seconds:
                raise ConnectorError(
                    TransferErrorCode.RUN_TIMEOUT, "The run exceeded its time limit."
                )
            scanned_rows += int(extracted_batch.row_count)
            scanned_bytes += int(extracted_batch.byte_count)
            if (max_rows is not None and scanned_rows > max_rows) or (
                max_bytes is not None and scanned_bytes > max_bytes
            ):
                raise ConnectorError(
                    TransferErrorCode.SOURCE_LIMIT_EXCEEDED,
                    "The diagnostic fixture exceeded its approved row or byte limit.",
                    retryable=False,
                )
            if scanned_bytes > settings.pipeline_max_source_bytes:
                raise ConnectorError(
                    TransferErrorCode.SOURCE_LIMIT_EXCEEDED,
                    "The source exceeded the configured size limit.",
                )
            if not schema.columns:
                schema = ObjectSchema(
                    locator=snapshot.source,
                    columns=tuple(
                        ColumnSchema(name=str(name), data_type=str(dtype), nullable=True)
                        for name, dtype in extracted_batch.frame.schema.items()
                    ),
                    primary_key=source_schema.primary_key,
                    unique_constraints=source_schema.unique_constraints,
                    estimated_rows=source_schema.estimated_rows,
                    sensitivity_markers=source_schema.sensitivity_markers,
                    column_sensitivity_markers=source_schema.column_sensitivity_markers,
                    metadata_coverage=source_schema.metadata_coverage,
                    schema_fingerprint=source_schema.schema_fingerprint,
                    sensitivity_fingerprint=source_schema.sensitivity_fingerprint,
                )
            expected = tuple(column.name for column in schema.columns)
            actual = tuple(str(name) for name in extracted_batch.frame.columns)
            if set(actual) != set(expected) or len(actual) != len(expected):
                raise ConnectorError(
                    TransferErrorCode.SCHEMA_DRIFT,
                    "The source schema changed during extraction.",
                    retryable=False,
                )
            schema_types = {
                column.name: _normalized_source_type(column.data_type) for column in schema.columns
            }
            batch_types = {
                str(name): _normalized_source_type(dtype)
                for name, dtype in extracted_batch.frame.schema.items()
            }
            if any(schema_types[name] != batch_types[name] for name in expected):
                raise ConnectorError(
                    TransferErrorCode.SCHEMA_DRIFT,
                    "The source schema changed during extraction.",
                    retryable=False,
                )
            if actual != expected:
                extracted_batch = TransferBatch(
                    frame=extracted_batch.frame.select(list(expected)),
                    row_count=extracted_batch.row_count,
                    byte_count=extracted_batch.byte_count,
                    sequence=extracted_batch.sequence,
                )
            source_schema_columns = expected
            ssn_scan.add(extracted_batch.frame)
            spool.append(extracted_batch)
            if (clock() - last_heartbeat).total_seconds() >= min(
                10, settings.pipeline_lease_seconds / 3
            ):
                pipeline_runs.heartbeat(
                    db,
                    run,
                    lease_token=lease_token,
                    lease_seconds=settings.pipeline_lease_seconds,
                )
                last_heartbeat = clock()

        close_source = getattr(source_iterator, "close", None)
        if close_source is not None:
            close_source()
        source_iterator = None
        if lease_lost():
            raise RunConflictError("This worker no longer holds the run lease.")
        if cancel_requested():
            pipeline_runs.cancel_claimed_run(db, run, lease_token=lease_token)
            return

        if isinstance(snapshot.source, DatabricksTableLocator):
            refreshed_schema = source.inspect_object(source_credentials, snapshot.source)
            if (
                not isinstance(refreshed_schema.locator, DatabricksTableLocator)
                or not isinstance(source_schema.locator, DatabricksTableLocator)
                or refreshed_schema.locator.object_id != source_schema.locator.object_id
                or refreshed_schema.schema_fingerprint != source_schema.schema_fingerprint
                or refreshed_schema.sensitivity_fingerprint != source_schema.sensitivity_fingerprint
            ):
                raise ConnectorError(
                    TransferErrorCode.SCHEMA_DRIFT,
                    "Databricks source identity, schema, or sensitivity policy changed during the scan. Review the route before retrying.",
                    retryable=False,
                )
        if isinstance(snapshot.source, PostgresTableLocator):
            refreshed_schema = source.inspect_object(source_credentials, snapshot.source)
            initial_columns = tuple(
                (column.name, column.data_type, column.nullable) for column in source_schema.columns
            )
            refreshed_columns = tuple(
                (column.name, column.data_type, column.nullable)
                for column in refreshed_schema.columns
            )
            if (
                initial_columns != refreshed_columns
                or source_schema.native_column_types != refreshed_schema.native_column_types
                or source_schema.primary_key != refreshed_schema.primary_key
                or source_schema.unique_constraints != refreshed_schema.unique_constraints
            ):
                raise ConnectorError(
                    TransferErrorCode.SCHEMA_DRIFT,
                    "PostgreSQL source schema changed during the scan. Review the route before retrying.",
                    retryable=False,
                )

        findings = [*metadata_findings, *ssn_scan.findings()]
        finding_keys = {
            (str(finding.get("detector") or ""), str(finding.get("column") or ""))
            for finding in findings
        }
        available_source_columns = {column.name for column in schema.columns}
        for action in snapshot.guardrail_actions:
            key = (action.detector, action.column)
            if action.column in available_source_columns and key not in finding_keys:
                findings.append(
                    {
                        "detector": action.detector,
                        "source": "Saved decision",
                        "column": action.column,
                        "count": None,
                    }
                )
                finding_keys.add(key)
        effective_actions, resolved_findings = _effective_actions(
            findings, snapshot.guardrail_actions
        )
        unresolved = any(finding.get("action") is None for finding in resolved_findings)
        policy = snapshot.write_policy
        if isinstance(policy, PostgresUpsertPolicy):
            protected_keys = set(policy.conflict_columns)
        elif isinstance(policy, (PostgresAppendPolicy, PostgresReplacePolicy)):
            protected_keys = set(policy.primary_key_columns)
        else:
            protected_keys = set()
        if destination_schema_before is not None:
            protected_keys.update(destination_schema_before.primary_key)
            protected_keys.update(
                name
                for constraint in destination_schema_before.unique_constraints
                for name in constraint
            )
        removed_columns = tuple(
            sorted(name for name, action in effective_actions.items() if action == "remove")
        )
        hashed_columns = tuple(
            sorted(name for name, action in effective_actions.items() if action == "hash")
        )
        blocked_reason = ""
        missing_guarded_columns = set(effective_actions).difference(
            column.name for column in schema.columns
        )
        if missing_guarded_columns:
            blocked_reason = "A marked source column is missing from the extracted schema."
            for finding in resolved_findings:
                if finding.get("column") in missing_guarded_columns:
                    finding["outcome"] = "blocked"
        elif removed_columns and protected_keys.intersection(removed_columns):
            blocked_reason = "A required destination key cannot be removed."
            for finding in resolved_findings:
                if finding.get("column") in protected_keys.intersection(removed_columns):
                    finding["outcome"] = "blocked"
        elif schema.columns and len(removed_columns) >= len(schema.columns):
            blocked_reason = "Sensitive-data actions would remove every source column."
            for finding in resolved_findings:
                if finding.get("column") in removed_columns:
                    finding["outcome"] = "blocked"
        if unresolved and not blocked_reason:
            blocked_reason = "One or more findings still need an action."
        applied_actions = [
            action
            for action in snapshot.guardrail_actions
            if (action.detector, action.column)
            in {
                (str(finding.get("detector") or ""), str(finding.get("column") or ""))
                for finding in resolved_findings
                if finding.get("action")
            }
        ]
        # Persist the selected decision as pending until destination commit.
        # A later preparation, cast, cancellation, or publication failure must
        # not claim that a transform was applied to a completed transfer.
        for finding in resolved_findings:
            if finding.get("action") and finding.get("outcome") != "blocked":
                finding["outcome"] = "selected"
        guardrail = _guardrail_document(
            resolved_findings,
            actions=applied_actions,
            outcome=("blocked" if blocked_reason else "pending" if applied_actions else "clear"),
            scan_complete=True,
            scanned_rows=scanned_rows,
            scanned_bytes=scanned_bytes,
            removed_columns=removed_columns,
            hashed_columns=hashed_columns,
            blocked_reason=blocked_reason,
        )
        if blocked_reason:
            if unresolved and blocked_reason == "One or more findings still need an action.":
                summary = (
                    "Sensitive-data guardrails blocked the run before destination writes. "
                    "Review the flagged source columns and choose an action for each."
                )
                changed = [
                    str(finding["column"])
                    for finding in resolved_findings
                    if finding.get("review_changed")
                ]
                if changed:
                    summary += (
                        " Matched values changed since these columns were kept as not sensitive: "
                        f"{', '.join(changed)}."
                    )
            elif "destination key" in blocked_reason:
                summary = (
                    "Sensitive-data guardrails blocked the run before destination writes because "
                    "a required destination key cannot be removed."
                )
            elif "missing from the extracted schema" in blocked_reason:
                summary = (
                    "Sensitive-data guardrails blocked the run before destination writes because "
                    "a flagged source column was not present in the extracted schema."
                )
            else:
                summary = (
                    "Sensitive-data guardrails blocked the run before destination writes because "
                    "the selected actions would remove every source column."
                )
            pipeline_runs.block_run(
                db,
                run,
                lease_token=lease_token,
                summary=summary,
                guardrail=guardrail,
            )
            return

        extracted_schema = schema
        # Run evidence keeps the provider's own types, not their transfer form.
        source_manifest_schema = source_schema if source_schema.columns else schema
        original_schema = apply_column_type_overrides_to_schema(
            schema, snapshot.write_policy.column_type_overrides
        )
        schema = _transform_schema_for_guardrails(original_schema, effective_actions)
        pipeline_runs.record_guardrail_review(
            db,
            run,
            lease_token=lease_token,
            guardrail=guardrail,
        )

        destination_schema_before = _validate_upsert_policy(
            destination,
            destination_credentials,
            snapshot,
            schema,
            destination_schema_before,
        )

        if lease_lost():
            raise RunConflictError("This worker no longer holds the run lease.")
        if cancel_requested():
            pipeline_runs.cancel_claimed_run(db, run, lease_token=lease_token)
            return
        if diagnostic_authorization_check is not None:
            diagnostic_authorization_check()

        if diagnostic_matrix_fence is not None:
            from app.services.diagnostic_matrix_verification import verify_input

            verify_input(extracted_schema, spool.batches(), diagnostic_matrix_fence)
            if diagnostic_authorization_check is not None:
                diagnostic_authorization_check()

        pipeline_runs.transition(
            db,
            run,
            "loading",
            lease_token=lease_token,
            message="Starting destination load.",
        )
        _demo_stage_pause(settings, sleeper=sleeper)
        if diagnostic_matrix_fence is not None:
            from dataclasses import replace

            if lease_lost():
                raise RunConflictError("This worker no longer holds the run lease.")
            if cancel_requested():
                pipeline_runs.cancel_claimed_run(db, run, lease_token=lease_token)
                return
            if diagnostic_authorization_check is not None:
                diagnostic_authorization_check()
            diagnostic_matrix_fence = replace(
                diagnostic_matrix_fence, authorization_check=diagnostic_authorization_check
            )
            matrix_prepare = getattr(destination, "prepare_matrix_destination", None)
            if not callable(matrix_prepare):
                raise ConnectorError(
                    TransferErrorCode.PERMISSION_DENIED,
                    "The provider's guarded diagnostic writer is unavailable.",
                    retryable=False,
                )
            prepared_session = matrix_prepare(
                destination_credentials,
                snapshot.destination,
                schema,
                snapshot.write_policy,
                run_id=run.id,
                fence=diagnostic_matrix_fence,
            )
        else:
            prepare = destination.prepare_destination
            if diagnostic_create_only:
                prepare = getattr(destination, "prepare_diagnostic_destination", None)
                if not callable(prepare):
                    raise ConnectorError(
                        TransferErrorCode.PERMISSION_DENIED,
                        "The diagnostic create-only writer is unavailable.",
                        retryable=False,
                    )
            prepared_session = prepare(
                destination_credentials,
                snapshot.destination,
                schema,
                snapshot.write_policy,
                run_id=run.id,
            )
        if not isinstance(prepared_session, LoadSession):
            raise ConnectorError(
                TransferErrorCode.INTERNAL_ERROR, "The destination session is invalid."
            )
        session = prepared_session
        loaded_bytes = 0
        extracted_rows = 0
        extracted_bytes = 0
        hmac_key = _guardrail_hmac_key(settings, run, snapshot) if hashed_columns else b""
        for batch in spool.batches():
            if lease_lost():
                raise RunConflictError("This worker no longer holds the run lease.")
            if cancel_requested():
                _cancel_after_abort(
                    db, run, lease_token=lease_token, destination=destination, session=session
                )
                return
            if diagnostic_authorization_check is not None:
                diagnostic_authorization_check()
            if (clock() - started).total_seconds() > settings.pipeline_max_run_seconds:
                raise ConnectorError(
                    TransferErrorCode.RUN_TIMEOUT, "The run exceeded its time limit."
                )
            extracted_rows += batch.row_count
            extracted_bytes += batch.byte_count
            expected_columns = source_schema_columns
            actual_columns = tuple(str(name) for name in batch.frame.columns)
            if set(actual_columns) != set(expected_columns):
                raise ConnectorError(
                    TransferErrorCode.SCHEMA_DRIFT,
                    "The source schema changed during extraction.",
                    retryable=False,
                )
            if actual_columns != expected_columns:
                batch = TransferBatch(
                    frame=batch.frame.select(list(expected_columns)),
                    row_count=batch.row_count,
                    byte_count=batch.byte_count,
                    sequence=batch.sequence,
                )
            source_batch_bytes = batch.byte_count
            batch = cast_batch_columns(batch, snapshot.write_policy.column_type_overrides)
            batch = _transform_batch_for_guardrails(
                batch,
                effective_actions,
                hmac_key=hmac_key,
            )
            pipeline_runs.add_counters(
                db,
                run,
                lease_token=lease_token,
                source_rows=batch.row_count,
                source_bytes=source_batch_bytes,
            )
            pipeline_runs.append_event(
                db,
                run,
                f"Extracted batch {batch.sequence}: {batch.row_count} rows.",
                stage="inspect",
            )
            # Release the application-database write lock before remote I/O so
            # the independent lease keeper can renew the run during a slow
            # destination write.
            db.commit()
            result = destination.write_batch(session, batch)
            loaded_bytes += result.bytes_acknowledged
            pipeline_runs.add_counters(
                db,
                run,
                lease_token=lease_token,
                loaded_rows=result.rows_acknowledged,
                loaded_bytes=result.bytes_acknowledged,
            )
            pipeline_runs.append_event(
                db,
                run,
                f"Loaded batch {batch.sequence}: {result.rows_acknowledged} rows.",
                stage="transfer",
            )
            db.commit()
            _demo_stage_pause(settings, sleeper=sleeper)
        if lease_lost():
            raise RunConflictError("This worker no longer holds the run lease.")
        if cancel_requested():
            _cancel_after_abort(
                db, run, lease_token=lease_token, destination=destination, session=session
            )
            return
        pipeline_runs.transition(
            db,
            run,
            "verifying",
            lease_token=lease_token,
            message="Finalizing destination write.",
        )
        _demo_stage_pause(settings, sleeper=sleeper)
        if lease_lost():
            raise RunConflictError("This worker no longer holds the run lease.")
        if cancel_requested():
            _cancel_after_abort(
                db, run, lease_token=lease_token, destination=destination, session=session
            )
            return
        if diagnostic_authorization_check is not None:
            diagnostic_authorization_check()
        manifest = destination.finalize(session)
        destination_committed = True
        destination_rows_after = _destination_row_count(
            destination, destination_credentials, snapshot.destination
        )
        destination_schema_after = _inspect_destination_schema(
            destination, destination_credentials, snapshot.destination
        )
        (
            persisted_destination_schema,
            destination_schema_available,
            destination_schema_provenance,
        ) = _destination_schema_projection(destination_schema_after, schema)
        verification_level, reconciliation_error, verification_facts = _reconcile_write_result(
            snapshot,
            source_rows=extracted_rows,
            manifest=manifest,
            destination_rows_before=destination_rows_before,
            destination_rows_after=destination_rows_after,
            destination=destination,
        )
        verification = {
            **verification_facts,
            "source_bytes": extracted_bytes,
            "loaded_bytes": manifest.bytes or loaded_bytes,
            "verification_level": verification_level,
        }
        if reconciliation_error:
            pipeline_runs.fail_run(
                db,
                run,
                lease_token=lease_token,
                code=TransferErrorCode.VERIFICATION_FAILED,
                summary=reconciliation_error,
                needs_reconciliation=True,
                verification_facts=verification,
            )
            _refresh_published_destination_cache(db, run, snapshot)
            return
        pipeline_runs.complete_run(
            db,
            run,
            lease_token=lease_token,
            source_manifest={
                "rows": extracted_rows,
                "bytes": extracted_bytes,
                "schema": _schema_manifest(source_manifest_schema),
                "metadata": manifest_metadata(
                    rows=extracted_rows,
                    schema_available=bool(source_manifest_schema.columns),
                    row_provenance="exact",
                    schema_provenance=(
                        "captured" if source_manifest_schema.columns else "unavailable"
                    ),
                ),
            },
            destination_manifest={
                "rows": manifest.rows,
                "bytes": manifest.bytes,
                "checksum": manifest.checksum,
                "remote_id": manifest.remote_id,
                "details": dict(manifest.details),
                "schema": _schema_manifest(persisted_destination_schema),
                "schema_before": (
                    _schema_manifest(destination_schema_before)
                    if destination_schema_before is not None
                    else None
                ),
                "metadata": manifest_metadata(
                    rows=manifest.rows,
                    schema_available=destination_schema_available,
                    row_provenance=(
                        "exact" if destination_rows_after is not None else "local_manifest"
                    ),
                    schema_provenance=destination_schema_provenance,
                ),
            },
            verification=verification,
            completion_impact=(
                DataImpact.UNCHANGED
                if isinstance(snapshot.write_policy, PostgresUpsertPolicy)
                and manifest.rows == 0
                and not removed_columns
                else None
            ),
            guardrail={
                **guardrail,
                "outcome": "applied" if effective_actions else "clear",
                "execution_outcome": "completed" if effective_actions else "not_applicable",
                "destination_outcome": "committed",
                "findings": [
                    {
                        **finding,
                        "outcome": (
                            "kept"
                            if finding.get("action") == "keep"
                            else "applied"
                            if finding.get("action")
                            else finding.get("outcome")
                        ),
                    }
                    for finding in resolved_findings
                ],
            },
        )
        _refresh_published_destination_cache(db, run, snapshot)
    except TRANSFER_FAILURES as exc:
        abort_result = None
        if session is not None:
            abort_result = _abort_quietly(destination, session)
        if destination_committed:
            raise ConnectorError(
                TransferErrorCode.PUBLISH_UNCERTAIN,
                "The destination committed, but final run-state persistence was not confirmed.",
                retryable=False,
            ) from exc
        if isinstance(exc, ConnectorError) and exc.code == TransferErrorCode.PUBLISH_UNCERTAIN:
            exc.data_impact = DataImpact.UNCERTAIN
            raise
        if abort_result == AbortResult.UNCERTAIN and not isinstance(exc, RunConflictError):
            raise ConnectorError(
                TransferErrorCode.PUBLISH_UNCERTAIN,
                "Destination cleanup could not be confirmed after the transfer failed.",
                retryable=False,
            ) from exc
        if abort_result == AbortResult.ROLLED_BACK and not isinstance(exc, RunConflictError):
            if isinstance(exc, ConnectorError):
                exc.data_impact = DataImpact.ROLLED_BACK
            else:
                raise ConnectorError(
                    TransferErrorCode.INTERNAL_ERROR,
                    "The transfer failed after the destination changes were rolled back.",
                    retryable=False,
                    data_impact=DataImpact.ROLLED_BACK,
                ) from exc
        raise
    finally:
        close = getattr(source_iterator, "close", None)
        if close is not None:
            close()
        spool.close()
