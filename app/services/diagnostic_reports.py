"""Versioned, allowlisted support reports built exclusively from persisted diagnostics."""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from uuid import UUID

from alembic.script import ScriptDirectory
from psycopg import errors as postgres_errors
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.connectors.errors import TransferErrorCode
from app.domain.feedback import DataImpact
from app.models import (
    DatabricksPublication,
    LiveDiagnosticChild,
    LiveDiagnosticPreview,
    LiveDiagnosticResource,
    LiveDiagnosticRun,
    PipelineDefinition,
    PipelineRun,
    PipelineRunStatus,
)
from app.schema import alembic_config
from app.services.diagnostic_matrix_catalog import PROVISION_CASES, REPORT_CASE_LABELS
from app.services.diagnostic_smoke_fixture import readback_state
from app.services.pipeline_state import STAGE_FOR_STATUS

REPORT_VERSION = "report-v1"
UNAVAILABLE = "unavailable"
MAX_CHECKS = 256

REPORT_LABELS = {
    "deployment.database": "Application database",
    "deployment.spool": "Private transfer storage",
    "deployment.schema": "Database schema",
    "mss.connection": "MSS connection",
    "mss.catalog": "MSS catalog access",
    "mcscop.connection": "MCS-COP connection",
    "mcscop.catalog": "MCS-COP catalog access",
    "postgres.connection": "PostgreSQL connection",
    "postgres.catalog": "PostgreSQL catalog access",
    "databricks.connection": "Databricks management API and compute visibility",
    "databricks.compute": "Databricks compute readiness",
    "databricks.catalog": "Databricks SQL endpoint and catalog access",
    "diagnostic.transfer": "Diagnostic transfer",
}
REPORT_STATUSES = frozenset(
    {
        "pending",
        "running",
        "passed",
        "succeeded",
        "queued",
        "waiting_child",
        "cancelled",
        "missing",
        "disabled",
        "blocked",
        "failed",
        "completed_with_failures",
        "completed_with_gaps",
        "interrupted",
        "skipped",
    }
)
REPORT_CODES = frozenset(
    {
        "administrator_unavailable",
        "authentication_failed",
        "catalog_available",
        "check_failed",
        "compute_not_ready",
        "compute_starting",
        "compute_start_failed",
        "compute_start_timeout",
        "compute_start_uncertain",
        "compute_ready",
        "compute_ready_after_start",
        "compute_start_not_authorized",
        "compute_sql_starting",
        "connection_available",
        "connection_check_failed",
        "connection_check_required",
        "connection_test_incomplete",
        "credential_check_failed",
        "credentials_not_configured",
        "credentials_stale",
        "database_accessible",
        "database_timeout",
        "database_unavailable",
        "databricks_sql_catalog_available",
        "default_dataset_not_configured",
        "destination_permission_denied",
        "destination_precision",
        "destination_schema_incompatible",
        "destination_unavailable",
        "diagnostic_not_run",
        "diagnostic_cancelled",
        "diagnostic_deadline_expired",
        "diagnostic_worker_failed",
        "diagnostic_interrupted",
        "endpoint_blocked",
        "internal_error",
        "invalid_upsert_key",
        "management_api_available",
        "permission_denied",
        "provider_disabled",
        "provider_unavailable",
        "rate_limited",
        "schema_current",
        "schema_not_current",
        "schema_revision_timeout",
        "schema_revision_unavailable",
        "source_not_found",
        "source_permission_denied",
        "source_unavailable",
        "sensitive_data_guardrail_blocked",
        "spool_available",
        "spool_cleanup_unconfirmed",
        "spool_not_configured",
        "spool_timeout",
        "spool_unavailable",
        "sql_operations_disabled",
        "tls_failed",
        "transfer_blocked",
        "transfer_cancelled",
        "transfer_completed_unverified",
        "transfer_deadline_expired",
        "transfer_dispatch_interrupted",
        "transfer_failed",
        "transfer_queued",
        "transfer_reconciliation_required",
        "transfer_running",
        "unsupported_conversion",
        "connection_timeout",
        "connection_authentication_failed",
        "connection_permission_denied",
        "connection_endpoint_blocked",
        "connection_tls_failed",
        "connection_provider_unavailable",
        "connection_invalid",
        "connection_unsupported",
        "connection_test_succeeded",
    }
) | frozenset(code.value for code in TransferErrorCode)
REPORT_MESSAGES = {
    "database_accessible": "The application database responded.",
    "database_unavailable": "The application database could not be checked.",
    "database_timeout": "The application database did not respond within the diagnostic time limit.",
    "schema_revision_timeout": "The schema revision did not respond within the diagnostic time limit.",
    "spool_available": "The private transfer storage passed a write and read check.",
    "spool_unavailable": "The private transfer storage could not complete a write and read check.",
    "spool_timeout": "The private transfer storage did not respond within the diagnostic time limit.",
    "spool_cleanup_unconfirmed": "The diagnostic could not confirm that its temporary storage check file was removed.",
    "spool_not_configured": "Private transfer storage is not configured in this environment.",
    "schema_current": "The application database schema is current.",
    "schema_not_current": "The application database schema needs operator attention.",
    "schema_revision_unavailable": "The current application database schema revision could not be read.",
    "credentials_not_configured": "No credentials are saved for this provider.",
    "connection_check_required": "Catalog access was not attempted because the connection was not checked.",
    "connection_check_failed": "Catalog access was not attempted because the connection check failed.",
    "connection_available": "The provider connection test succeeded.",
    "management_api_available": "Databricks management API authentication and compute visibility succeeded.",
    "catalog_available": "The provider catalog responded.",
    "databricks_sql_catalog_available": "The Databricks SQL endpoint and catalog responded.",
    "compute_ready": "Databricks compute is ready for SQL access.",
    "compute_ready_after_start": "Databricks compute became ready after waiting for startup.",
    "compute_start_not_authorized": "Automatic startup is not enabled for your saved Databricks connection. Open Connections, enable Allow automatic startup, save the connection, and rerun diagnostics.",
    "compute_sql_starting": "Databricks compute is running. Waiting for the SQL endpoint and catalog to respond.",
    "administrator_unavailable": "The administrator account is no longer active for this run.",
    "provider_unavailable": "The provider check failed. Use the support reference to find the safe application diagnostics.",
    "authentication_failed": "The provider rejected authentication.",
    "connection_authentication_failed": "The provider rejected authentication.",
    "connection_permission_denied": "The connection authenticated, but the provider denied the requested access.",
    "connection_endpoint_blocked": "The configured provider endpoint is not allowed by this deployment.",
    "connection_tls_failed": "The secure connection to the provider could not be established.",
    "connection_provider_unavailable": "The provider could not be reached for this check.",
    "connection_invalid": "The saved connection could not be validated.",
    "connection_unsupported": "This saved connection setup is not supported.",
    "connection_test_incomplete": "The provider connection responded, but readiness is incomplete.",
    "connection_test_succeeded": "The provider connection test succeeded.",
    "permission_denied": "The connection authenticated, but the provider denied the requested access.",
    "source_not_found": "The configured default dataset or branch could not be found.",
    "default_dataset_not_configured": "Save a default Foundry dataset RID before running this check.",
    "connection_timeout": "The provider did not respond before the connection timed out.",
    "tls_failed": "The secure connection to the provider could not be established.",
    "endpoint_blocked": "The configured provider endpoint is not allowed by this deployment.",
    "compute_not_ready": "The provider connection is saved, but its compute is not ready.",
    "compute_starting": "Databricks compute is starting. Diagnostics will continue when it becomes ready.",
    "compute_start_failed": "Databricks could not start the selected compute. Review the saved connection and provider permissions.",
    "compute_start_timeout": "Databricks did not become ready before the startup deadline. Check its status and rerun diagnostics.",
    "compute_start_uncertain": "Databricks did not confirm whether the start request was accepted. Check compute status before rerunning diagnostics.",
    "transfer_queued": "The diagnostic transfer is waiting in the pipeline queue.",
    "transfer_running": "The diagnostic transfer is running through the pipeline worker.",
    "transfer_completed_unverified": "The pipeline transfer completed. Destination verification is still pending.",
    "transfer_reconciliation_required": "The transfer outcome needs reconciliation before this destination can be used again.",
    "transfer_blocked": "Pipeline policy blocked the diagnostic transfer before it could complete.",
    "transfer_failed": "The diagnostic transfer failed. Use the run reference when contacting support.",
    "transfer_cancelled": "The diagnostic transfer was cancelled.",
    "transfer_deadline_expired": "The diagnostic transfer did not start before the suite deadline.",
    "transfer_dispatch_interrupted": "The application stopped before it could queue this diagnostic transfer. Rerun diagnostics to try again.",
    "source_permission_denied": "The saved source connection cannot read the selected object.",
    "sensitive_data_guardrail_blocked": "A source sensitivity marking blocked the diagnostic transfer.",
    "source_unavailable": "The selected source could not be checked for this transfer.",
    "destination_permission_denied": "The saved destination connection cannot write to the selected object.",
    "destination_unavailable": "The selected destination could not be checked for this transfer.",
    "destination_schema_incompatible": "The current source and destination schemas are not compatible.",
    "destination_precision": "The destination cannot preserve the source decimal precision.",
    "invalid_upsert_key": "The configured upsert key is not valid for the current destination.",
    "unsupported_conversion": "The transfer requires a type conversion this route does not support.",
    "source_limit_exceeded": "The source exceeded the configured limit for transfer preflight.",
    "run_timeout": "Transfer preflight exceeded its time limit.",
    "sql_operations_disabled": "Databricks SQL checks are disabled by this deployment's startup verification setting.",
    "rate_limited": "The provider temporarily rate limited the connection check.",
    "diagnostic_worker_failed": "The diagnostic worker stopped during this check. Use the run reference when contacting support.",
    "diagnostic_interrupted": "This check did not finish because its diagnostic run was interrupted.",
    "diagnostic_not_run": "This check was skipped because the diagnostic worker stopped earlier.",
    "diagnostic_cancelled": "This check was not run because the administrator cancelled the suite.",
    "diagnostic_deadline_expired": "This check was not run before the diagnostic suite deadline.",
    "provider_disabled": "This provider is disabled by the deployment configuration.",
    "credentials_stale": "The saved credentials changed during this check. Run diagnostics again.",
    "check_superseded": "A newer connection check replaced this result. Run diagnostics again.",
}

