"""Shared read-only checks used before normal and diagnostic pipeline dispatch."""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy.orm import Session

from app.application.catalogs import CatalogAccess
from app.connectors.base import ColumnSchema, ObjectSchema
from app.connectors.csv_source import profiled_polars_type
from app.connectors.errors import ConnectorError, TransferErrorCode
from app.connectors.locators import (
    CsvUploadLocator,
    DefinitionSnapshot,
    FoundryDatasetFilesLocator,
    FoundryUploadLocator,
    Locator,
    PostgresTableLocator,
)
from app.domain.pipelines.guardrails import GuardrailAction
from app.models import PipelineUpload
from app.services.column_casting import (
    apply_column_type_overrides_to_schema,
    source_transfer_schema,
)
from app.services.guardrail_schema import project_schema_for_guardrails


class PipelineReadinessError(Exception):
    """Safe, field-targeted failure from the blocking read-only preflight."""

    def __init__(self, reason_code: str, field_errors: dict[str, str]) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code
        self.field_errors = field_errors


def csv_source_schema_before_run(
    db: Session, *, upload_id: str | None, source: Locator, user_id: str
) -> ObjectSchema:
    """Build the current, trusted CSV schema for the blocking pre-enqueue check."""

    if not isinstance(source, CsvUploadLocator):
        raise PipelineReadinessError(
            "source_unavailable", {"Source": "Review the saved CSV source selection."}
        )
    from app.services.csv_uploads import inspection_from_upload

    upload = db.get(PipelineUpload, upload_id or source.upload_id)
    if (
        upload is None
        or upload.user_id != user_id
        or (upload.storage_key or "").startswith("diagnostic-smoke:")
    ):
        raise PipelineReadinessError(
            "source_unavailable", {"Source": "Upload and inspect the CSV file again."}
        )
    if upload.checksum_sha256 != source.checksum_sha256:
        raise PipelineReadinessError(
            "source_unavailable", {"Source": "Upload and inspect the CSV file again."}
        )
    try:
        inspection = inspection_from_upload(upload)
    except ValueError as exc:
        raise PipelineReadinessError(
            "source_unavailable", {"Source": "Upload and inspect the CSV file again."}
        ) from exc
    if not inspection.columns:
        raise PipelineReadinessError(
            "source_unavailable", {"Source": "Choose a CSV with a valid inspected header."}
        )
    try:
        columns = tuple(
            ColumnSchema(
                name=column.name,
                data_type=str(profiled_polars_type(column)),
                nullable=True,
            )
            for column in inspection.columns
        )
    except ConnectorError as exc:
        raise PipelineReadinessError(
            "unsupported_conversion",
            {"CSV columns": "Choose source types within the supported precision and type limits."},
        ) from exc
    return ObjectSchema(
        locator=source,
        columns=columns,
    )


def readiness_target_label(provider: str, role: str, locator: object) -> str:
    provider_label = {
        "postgres": "PostgreSQL",
        "mss": "Foundry MSS",
        "mcscop": "Foundry MCS-COP",
        "csv": "CSV",
    }.get(provider.casefold(), provider)
    if isinstance(locator, PostgresTableLocator):
        return f"{provider_label} {role} {locator.schema_name}.{locator.table}"
    if isinstance(locator, FoundryUploadLocator):
        return f"{provider_label} {role} {locator.dataset_rid} · {locator.file_name}"
    if isinstance(locator, FoundryDatasetFilesLocator):
        selected_file = (
            locator.file_paths[0]
            if isinstance(locator.file_paths, list) and len(locator.file_paths) == 1
            else "selected files"
        )
        return f"{provider_label} {role} {locator.dataset_rid} · {selected_file}"
    if isinstance(locator, CsvUploadLocator):
        return "CSV source upload"
    return f"{provider_label} {role}"


def project_guardrail_schema(
    source_schema: ObjectSchema, actions: Sequence[GuardrailAction]
) -> ObjectSchema:
    """Use saved guardrail decisions when checking the destination write schema."""

    by_column: dict[str, str] = {}
    for action in actions:
        if action.action != "keep" and any(
            column.name == action.column for column in source_schema.columns
        ):
            if action.action == "remove" or by_column.get(action.column) != "remove":
                by_column[action.column] = action.action
    return project_schema_for_guardrails(source_schema, by_column)


