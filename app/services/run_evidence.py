"""Owner-scoped operator evidence from persisted transfer records."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy.orm import Session

from app.models import DatabricksPublication, PipelineRun
from app.services.databricks_publication import RELEASABLE_STATES
from app.services.pipeline_metadata import provenance_label, schema_diff


@dataclass(frozen=True)
class PublicationEvidence:
    state: str
    title: str
    message: str
    tone: Literal["danger", "warning", "success", "info"]
    staged_rows: str
    target_protected: bool
    recovery_pending: bool
    releasable: bool
    staging_name: str


def publication_evidence(db: Session, run: PipelineRun) -> PublicationEvidence | None:
    record = db.get(DatabricksPublication, run.id)
    if record is None or record.user_id != run.user_id:
        return None

    if record.state == "uncertain":
        title = "Outcome uncertain"
        message = (
            "Databricks accepted a publication request, but Data Mover could not confirm whether "
            "the destination changed. Do not retry or edit this target until recovery checks the "
            "Delta commit history."
        )
        tone = "danger"
    elif record.state == "cleanup_pending" and record.confirmed_at is None:
        title = "Staging cleanup pending"
        message = (
            "Data Mover has not confirmed a destination commit. The private staging table is "
            "retained while cleanup is retried; do not start a conflicting write to this target."
        )
        tone = "warning"
    elif record.state == "cleanup_pending":
        title = "Destination committed; cleanup pending"
        message = (
            "The destination commit is confirmed. Data Mover is still removing its private "
            "staging table; the target remains protected until cleanup finishes."
        )
        tone = "warning"
    elif record.state in {"committed", "complete"}:
        title = "Destination committed"
        message = (
            "The Databricks Delta commit is confirmed."
            if record.state == "complete"
            else "The Databricks Delta commit is confirmed; staging cleanup is still being recorded."
        )
        tone = "success"
    elif record.state == "unchanged":
        title = "Destination unchanged"
        message = "Data Mover confirmed that publication did not change the destination."
        tone = "info"
    elif record.state == "cleanup_required":
        title = "Manual cleanup required"
        message = (
            "The saved Databricks connection changed or is unavailable, so Data Mover can no "
            "longer finish cleanup. Check the destination, then release the table lock."
        )
        tone = "danger"
    elif record.state == "released":
        title = "Table lock released"
        message = (
            "The table lock was released after a manual check. Data Mover never confirmed "
            "whether this run changed the destination, and its private staging table may remain."
        )
        tone = "warning"
    elif record.state == "publishing":
        title = "Publication submitted"
        message = (
            "Databricks received the publication request. Data Mover is waiting for commit "
            "confirmation; do not edit the destination while it is being checked."
        )
        tone = "warning"
    else:
        title = "Preparing destination"
        message = (
            "The destination write has not been submitted. Data Mover is preparing private staging."
        )
        tone = "info"

    return PublicationEvidence(
        state=record.state,
        title=title,
        message=message,
        tone=tone,
        staged_rows=str(record.staged_rows),
        target_protected=record.active_target_key is not None,
        recovery_pending=record.state
        in {"preparing", "staging", "publishing", "uncertain", "committed", "cleanup_pending"},
        releasable=record.active_target_key is not None and record.state in RELEASABLE_STATES,
        staging_name=(
            record.staging_name
            if record.state in {"uncertain", "cleanup_required", "released"}
            else ""
        ),
    )


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _count(value: object) -> str | None:
    if type(value) is int:
        return str(value)
    if isinstance(value, str) and value.removeprefix("-").isdigit():
        return value
    return None


def _schema(value: object) -> dict[str, Any] | None:
    source = _mapping(value)
    columns = source.get("columns")
    if not isinstance(columns, list):
        return None
    key = source.get("primary_key")
    return {
        "columns": [
            {
                "name": col["name"],
                "data_type": str(col.get("data_type", "")),
                "nullable": bool(col.get("nullable", True)),
            }
            for col in columns
            if isinstance(col, Mapping) and isinstance(col.get("name"), str) and col["name"]
        ],
        "primary_key": [item for item in key if isinstance(item, str)]
        if isinstance(key, list)
        else [],
    }


def _manifest_evidence(manifest: Mapping[str, Any]) -> dict[str, Any]:
    metadata = _mapping(manifest.get("metadata"))
    row_fact = _mapping(metadata.get("rows"))
    schema_fact = _mapping(metadata.get("schema"))
    schema = _schema(manifest.get("schema"))
    return {
        "rows": _count(manifest.get("rows")),
        "row_provenance": provenance_label(str(row_fact.get("provenance") or "")),
        "schema_provenance": provenance_label(str(schema_fact.get("provenance") or "")),
        "schema": schema,
    }


def schema_evidence(
    source: object, destination: object, verification: object
) -> dict[str, Any] | None:
    source_manifest = _mapping(source)
    destination_manifest = _mapping(destination)
    facts = _mapping(verification)
    before = _count(facts.get("destination_rows_before"))
    after = _count(facts.get("destination_rows_after"))
    delta = _count(facts.get("destination_row_delta"))
    if (
        not source_manifest
        and not destination_manifest
        and before is None
        and after is None
        and delta is None
    ):
        return None
    source_snapshot = _manifest_evidence(source_manifest)
    destination_snapshot = _manifest_evidence(destination_manifest)
    source_schema = source_snapshot["schema"]
    destination_schema = destination_snapshot["schema"]
    return {
        "source": source_snapshot,
        "destination": destination_snapshot,
        "destination_before": _schema(destination_manifest.get("schema_before")),
        "destination_rows_before": before,
        "destination_rows_after": after,
        "destination_row_delta": delta,
        "differences": schema_diff({"schema": source_schema}, {"schema": destination_schema})
        if source_schema is not None and destination_schema is not None
        else None,
    }