# Registered checks/scenarios only. LD-5/LD-6 must add their IDs to this registry.
REPORT_LABELS["diagnostic.transfer.synthetic"] = "Diagnostic transfer"
REPORT_LABELS["diagnostic.transfer.csv_postgres_smoke"] = "CSV to PostgreSQL smoke transfer"
REPORT_LABELS.update(REPORT_CASE_LABELS)
REPORT_MESSAGES.update(
    {
        "transfer_prerequisite_failed": "A required deployment or PostgreSQL readiness check did not pass.",
        "transfer_fixture_or_preview_invalid": "The approved smoke fixture or preview was not current.",
        "transfer_verified": "All expected typed smoke fixture values and schema matched.",
        "transfer_verification_mismatch": "The published diagnostic target did not match the expected fixture.",
        "transfer_verification_incomplete": "The pipeline completed, but exact diagnostic readback was incomplete.",
        "transfer_cleanup_manual": "The fixture was verified; approved manual cleanup remains outstanding.",
        "transfer_cleanup_failed": "Scratch cleanup or publication identity requires reconciliation.",
        "readback_schema_mismatch": "The scratch schema or key constraint did not match.",
        "readback_extra_rows": "The scratch table contains more rows than expected.",
        "readback_missing_rows": "The scratch table contains fewer rows than expected.",
        "readback_key_mismatch": "The observed fixture keys did not match.",
        "readback_value_mismatch": "The observed typed fixture values did not match.",
        "readback_byte_limit_exceeded": "The readback exceeds its approved or deployment byte limit.",
        "readback_evidence_inconsistent": "Persisted readback evidence was incomplete or contradictory.",
    }
)
REPORT_MESSAGES.update(
    {
        "matrix_case_unselected": "Outside the selected matrix coverage.",
        "matrix_mode_unapproved": "The operator has not approved both the seed and requested write policy.",
        "matrix_destination_unapproved": "No matching approved scratch destination is available.",
        "matrix_source_unapproved": "No independent exact synthetic source fixture is approved.",
        "matrix_source_fixture_mismatch": "The actual extracted synthetic fixture schema or typed values did not match; no destination load was started.",
        "matrix_sibling_unapproved": "An exact committed sibling fixture must be approved for the destination.",
        "matrix_staging_unapproved": "The configured staging namespace is not explicitly approved.",
        "matrix_route_unsupported": "This directed route is not registered as supported.",
        "matrix_seed_failed": "The suite-owned seed was not verified; the selected write was not attempted.",
        "matrix_target_preflight_failed": "An approved target did not pass absence, namespace, or permission checks.",
        "matrix_target_conflict": "The generated target or its dataset is held by another diagnostic.",
        "matrix_case_preflight_failed": "A saved connection, fixture, approval, or provider preflight did not pass.",
        "matrix_sibling_changed": "The approved sibling file could not be verified unchanged.",
        "matrix_seed_verified": "The suite-owned seed identity, schema and typed baseline were verified.",
        "matrix_transfer_verified": "The expected matrix fixture values and schema were independently verified.",
        "matrix_cleanup_failed": "Readback finished, but scratch cleanup needs review.",
        "matrix_folder_unapproved": "An explicit approved scratch parent folder is required.",
        "matrix_provisioned": "The provider acknowledged creation of the scratch dataset; manual cleanup remains.",
        "matrix_provisioning": "Creating the separately approved scratch dataset.",
        "matrix_provision_failed": "The provider rejected scratch dataset creation.",
        "matrix_provision_uncertain": "The dataset creation outcome requires manual reconciliation; further writes were stopped.",
        "fixture_limits_exceeded": "The approved fixture row or byte budget is too small.",
    }
)
REPORT_CODES = REPORT_CODES | frozenset(REPORT_MESSAGES)
_CHECK_STATUSES = (
    "pending",
    "running",
    "passed",
    "succeeded",
    "failed",
    "blocked",
    "missing",
    "disabled",
    "unsupported",
    "skipped",
    "cancelled",
    "interrupted",
    "needs_reconciliation",
    "unknown",
)
_PROVIDERS = frozenset({"csv", "postgres", "mss", "mcscop", "databricks"})
_PIPELINE_STATUSES = frozenset(value.value for value in PipelineRunStatus)
_STAGES = (
    _PIPELINE_STATUSES
    | frozenset(STAGE_FOR_STATUS.values())
    | {"preflight", "completed", "cleanup", "waiting_for_compute"}
)
_WRITE_POLICIES = {
    "postgres_append": "append",
    "postgres_upsert": "upsert",
    "postgres_replace": "replace",
    "foundry_replace_file": "replace",
    "databricks_create": "create",
    "databricks_append": "append",
    "databricks_replace": "replace",
}
_IMPACTS = frozenset(value.value for value in DataImpact)
_COMPUTE_STATES = frozenset(
    {
        "RUNNING",
        "RESIZING",
        "PENDING",
        "STARTING",
        "RESTARTING",
        "TERMINATED",
        "STOPPED",
        "INTERNAL_ERROR",
        "ERROR",
        "FAILED",
        "DELETED",
        "TERMINATING",
        "STOPPING",
        "UNKNOWN",
    }
)
_START_OUTCOMES = frozenset(
    {
        "not_requested",
        "start_submitted",
        "already_starting",
        "start_uncertain",
        "already_running",
        "waiting_for_existing_start",
    }
)
_RESOURCE_STATES = (
    "planned",
    "creating",
    "created",
    "cleanup_due",
    "cleaning",
    "removed",
    "cleanup_failed",
    "manual_cleanup",
    "uncertain",
    "reconciliation_required",
    "resolved",
    "cleanup_not_required",
    "failed",
    "unknown",
)
_SETTLED_STATES = frozenset({"removed", "resolved", "cleanup_not_required", "failed"})
_CLEANUP_STATES = frozenset(
    {
        "not_started",
        "pending",
        "in_progress",
        "removed",
        "failed",
        "manual_action",
        "needs_reconciliation",
    }
)
_GATE_NAMES = {
    "databricks_enabled": "pipeline_enable_databricks",
    "databricks_startup_verified": "pipeline_databricks_startup_contract_verified",
    "databricks_metadata_verified": "pipeline_databricks_metadata_visibility_verified",
    "databricks_writer_verified": "pipeline_databricks_writer_live_acceptance_verified",
    "databricks_writer_enabled": "pipeline_enable_databricks_writer",
    "postgres_writer_enabled": "pipeline_enable_postgres_writer",
    "mss_writer_enabled": "pipeline_enable_mss_writer",
    "mcscop_writer_enabled": "pipeline_enable_mcscop_writer",
}