def read_only_pipeline_preflight(
    catalog: CatalogAccess,
    snapshot: DefinitionSnapshot,
    csv_source_schema: ObjectSchema | None = None,
) -> None:
    """Check current source and destination readiness without performing writes."""

    try:
        source_preflight = getattr(catalog, "preflight_source", None)
        if csv_source_schema is not None:
            source_schema = csv_source_schema
        elif callable(source_preflight):
            raw_source_schema: object = source_preflight(snapshot.source_provider, snapshot.source)
            if not isinstance(raw_source_schema, ObjectSchema):
                raise ConnectorError(
                    TransferErrorCode.SCHEMA_DRIFT,
                    "The source connector returned invalid schema metadata.",
                    retryable=False,
                )
            source_schema = raw_source_schema
        else:
            source_schema = catalog.inspect_object(snapshot.source_provider, snapshot.source)
        if not source_schema.columns and snapshot.source_provider.casefold() not in {
            "mss",
            "mcscop",
        }:
            raise ConnectorError(
                TransferErrorCode.SOURCE_NOT_FOUND,
                "The selected source has no current schema.",
                retryable=False,
            )
        source_schema = source_transfer_schema(source_schema)
        source_schema = apply_column_type_overrides_to_schema(
            source_schema, snapshot.write_policy.column_type_overrides
        )
    except Exception as exc:
        if isinstance(exc, ConnectorError) and exc.code == TransferErrorCode.PERMISSION_DENIED:
            reason_code = "source_permission_denied"
            source_message = "Check read access to the selected source object."
        elif (
            isinstance(exc, ConnectorError)
            and exc.code == TransferErrorCode.SENSITIVE_DATA_GUARDRAIL_BLOCKED
        ):
            reason_code = "sensitive_data_guardrail_blocked"
            source_message = (
                "A table-level sensitivity marking blocks content scanning for this source."
            )
        elif (
            isinstance(exc, ConnectorError) and exc.code == TransferErrorCode.SOURCE_LIMIT_EXCEEDED
        ):
            reason_code = TransferErrorCode.SOURCE_LIMIT_EXCEEDED.value
            source_message = "The source exceeded the configured limit for content scanning."
        elif isinstance(exc, ConnectorError) and exc.code == TransferErrorCode.RUN_TIMEOUT:
            reason_code = TransferErrorCode.RUN_TIMEOUT.value
            source_message = "Content scanning exceeded its time limit."
        else:
            reason_code = "source_unavailable"
            source_message = "Review the selected source and confirm the connection can read it."
        source_label = readiness_target_label(snapshot.source_provider, "source", snapshot.source)
        source_fields = {source_label: source_message}
        source_fields.update(getattr(exc, "field_errors", {}))
        raise PipelineReadinessError(reason_code, source_fields) from exc

    try:
        projected_schema = project_guardrail_schema(source_schema, snapshot.guardrail_actions)
        destination_preflight = getattr(catalog, "preflight_destination", None)
        if callable(destination_preflight):
            destination_preflight(
                snapshot.destination_provider,
                snapshot.destination,
                projected_schema,
                snapshot.write_policy,
            )
        elif snapshot.destination_provider.casefold() == "postgres" and isinstance(
            snapshot.destination, PostgresTableLocator
        ):
            catalog.inspect_object(snapshot.destination_provider, snapshot.destination)
        else:
            return
    except ConnectorError as exc:
        if "would remove every source column" in str(exc).casefold():
            raise PipelineReadinessError(
                "destination_schema_incompatible",
                {
                    "Sensitive-data actions": (
                        "Remove actions cannot eliminate every source column. Review the saved actions."
                    )
                },
            ) from exc
        if exc.code == TransferErrorCode.PERMISSION_DENIED:
            reason_code = "destination_permission_denied"
            field_message = "Check write access to the selected destination schema and table."
        elif exc.code == TransferErrorCode.DESTINATION_CONFLICT:
            reason_code = "invalid_upsert_key"
            field_message = "Review the destination upsert key and current unique constraints."
        elif exc.code == TransferErrorCode.UNSUPPORTED_TYPE:
            reason_code = "unsupported_conversion"
            field_message = "Review source and destination column types for a safe conversion."
        elif exc.code == TransferErrorCode.SCHEMA_DRIFT:
            if "decimal" in str(exc).casefold():
                reason_code = "destination_precision"
                field_message = "The destination column cannot hold all source decimal places."
            else:
                reason_code = "destination_schema_incompatible"
                field_message = "Review the source and destination columns used by this route."
        else:
            reason_code = "destination_unavailable"
            field_message = "Review the destination connection, schema, and selected table."
        destination_label = readiness_target_label(
            snapshot.destination_provider, "destination", snapshot.destination
        )
        destination_fields = {destination_label: field_message}
        for field_name, message in exc.field_errors.items():
            if field_name.startswith("Destination column "):
                column_name = field_name.removeprefix("Destination column ")
                field_name = f"{destination_label} · column {column_name}"
            destination_fields[field_name] = message
        raise PipelineReadinessError(reason_code, destination_fields) from exc
    except Exception as exc:
        destination_label = readiness_target_label(
            snapshot.destination_provider, "destination", snapshot.destination
        )
        raise PipelineReadinessError(
            "destination_unavailable",
            {destination_label: "Review the destination connection, schema, and selected table."},
        ) from exc