def report_gates(settings) -> dict[str, bool]:
    """Record only the named gate values when the suite is planned."""
    return {name: bool(getattr(settings, field)) for name, field in _GATE_NAMES.items()}


def _choice(value: object, choices) -> str:
    return value if isinstance(value, str) and value in choices else "unknown"


def _dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _json_dict(value: object) -> dict:
    if not isinstance(value, str):
        return {}
    try:
        return _dict(json.loads(value))
    except (ValueError, RecursionError):
        return {}


def _reference(value: object) -> str:
    if not isinstance(value, str):
        return UNAVAILABLE
    try:
        parsed = UUID(value)
    except ValueError:
        return UNAVAILABLE
    return value if parsed.version == 4 and str(parsed) == value else UNAVAILABLE


def _build(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{6}\.(?:0|[1-9][0-9]{0,5})", value):
        return UNAVAILABLE
    try:
        day = value.split(".")[0]
        return value if datetime.strptime(day, "%d%m%y").strftime("%d%m%y") == day else UNAVAILABLE
    except ValueError:
        return UNAVAILABLE


@lru_cache(maxsize=1)
def _known_schema_revisions() -> frozenset[str]:
    # Packaged migration metadata only; the supplied URL is never connected to.
    try:
        return frozenset(
            str(revision.revision)
            for revision in ScriptDirectory.from_config(
                alembic_config("sqlite://")
            ).walk_revisions()
        )
    except Exception:
        return frozenset()


def report_schema_revision(value: object) -> str:
    return value if isinstance(value, str) and value in _known_schema_revisions() else UNAVAILABLE


def safe_http_status(value: object) -> int | None:
    return value if type(value) is int and 100 <= value <= 599 else None


def safe_sqlstate(value: object) -> str | None:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9A-Z]{5}", value):
        return None
    try:
        postgres_errors.lookup(value)
    except KeyError:
        # Common generic standard states may not have a specialized exception.
        if value not in {"00000", "01000", "02000", "08000", "HY000"}:
            return None
    return value


def _timestamp(value: object) -> datetime | None:
    if isinstance(value, str) and len(value) <= 64:
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    try:
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def _render_time(value: object) -> str:
    time = _timestamp(value)
    return time.isoformat(timespec="seconds") if time else "not available"


def _duration(start: object, finish: object) -> str:
    first, last = _timestamp(start), _timestamp(finish)
    if first is None or last is None or last < first:
        return UNAVAILABLE
    return f"{int((last - first).total_seconds() * 1000)} ms"


def _number(value: object) -> str:
    return str(value) if type(value) is int and 0 <= value <= 2**63 - 1 else UNAVAILABLE


def _bool_text(value: object) -> str:
    return str(value).lower() if type(value) is bool else UNAVAILABLE


def _outcome(status: object, code: str) -> str:
    current = _choice(status, _CHECK_STATUSES)
    if current in {"failed", "blocked", "skipped", "cancelled", "interrupted"}:
        if code in {"diagnostic_cancelled", "transfer_cancelled"}:
            return "cancelled"
        if code == "diagnostic_interrupted":
            return "interrupted"
        if code in {"connection_unsupported", "unsupported_conversion", "unsupported_type"}:
            return "unsupported"
        if code == "transfer_reconciliation_required":
            return "needs_reconciliation"
    return current


@dataclass(frozen=True)
class VerifiedChild:
    check_key: str
    preview_id: str | None
    run: PipelineRun


def verified_child_runs(db: Session, run: LiveDiagnosticRun) -> tuple[VerifiedChild, ...]:
    """Resolve only actual, owner- and suite-bound diagnostic children."""
    rows = db.execute(
        select(LiveDiagnosticChild, PipelineRun)
        .join(PipelineRun, PipelineRun.id == LiveDiagnosticChild.pipeline_run_id)
        .join(PipelineDefinition, PipelineDefinition.id == PipelineRun.pipeline_definition_id)
        .where(
            LiveDiagnosticChild.run_id == run.id,
            LiveDiagnosticChild.user_id == run.user_id,
            PipelineRun.user_id == run.user_id,
            PipelineRun.idempotency_token == LiveDiagnosticChild.idempotency_token,
            PipelineDefinition.user_id == run.user_id,
            PipelineDefinition.id == LiveDiagnosticChild.pipeline_definition_id,
            PipelineDefinition.diagnostic_suite_id == run.id,
            PipelineDefinition.diagnostic_check_key == LiveDiagnosticChild.check_key,
            LiveDiagnosticChild.check_key.in_(set(REPORT_LABELS) - set(PROVISION_CASES)),
        )
        .order_by(LiveDiagnosticChild.created_at, LiveDiagnosticChild.id)
        .limit(MAX_CHECKS)
    ).all()
    return tuple(
        VerifiedChild(child.check_key, child.preview_id, pipeline_run)
        for child, pipeline_run in rows
        if _reference(pipeline_run.id) != UNAVAILABLE
    )


def _approved_previews(db: Session, run: LiveDiagnosticRun) -> dict[str, LiveDiagnosticPreview]:
    if not run.approval_digest:
        return {}
    query = (
        select(LiveDiagnosticPreview)
        .where(
            LiveDiagnosticPreview.accepted_suite_id == run.id,
            LiveDiagnosticPreview.user_id == run.user_id,
            LiveDiagnosticPreview.status == "accepted",
        )
        .order_by(LiveDiagnosticPreview.created_at, LiveDiagnosticPreview.id)
        .limit(MAX_CHECKS)
    )
    if run.suite_version != "route-matrix-v1":
        return {
            preview.id: preview
            for preview in db.scalars(
                query.where(LiveDiagnosticPreview.approval_digest == run.approval_digest)
            )
        }
    from app.models import LiveDiagnosticMatrixPlan
    from app.services.diagnostic_matrix import plan_manifest
    from app.services.diagnostic_scratch import _canonical_digest

    authority = _json_dict(run.credential_bindings_json)
    plan_id = authority.get("plan_id")
    if not isinstance(plan_id, str):
        return {}
    plan = db.get(LiveDiagnosticMatrixPlan, plan_id)
    if (
        plan is None
        or plan.user_id != run.user_id
        or plan.status != "launched"
        or plan.accepted_suite_id != run.id
        or plan.plan_digest != run.approval_digest
        or authority.get("plan_digest") != plan.plan_digest
    ):
        return {}
    try:
        manifest = plan_manifest(plan)
    except (ValueError, TypeError, KeyError, AttributeError):
        return {}
    members = {
        item["preview_id"]: (item["key"], item["preview_digest"])
        for item in manifest["cases"]
        if item.get("status") == "pending"
    }
    found = {}
    for preview in db.scalars(query):
        binding = _json_dict(preview.bindings_json)
        if members.get(preview.id) != (binding.get("case"), preview.preview_digest):
            continue
        if (
            binding.get("plan_id") == plan.id
            and binding.get("owner_id") == run.user_id
            and binding.get("approval_digest") == preview.approval_digest
            and preview.preview_digest
            == _canonical_digest(
                {
                    "bindings": binding,
                    "target": _json_dict(preview.target_locator_json),
                    "preflight": _json_dict(preview.preflight_json),
                }
            )
        ):
            found[preview.id] = preview
    return found


def matrix_preflight_summary(details: object) -> str | None:
    facts = _dict(details)
    stage = _choice(
        facts.get("matrix_preflight_stage"),
        ("connection", "compute", "namespace", "target", "write_permission", "staging", "fixture"),
    )
    if stage == "unknown":
        return None
    reason = _choice(
        facts.get("matrix_preflight_reason"),
        REPORT_CODES
        | {
            "connection_incomplete",
            "approved_compute_changed",
            "target_preflight_unavailable",
            "approved_namespace_not_visible",
            "target_already_exists",
            "scratch_schema_create_denied",
            "staging_schema_not_configured",
            "staging_schema_not_visible",
        },
    )
    summary = f"Preflight stage: {stage}; reason: {reason}"
    http = facts.get("matrix_preflight_http")
    if isinstance(http, str) and len(http) == 3 and http.isascii() and http.isdigit():
        http = safe_http_status(int(http))
        if http is not None:
            summary += f"; HTTP status: {http}"
    sql = safe_sqlstate(facts.get("matrix_preflight_sqlstate"))
    if sql:
        summary += f"; SQLSTATE: {sql}"
    return summary


def _render_check(item: dict, key: str, reference: str, status: str, code: str) -> list[str]:
    # Neither persisted labels nor exception strings enter this projection.
    description = REPORT_MESSAGES.get(code, "No additional approved detail is available.")
    lines = [
        f"- {REPORT_LABELS[key]} [{key}]: {status} (code: {code})",
        f"  {description}",
        f"  Area: {key.split('.', 1)[0]}; stage: {key.split('.', 1)[1]}; support reference: {reference}",
        f"  Started: {_render_time(item.get('started_at'))}; finished: {_render_time(item.get('completed_at'))}; duration: {_duration(item.get('started_at'), item.get('completed_at'))}",
    ]
    protocol = _dict(item.get("report_protocol"))
    http, sql = (
        safe_http_status(protocol.get("http_status")),
        safe_sqlstate(protocol.get("sqlstate")),
    )
    if http is not None:
        lines.append(f"  HTTP status: {http}")
    if sql:
        lines.append(f"  SQLSTATE: {sql}")
    details = _dict(item.get("details"))
    if key == "deployment.schema":
        lines.append(
            f"  Database revision: {report_schema_revision(details.get('current_revision'))}; expected: {report_schema_revision(details.get('expected_revision'))}"
        )
    if key == "databricks.compute":
        lines.append(
            f"  Compute kind: {_choice(details.get('compute_kind'), ('classic_cluster', 'warehouse'))}; "
            f"initial state: {_choice(details.get('initial_compute_state'), _COMPUTE_STATES)}; "
            f"last observed state: {_choice(details.get('last_compute_state'), _COMPUTE_STATES)}; "
            f"startup: {_choice(details.get('startup_outcome'), _START_OUTCOMES)}"
        )
    if key in REPORT_CASE_LABELS and code == "matrix_target_preflight_failed":
        summary = matrix_preflight_summary(details)
        if summary:
            lines.append(f"  {summary}")
    if key in PROVISION_CASES:
        lines.append(
            f"  Parent receipt: {_choice(details.get('matrix_parent_receipt'), ('confirmed', 'unavailable'))}"
        )
    if key == "deployment.database":
        gates = _dict(item.get("report_gates"))
        lines.append(
            "  Recorded gates at submission: "
            + "; ".join(f"{name}={_bool_text(gates.get(name))}" for name in _GATE_NAMES)
        )
    return lines


def _child_fixture(
    child: VerifiedChild, previews: dict[str, LiveDiagnosticPreview]
) -> tuple[str, str]:
    preview = previews.get(child.preview_id or "")
    snapshot = _json_dict(child.run.definition_snapshot_json)
    if preview is None or preview.provider != snapshot.get("destination_provider"):
        return _choice(child.check_key, REPORT_LABELS), UNAVAILABLE
    binding = _json_dict(preview.bindings_json)
    if (
        preview.scenario_id == "csv-smoke-v1"
        and snapshot.get("source_provider") == "csv"
        and binding.get("source_provider") == "csv"
        and binding.get("source_locator") == {"fixture_id": "ld3-synthetic-v1", "version": "1"}
    ):
        return "csv-smoke-v1", "ld3-synthetic-v1 (version 1)"
    if (
        child.check_key in REPORT_CASE_LABELS
        and binding.get("matrix_version") == "route-matrix-v1"
        and binding.get("fixture") == "ld3-synthetic-v1"
        and binding.get("case") == child.check_key.removesuffix(".seed")
    ):
        return child.check_key, "ld3-synthetic-v1 (version 1)"
    return _choice(child.check_key, REPORT_LABELS), UNAVAILABLE


@dataclass(frozen=True)
class ChildDisplayFacts:
    status: str
    stage: str
    impact: str
    verification: str


def _diagnostic_readback_state(child: VerifiedChild, facts: dict) -> str:
    if child.check_key in REPORT_CASE_LABELS and child.check_key not in PROVISION_CASES:
        from app.services.diagnostic_matrix_execution import matrix_readback_state

        return matrix_readback_state(facts, child.check_key)
    return readback_state(facts)


def child_display_facts(child: VerifiedChild, check: dict) -> ChildDisplayFacts:
    """Use the same safe projection for live progress and the terminal report."""
    pipeline = child.run
    details = _dict(check.get("details"))
    verification = (
        _choice(details.get("verification"), ("pending", "verified", "unverified"))
        if details.get("pipeline_run_id") == pipeline.id
        else "unknown"
    )
    facts = _json_dict(pipeline.verification_json)
    if pipeline.status in {"queued", "validating", "extracting", "loading", "verifying"}:
        verification = "pending"
    elif verification == "verified":
        verified = (
            _diagnostic_readback_state(child, facts) == "verified"
            if child.check_key == "diagnostic.transfer.csv_postgres_smoke"
            or child.check_key in REPORT_CASE_LABELS
            else facts.get("diagnostic_readback_verified") is True
        )
        if not verified or pipeline.status != "succeeded":
            verification = "unverified"
    elif verification == "pending":
        if (
            child.check_key != "diagnostic.transfer.csv_postgres_smoke"
            and child.check_key not in REPORT_CASE_LABELS
        ) or check.get("status") not in {"running", "pending"}:
            verification = "unverified"
    return ChildDisplayFacts(
        _choice(pipeline.status, _PIPELINE_STATUSES),
        _choice(pipeline.stage, _STAGES),
        _choice(pipeline.data_impact, _IMPACTS),
        verification,
    )


def smoke_readback_summary(child: VerifiedChild, *, active: bool = False) -> str:
    """A safe, user-facing summary of recorded smoke comparison evidence."""
    facts = _json_dict(child.run.verification_json)
    state = _diagnostic_readback_state(child, facts)
    if state == "unknown" and active:
        state = "pending"
    return (
        f"Readback: {state.replace('_', ' ')} · expected rows: "
        f"{_number(facts.get('diagnostic_expected_rows'))} · observed rows: "
        f"{_number(facts.get('diagnostic_observed_rows'))}"
    )


def _render_child(
    child: VerifiedChild,
    check: dict,
    previews: dict[str, LiveDiagnosticPreview],
    db: Session | None = None,
) -> list[str]:
    pipeline = child.run
    snapshot = _json_dict(pipeline.definition_snapshot_json)
    policy = _dict(snapshot.get("write_policy")).get("kind")
    mode = _WRITE_POLICIES.get(policy, "unknown") if isinstance(policy, str) else "unknown"
    display = child_display_facts(child, check)
    facts = _json_dict(pipeline.verification_json)
    scenario, fixture = _child_fixture(child, previews)
    expected = _number(facts.get("expected_rows"))
    observed = _number(facts.get("destination_rows_after"))
    if (
        child.check_key == "diagnostic.transfer.csv_postgres_smoke"
        or child.check_key in REPORT_CASE_LABELS
    ):
        expected = _number(facts.get("diagnostic_expected_rows"))
        observed = _number(facts.get("diagnostic_observed_rows"))
    readback = _diagnostic_readback_state(child, facts)
    lines = [
        f"- Child run reference: {_reference(pipeline.id)} (status: {display.status}; destination impact: {display.impact}; verification: {display.verification})",
        f"  Scenario: {scenario}; fixture: {fixture}",
        f"  Route: {_choice(snapshot.get('source_provider'), _PROVIDERS)} -> {_choice(snapshot.get('destination_provider'), _PROVIDERS)}; write mode: {mode}; stage: {display.stage}",
        f"  Started: {_render_time(pipeline.started_at)}; finished: {_render_time(pipeline.finished_at)}; duration: {_duration(pipeline.started_at, pipeline.finished_at)}",
        f"  Source rows: {_number(pipeline.source_rows) if pipeline.source_rows_measured is True else UNAVAILABLE}; loaded rows: {_number(pipeline.loaded_rows) if pipeline.loaded_rows_measured is True else UNAVAILABLE}; expected rows: {expected}; observed destination rows: {observed}",
        f"  Source bytes: {_number(facts.get('source_bytes'))}; loaded bytes: {_number(facts.get('loaded_bytes'))}",
        f"  Reconciliation required: {_bool_text(pipeline.reconciliation_required)}; reviewed: {_bool_text(pipeline.reconciliation_reviewed_at is not None)}",
    ]
    if (
        child.check_key == "diagnostic.transfer.csv_postgres_smoke"
        or child.check_key in REPORT_CASE_LABELS
    ):
        lines.append(
            f"  Diagnostic readback: {readback}; schema match: {_bool_text(facts.get('diagnostic_schema_match'))}; values match: {_bool_text(facts.get('diagnostic_values_match'))}"
        )
        reason = (
            "readback_evidence_inconsistent"
            if facts.get("diagnostic_readback_state") == "verified" and readback != "verified"
            else _choice(facts.get("diagnostic_readback_reason"), REPORT_CODES)
        )
        if facts.get("diagnostic_row_overflow") is True:
            lines.append("  Row overflow: true (exact total not measured)")
        if reason != "unknown":
            lines.append(f"  Readback reason: {reason}")
        if child.check_key in REPORT_CASE_LABELS:
            from app.services.diagnostic_matrix_catalog import scenario_for_check

            case, _ = scenario_for_check(child.check_key)
            if case.destination in {"mss", "mcscop"}:
                lines.append(
                    f"  Sibling unchanged: {_bool_text(facts.get('matrix_sibling_unchanged'))}"
                )
            if case.destination == "databricks":
                publication = db.get(DatabricksPublication, pipeline.id) if db is not None else None
                stage_cleanup = facts.get("matrix_stage_cleanup")
                if publication is not None and publication.user_id == pipeline.user_id:
                    stage_cleanup = (
                        "confirmed" if publication.state in {"complete", "unchanged"} else "pending"
                    )
                lines.append(
                    f"  Staging cleanup: {_choice(stage_cleanup, ('pending', 'confirmed'))}"
                )
        protocol = _dict(facts.get("report_protocol"))
        http = safe_http_status(protocol.get("http_status"))
        sql = safe_sqlstate(protocol.get("sqlstate"))
        if http is not None and pipeline.status == "succeeded":
            lines.append(f"  HTTP status: {http}")
        if sql and pipeline.status == "succeeded":
            lines.append(f"  SQLSTATE: {sql}")
    if pipeline.status in {"failed", "failed_needs_reconciliation", "blocked", "cancelled"}:
        lines.append(
            f"  Failure code: {_choice(pipeline.error_code, REPORT_CODES)}; "
            f"last safe stage: {_choice(pipeline.last_safe_stage, _STAGES)}; "
            f"retryable: {_bool_text(pipeline.retryable)}"
        )
        protocol = _dict(facts.get("report_protocol"))
        http = safe_http_status(protocol.get("http_status"))
        sql = safe_sqlstate(protocol.get("sqlstate"))
        if http is not None:
            lines.append(f"  HTTP status: {http}")
        if sql is not None:
            lines.append(f"  SQLSTATE: {sql}")
    return lines


def _cleanup_lines(
    db: Session | None,
    run: LiveDiagnosticRun,
    previews: dict[str, LiveDiagnosticPreview],
    *,
    transfer_evidence: bool,
    missing_child_evidence: bool,
) -> list[str]:
    if db is None:
        return ["Cleanup evidence: unavailable"]
    resources = list(
        db.scalars(
            select(LiveDiagnosticResource)
            .where(LiveDiagnosticResource.run_id == run.id)
            .order_by(LiveDiagnosticResource.created_at, LiveDiagnosticResource.id)
            .limit(MAX_CHECKS + 1)
        )
    )
    if not resources:
        return [
            "Cleanup evidence: unavailable (no tracked resource records)"
            if transfer_evidence
            else "Cleanup evidence: no tracked resources (not applicable)"
        ]
    counts: Counter[str] = Counter()
    for state, count in db.execute(
        select(LiveDiagnosticResource.state, func.count())
        .where(LiveDiagnosticResource.run_id == run.id)
        .group_by(LiveDiagnosticResource.state)
    ):
        counts[_choice(state, _RESOURCE_STATES)] += count
    entries: list[str] = []
    for resource in resources[:MAX_CHECKS]:
        state = _choice(resource.state, _RESOURCE_STATES)
        preview = previews.get(resource.preview_id or "")
        policy = (
            _choice(_json_dict(preview.bindings_json).get("cleanup"), ("automatic", "manual"))
            if preview
            and preview.provider == resource.provider
            and preview.approval_digest == resource.approval_digest
            else "manual"
            if resource.resource_kind == "foundry_dataset" and resource.check_key in PROVISION_CASES
            else "unknown"
        )
        scenario = _choice(resource.check_key, REPORT_LABELS)
        entries.append(
            f"- {scenario}; provider: {_choice(resource.provider, _PROVIDERS)}; resource state: {state}; "
            f"cleanup: {_choice(resource.cleanup_status, _CLEANUP_STATES)}; policy: {policy}"
        )
    unresolved = sum(count for state, count in counts.items() if state not in _SETTLED_STATES)
    lines = [f"Cleanup resources: {sum(counts.values())}; unresolved holds: {unresolved}", *entries]
    if len(resources) > MAX_CHECKS:
        lines.append("Additional cleanup evidence omitted (report limit reached).")
    if missing_child_evidence:
        lines.append(
            "Cleanup totals cover tracked records only; linked transfer evidence is incomplete."
        )
    return lines


def build_support_report(
    run: LiveDiagnosticRun,
    *,
    db: Session | None,
    checks: list[object],
    run_status: object,
) -> str:
    """Render one bounded, deterministic UTF-8 plain-text report; no provider work."""
    reference = _reference(run.id)
    previews = _approved_previews(db, run) if db is not None else {}
    children = verified_child_runs(db, run) if db is not None else ()
    ledger_count = (
        db.scalar(
            select(func.count())
            .select_from(LiveDiagnosticChild)
            .where(LiveDiagnosticChild.run_id == run.id)
        )
        if db is not None
        else None
    )
    attempted_keys = {
        key
        for check in checks
        if isinstance(check, dict)
        and isinstance(key := check.get("key"), str)
        and key in REPORT_LABELS
        and key not in PROVISION_CASES
        and (
            key == "diagnostic.transfer"
            or key.startswith("diagnostic.transfer.")
            or key in REPORT_CASE_LABELS
        )
        and (
            isinstance(_dict(check.get("details")).get("pipeline_run_id"), str)
            or _choice(check.get("code"), REPORT_CODES)
            in {
                "transfer_queued",
                "transfer_running",
                "transfer_failed",
                "transfer_completed_unverified",
                "transfer_reconciliation_required",
                "transfer_dispatch_interrupted",
                "transfer_cancelled",
            }
            or _choice(check.get("status"), _CHECK_STATUSES)
            in {"running", "succeeded", "needs_reconciliation"}
        )
    }
    transfer_evidence = bool(ledger_count or attempted_keys)
    missing_child_evidence = (
        db is None
        or ledger_count != len(children)
        or bool(attempted_keys - {child.check_key for child in children})
    )
    fixtures = sorted(
        {
            fixture
            for child in children
            for _, fixture in [_child_fixture(child, previews)]
            if fixture != UNAVAILABLE
        }
    )
    fixture = ", ".join(fixtures) if fixtures else UNAVAILABLE
    if not transfer_evidence and db is not None:
        fixture = "not applicable (no linked transfer)"
    elif missing_child_evidence and fixtures:
        fixture += "; additional evidence unavailable"
    lines = [
        "Data Mover deployment readiness report",
        f"Report format: {REPORT_VERSION}",
        f"Run reference: {reference}",
        f"Application version: {_build(run.app_version)}",
        f"Suite version: {_choice(run.suite_version, ('readiness-v1', 'csv-postgres-smoke-v1', 'route-matrix-v1'))}",
        f"Fixture: {fixture}",
        f"Mode: {_choice(run.mode, ('live', 'demo'))}",
        f"Run status: {_choice(run_status, REPORT_STATUSES | {'unsupported', 'needs_reconciliation'})}",
        f"Started: {_render_time(run.started_at)}",
        f"Finished: {_render_time(run.finished_at)}",
        f"Duration: {_duration(run.started_at, run.finished_at)}",
    ]
    if run.suite_version == "route-matrix-v1":
        from app.services.diagnostic_matrix_catalog import SCENARIOS

        selected = {
            item["key"]: item
            for item in checks[:MAX_CHECKS]
            if isinstance(item, dict)
            and isinstance(item.get("key"), str)
            and item["key"] in SCENARIOS
            and item.get("code") != "matrix_case_unselected"
        }
        verified = {
            child.check_key
            for child in children
            if child.check_key in selected
            and child_display_facts(child, selected[child.check_key]).verification == "verified"
        }
        lines.append(
            f"Route cases: {len(selected)} selected; {len(verified)} verified; {len(SCENARIOS) - len(selected)} outside selection"
        )
    counts: Counter[str] = Counter()
    records: dict[str, dict] = {}
    rendered = []
    unknown = 0
    management = next(
        (
            check
            for check in checks[:MAX_CHECKS]
            if isinstance(check, dict)
            and check.get("key") == "databricks.connection"
            and check.get("status") == "passed"
        ),
        {},
    )
    observed_compute = _dict(management.get("details"))
    for raw in checks[:MAX_CHECKS]:
        check = _dict(raw)
        key = check.get("key")
        if not isinstance(key, str) or key not in REPORT_LABELS or key in records:
            unknown += 1
            continue
        code = _choice(check.get("code"), REPORT_CODES)
        outcome = _outcome(check.get("status"), code)
        counts[outcome] += 1
        records[key] = check
        if key == "databricks.compute":
            details = dict(_dict(check.get("details")))
            initial = _choice(observed_compute.get("compute_state"), _COMPUTE_STATES)
            if initial != "unknown":
                details.setdefault("initial_compute_state", initial)
                # The legacy early-exit paths performed no later compute observation.
                if code in {
                    "compute_ready",
                    "compute_start_not_authorized",
                    "sql_operations_disabled",
                } or (
                    code == "compute_start_failed"
                    and initial in {"INTERNAL_ERROR", "ERROR", "FAILED", "DELETED"}
                ):
                    details.setdefault("last_compute_state", initial)
                    details.setdefault(
                        "startup_outcome",
                        "already_running"
                        if code == "compute_ready" and initial in {"RUNNING", "RESIZING"}
                        else "not_requested",
                    )
            details.setdefault("compute_kind", observed_compute.get("compute_kind"))
            check = {**check, "details": details}
        rendered.extend(_render_check(check, key, reference, outcome, code))
    lines.append(
        "Results: "
        + (
            ", ".join(f"{counts[name]} {name}" for name in _CHECK_STATUSES if counts[name])
            or "no checks recorded"
        )
    )
    if unknown or len(checks) > MAX_CHECKS:
        lines.append(
            f"Unrecognized or omitted check records: {unknown + max(0, len(checks) - MAX_CHECKS)}"
        )
    lines.extend(["", "Checks:", *rendered, "", "Diagnostic child outcomes:"])
    if children:
        for child in children:
            lines.extend(_render_child(child, records.get(child.check_key, {}), previews, db))
    elif not missing_child_evidence:
        lines.append("No verified linked diagnostic transfers.")
    if missing_child_evidence:
        lines.append("Linked transfer evidence unavailable or incomplete.")
        if ledger_count is not None and ledger_count > MAX_CHECKS:
            lines.append("Additional child evidence may be omitted (report limit reached).")
    if db is not None:
        pending_reviews = sum(
            child.run.reconciliation_required is True
            and child.run.reconciliation_reviewed_at is None
            for child in children
        )
        if missing_child_evidence:
            lines.append(
                f"Unreviewed child reconciliations: unknown ({pending_reviews} confirmed in shown evidence)"
            )
        else:
            lines.append(f"Unreviewed child reconciliations: {pending_reviews}")
    else:
        lines.append("Unreviewed child reconciliations: unavailable")
    lines.extend(
        [
            "",
            "Cleanup and reconciliation:",
            *_cleanup_lines(
                db,
                run,
                previews,
                transfer_evidence=transfer_evidence,
                missing_child_evidence=missing_child_evidence,
            ),
        ]
    )
    return "\n".join(lines) + "\n"
