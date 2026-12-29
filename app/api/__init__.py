"""Same-origin API used by the React browser application."""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, is_dataclass
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Header,
    HTTPException,
    Query,
    Request,
    UploadFile,
)
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field, StringConstraints, TypeAdapter, ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.application.dto import ActorContext
from app.application.feedback import preflight_failure
from app.application.pipelines import SavePipelineAuthoringCommand
from app.config import Settings
from app.connectors.errors import ConnectorError
from app.connectors.locators import (
    CsvUploadLocator,
    DatabricksTableLocator,
    FoundryDatasetFilesLocator,
    FoundryUploadLocator,
    Locator,
    PostgresTableLocator,
    parse_locator,
    parse_snapshot,
)
from app.connectors.redaction import redact_text
from app.connectors.registry import provider_specifications, route_allowed, writer_enabled
from app.dependencies import (
    AdminAuth,
    Auth,
    DbSession,
    OptionalAuth,
    SettingsDep,
    clear_auth_cookies,
    set_auth_cookies,
)
from app.domain.csv_inference import CsvTimestampPrecisionError
from app.domain.locators import databricks_namespace_key
from app.domain.pipelines.guardrails import (
    GuardrailAction,
    databricks_guardrail_source_key,
    guardrail_source_key,
)
from app.infrastructure.http_mount import mounted_path, safe_next_path
from app.infrastructure.pipeline_authoring import build_pipeline_authoring_operation
from app.infrastructure.request_execution import request_metadata, run_owned_sync, with_user_session
from app.logging_config import log_event
from app.models import (
    DatabricksComputeAttempt,
    Invitation,
    LiveDiagnosticMatrixPlan,
    LiveDiagnosticPreview,
    LiveDiagnosticResource,
    LiveDiagnosticRun,
    PipelineDefinition,
    PipelineRun,
    PipelineRunEvent,
    PipelineUpload,
    RefreshSession,
    User,
    UserStatus,
    utcnow,
)
from app.security.cookies import set_color_mode_cookie
from app.security.csrf import (
    assert_csrf,
    clear_preauth_csrf_cookie,
    preauth_csrf_for_request,
    require_preauth_csrf,
    set_preauth_csrf_cookie,
)
from app.security.passwords import PasswordPolicyError
from app.services.accounts import (
    ProfileValues,
    change_password,
    security_page_values,
    update_profile,
)
from app.services.audit import AUDIT_PAGE_SIZE, list_audit_events, record_event
from app.services.auth_common import AuthenticationError, TokenFlowError, lock_administrator_action
from app.services.csv_uploads import MAX_CSV_UPLOAD_BYTES, inspection_from_upload, store_csv_upload
from app.services.databricks_compute import cancel_compute_observation, resume_compute_observation
from app.services.databricks_publication import release_publication_target
from app.services.databricks_start import start_databricks_compute_in_thread
from app.services.diagnostic_matrix import (
    accept_matrix_plan,
    create_matrix_plan,
    is_matrix_preview,
    launch_matrix_plan,
    owned_plan,
    plan_manifest,
)
from app.services.diagnostic_matrix_catalog import (
    DESTINATIONS,
    LABELS,
    PROVISION_CASES,
    SCENARIOS,
    selected_cases,
)
from app.services.diagnostic_reports import (
    REPORT_LABELS,
    child_display_facts,
    smoke_readback_summary,
    verified_child_runs,
)
from app.services.diagnostic_scratch import (
    cleanup_tracked_resource,
    create_scratch_preview,
    require_current_preview,
    scratch_approvals,
)
from app.services.directory import user_listing_values
from app.services.foundry_datasets import create_foundry_dataset
from app.services.invitations import (
    accept_invitation,
    create_invitation,
    get_valid_invitation,
    revoke_invitation,
)
from app.services.live_diagnostics import (
    ACTIVE_DIAGNOSTIC_STATUSES,
    DiagnosticRunBusy,
    active_diagnostic_run,
    create_diagnostic_run,
    deployment_diagnostic_run,
    format_readiness_report,
    list_diagnostic_resources,
    list_diagnostic_runs,
    owned_diagnostic_run,
    reconcile_stale_diagnostic_runs,
    request_diagnostic_cancel,
    resolve_diagnostic_resource,
)
from app.services.mailer import schedule_email_delivery
from app.services.password_reset import (
    complete_password_reset,
    get_valid_password_reset,
    request_password_reset,
)
from app.services.pipeline_preflight import (
    PipelineReadinessError,
    csv_source_schema_before_run,
    read_only_pipeline_preflight,
)
from app.services.pipeline_runs import (
    ACTIVE_STATUSES,
    ActiveRunError,
    RunConflictError,
    bind_legacy_postgres_creation,
    enqueue_run_result,
    events_after,
    find_browser_submission,
    owned_run,
    record_reconciliation_review,
    request_cancel,
    snapshot_from_definition,
)
from app.services.pipeline_tasks import schedule_pipeline_run
from app.services.pipelines import (
    latest_pipeline_runs,
    list_pipelines,
    pipelines_with_active_runs,
    rename_pipeline,
)
from app.services.rate_limit import check_rate_limit
from app.services.registration import (
    approve_self_registration,
    complete_self_registration,
    deny_self_registration,
    get_valid_registration_verification,
    request_self_registration,
)
from app.services.run_evidence import PublicationEvidence, publication_evidence, schema_evidence
from app.services.secrets import (
    ConnectionEditConflict,
    ConnectionNotConfiguredError,
    SecretStorageError,
    connection_edit_hints,
    connection_edit_revision,
    decrypt_user_credentials_for_run_with_revision,
    delete_user_secret,
    edit_saved_connection,
    list_user_secrets,
    require_secret_provider,
    store_user_credentials_if_changed,
    test_user_connection,
)
from app.services.sessions import (
    authenticate_trusted_identity,
    authenticate_user,
    create_session,
    revoke_all_sessions,
    revoke_session,
)
from app.services.submission_admission import SubmissionsPaused, submissions_paused
from app.services.user_roles import PromotionRejected, promote_user

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/ui/v1", tags=["react-ui"])


def require_api_csrf(
    auth: Auth,
    x_csrf_token: Annotated[str | None, Header()] = None,
) -> None:
    assert_csrf((x_csrf_token or "").strip(), auth.session.csrf_token)


_locator_adapter = TypeAdapter(Locator)


class LoginInput(BaseModel):
    email: str = Field(min_length=1, max_length=320)
    password: str = Field(min_length=1, max_length=512)
    csrf_token: str = Field(default="", max_length=256)
    next: str = "/pipeline"


class FederatedInput(BaseModel):
    csrf_token: str = Field(default="", max_length=256)
    next: str = "/pipeline"


class PreauthInput(BaseModel):
    csrf_token: str = Field(default="", max_length=256)


class RegisterInput(PreauthInput):
    email: str = Field(min_length=1, max_length=320)
    full_name: str = Field(default="", max_length=160)


class TokenPasswordInput(PreauthInput):
    token: str = Field(min_length=1, max_length=512)
    password: str = Field(default="", max_length=512)
    password_confirm: str = Field(default="", max_length=512)


class InvitationAcceptInput(PreauthInput):
    token: str = Field(min_length=1, max_length=512)
    full_name: str = Field(default="", max_length=160)
    password: str = Field(default="", max_length=512)
    password_confirm: str = Field(default="", max_length=512)


class ProfileInput(BaseModel):
    full_name: str = Field(default="", max_length=160)
    organization: str = Field(default="", max_length=160)
    job_title: str = Field(default="", max_length=160)
    phone: str = Field(default="", max_length=40)


class ThemeInput(BaseModel):
    color_mode: str = Field(pattern="^(light|dark)$")


class PasswordChangeInput(BaseModel):
    current_password: str = Field(min_length=1, max_length=512)
    new_password: str = Field(min_length=1, max_length=512)
    password_confirm: str = Field(min_length=1, max_length=512)


class ConnectionSaveInput(BaseModel):
    revision: str = ""
    changes: dict[str, str] = Field(default_factory=dict)
    clear_fields: set[str] = Field(default_factory=set)
    replace_all: bool = False


class ConnectionFieldOptionResponse(BaseModel):
    value: str
    label: str


class ConnectionFieldResponse(BaseModel):
    name: str
    label: str
    placeholder: str = ""
    default: str = ""
    input_type: str
    autocomplete: str = "off"
    required: bool
    options: list[ConnectionFieldOptionResponse] = Field(default_factory=list)
    present: bool


class ConnectionEditHintsResponse(BaseModel):
    present_fields: list[str]
    startup_policy: str = ""
    readable: bool = True
    entered_expiry: str = ""


class ConnectionResponse(BaseModel):
    provider: str
    label: str
    mark: str
    setup_hint: str
    fields: list[ConnectionFieldResponse]
    configured: bool
    revision: str
    status: str
    status_message: str
    checked_at: datetime | None = None
    runtime_status: str
    token_expires_at: datetime | None = None
    token_expiry_source: str
    edit_hints: ConnectionEditHintsResponse


class ConnectionListResponse(BaseModel):
    items: list[ConnectionResponse]


class PipelineSaveInput(BaseModel):
    id: str = ""
    guardrail_source_key: str = Field(default="", pattern=r"^(?:[0-9a-f]{64})?$")
    name: str = Field(min_length=1, max_length=120)
    source_provider: str = Field(min_length=1, max_length=32)
    destination_provider: str = Field(min_length=1, max_length=32)
    write_mode: str = Field(min_length=1, max_length=32)
    source_namespace: str = ""
    source_object: str = ""
    source_branch: str = ""
    destination_namespace: str = ""
    destination_object: str = ""
    destination_branch: str = ""
    destination_table_new: str = ""
    source_upload_id: str | None = None
    conflict_columns: str = ""
    column_type_overrides: dict[str, str] = Field(default_factory=dict)
    guardrail_actions: list[GuardrailAction] = Field(default_factory=list)
    primary_key_columns: str = ""
    auto_increment_primary_key: str = ""
    upsert_action: str = "ignore"


class StartRunInput(BaseModel):
    idempotency_key: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=16, max_length=64)
    ]
    # Set only after the person confirmed a second transfer of a running pipeline.
    allow_concurrent: bool = False


class InviteInput(BaseModel):
    email: str = Field(min_length=1, max_length=320)
    role_name: str = Field(default="user", min_length=1, max_length=80)


class DiagnosticStartInput(BaseModel):
    submission_key: str = Field(min_length=16, max_length=64)


class DiagnosticScratchPreviewInput(BaseModel):
    approval_id: str = Field(min_length=1, max_length=64)
    submission_key: str = Field(min_length=36, max_length=36)


class DiagnosticResourceResolveInput(BaseModel):
    confirm_reconciliation: bool = False


class DiagnosticMatrixPreviewInput(BaseModel):
    submission_key: str = Field(min_length=36, max_length=36)
    selection: Literal["full", "fanout", "remote"]
    reference: str = ""
    case_scope: Literal["all", "subset"] = "all"
    case_ids: list[str] = Field(default_factory=list, max_length=55)
    startup: bool = False
    provision: list[Literal["mss", "mcscop"]] = Field(default_factory=list, max_length=2)


class DiagnosticRunResponse(BaseModel):
    id: str
    status: str
    suite_version: str
    mode: str
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    cancel_requested_at: datetime | None = None
    deadline_at: datetime | None = None
    checks: list[dict[str, Any]]


class DiagnosticRunListResponse(BaseModel):
    items: list[DiagnosticRunResponse]
    active_run_id: str | None = None
    deployment_busy: bool


class DiagnosticStartResponse(BaseModel):
    run: DiagnosticRunResponse
    replayed: bool


class DiagnosticApprovalResponse(BaseModel):
    approval_id: str
    provider: str
    cleanup: str


class DiagnosticPreflightResponse(BaseModel):
    name: str
    status: str
    code: str = ""


class DiagnosticPreviewResponse(BaseModel):
    id: str
    status: str
    provider: str
    approval_id: str
    scenario_id: str
    expires_at: datetime
    source_label: str
    target_label: str
    rows_limit: int
    bytes_limit: int
    cleanup: str
    compute_label: str
    checks: list[DiagnosticPreflightResponse]
    expected_rows: int | None = None
    can_accept: bool
    can_run: bool
    accepted_run_id: str | None = None


class DiagnosticMatrixPlanResponse(BaseModel):
    id: str
    status: str
    expires_at: datetime
    accepted_run_id: str | None = None
    manifest: dict[str, Any]
    case_previews: list[dict[str, Any]]


class DiagnosticResourceResponse(BaseModel):
    id: str
    provider: str
    resource_kind: str
    state: str
    cleanup_status: str
    check_key: str
    target_label: str
    active_run: bool
    can_resolve: bool
    can_cleanup: bool


class DiagnosticChildResponse(BaseModel):
    id: str
    check_key: str
    status: str
    stage: str
    impact: str
    verification: str
    readback: str | None = None


class DiagnosticStateResponse(BaseModel):
    child_runs: list[DiagnosticChildResponse]

    items: list[DiagnosticRunResponse]
    active_run_id: str | None = None
    deployment_busy: bool
    approvals: list[DiagnosticApprovalResponse]
    selected_run: DiagnosticRunResponse | None = None
    resources: list[DiagnosticResourceResponse]
    preview: DiagnosticPreviewResponse | None = None
    matrix_plan: DiagnosticMatrixPlanResponse | None = None


class DiagnosticCatalogCaseResponse(BaseModel):
    key: str
    label: str
    source: str
    destination: str
    mode: str
    fanout: bool
    remote_references: list[str]


class DiagnosticCatalogResponse(BaseModel):
    selections: list[dict[str, str]]
    destinations: list[dict[str, str]]
    cases: list[DiagnosticCatalogCaseResponse]
    provisions: list[dict[str, str]]


class FoundryDatasetCreateInput(BaseModel):
    provider: Literal["mss", "mcscop"]
    parent_folder_rid: str = Field(min_length=1, max_length=160)
    name: str = Field(min_length=1, max_length=160)


class FoundryDatasetResponse(BaseModel):
    id: str
    provider: str
    dataset_rid: str
    name: str
    parent_folder_rid: str
    branch: str


class ComputeAttemptResponse(BaseModel):
    id: str
    status: str
    compute_kind: str
    last_state: str
    poll_count: int
    requested_at: datetime
    deadline_at: datetime
    checked_at: datetime | None
    completed_at: datetime | None
    error_code: str | None
    error_summary: str


class ComputeAttemptListResponse(BaseModel):
    items: list[ComputeAttemptResponse]


class ComputeStartResponse(BaseModel):
    outcome: str
    state: str
    kind: str


class AdminUserAction(BaseModel):
    action: Literal["approve", "deny", "toggle"]


class CsvUploadResponse(BaseModel):
    id: str
    filename: str
    size_bytes: int
    row_count: int
    column_count: int
    columns: list[dict[str, Any]]
    locator: dict[str, Any]
    guardrail_source_key: str


class SchemaColumnResponse(BaseModel):
    name: str
    data_type: str
    nullable: bool
    sensitivity_markers: list[str]


class ColumnMarkersResponse(BaseModel):
    column: str
    markers: list[str]


class InspectResponse(BaseModel):
    locator: dict[str, Any]
    columns: list[SchemaColumnResponse]
    primary_key: list[str]
    unique_constraints: list[list[str]]
    estimated_rows: str | None
    sensitivity_markers: list[str]
    column_sensitivity_markers: list[ColumnMarkersResponse]
    removed_columns: list[str]
    metadata_coverage: str
    schema_fingerprint: str | None
    sensitivity_fingerprint: str | None
    guardrail_source_key: str


class SensitiveFindingResponse(BaseModel):
    detector: str
    source: str
    column: str
    count: str | None
    review_key: str


class SensitiveFindingListResponse(BaseModel):
    items: list[SensitiveFindingResponse]


class PipelineLastRunResponse(BaseModel):
    id: str
    status: str
    queued_at: datetime
    finished_at: datetime | None
    error_summary: str


class PipelineRenameInput(BaseModel):
    name: str = Field(min_length=1, max_length=120)


class PipelineSummaryResponse(BaseModel):
    id: str
    name: str
    source_provider: str
    source_namespace: str
    source_object: str
    source_upload_id: str | None
    destination_provider: str
    destination_namespace: str
    destination_object: str
    destination_create: bool
    write_mode: str
    source_locator: dict[str, Any] | None
    destination_locator: dict[str, Any] | None
    write_policy: dict[str, Any] | None
    guardrail_actions: list[GuardrailAction]
    updated_at: datetime
    last_run: PipelineLastRunResponse | None
    has_active_run: bool


class PipelineResponse(BaseModel):
    pipeline: PipelineSummaryResponse


class PipelineListResponse(BaseModel):
    items: list[PipelineSummaryResponse]


class RunEventResponse(BaseModel):
    sequence: int
    occurred_at: datetime
    level: str
    stage: str
    message: str
    detail: dict[str, Any]


class RunEndpointResponse(BaseModel):
    provider: str
    object_label: str


class PipelineRunSummaryResponse(BaseModel):
    schema_evidence: dict[str, Any] | None = None
    publication: PublicationEvidence | None = None
    source_endpoint: RunEndpointResponse | None = None
    destination_endpoint: RunEndpointResponse | None = None

    id: str
    pipeline_id: str | None
    status: str
    stage: str
    attempt: int
    parent_run_id: str | None
    queued_at: datetime | None
    started_at: datetime | None
    finished_at: datetime | None
    source_rows: str
    source_rows_measured: bool
    source_bytes: str
    loaded_rows: str
    loaded_rows_measured: bool
    loaded_bytes: str
    error_code: str | None
    error_summary: str
    retryable: bool
    reconciliation_required: bool
    reconciliation_reviewed_at: datetime | None
    data_impact: str
    last_safe_stage: str
    source_manifest: dict[str, Any] | list[Any] | None
    destination_manifest: dict[str, Any] | list[Any] | None
    verification: dict[str, Any] | list[Any] | None
    guardrail: dict[str, Any] | list[Any] | None
    next_event_sequence: int
    events: list[RunEventResponse]


class PipelineRunResponse(BaseModel):
    run: PipelineRunSummaryResponse


class PipelineStartResponse(PipelineRunResponse):
    replayed: bool = False


class PipelineRunHistoryResponse(BaseModel):
    items: list[PipelineRunSummaryResponse]
    page: int
    pages: int
    total: int


class RunEventListResponse(BaseModel):
    items: list[RunEventResponse]


def _user_dto(user: User) -> dict[str, Any]:
    return {
        "id": user.id,
        "email": user.email_original,
        "full_name": user.full_name,
        "organization": user.organization,
        "job_title": user.job_title,
        "phone": user.phone,
        "status": user.status,
        "roles": sorted(user.role_names),
        "preferred_color_mode": user.preferred_color_mode,
        "email_verified": bool(user.email_verified_at),
    }


def _utc_timestamp(value: datetime | None) -> datetime | None:
    """SQL timestamps are stored as naive UTC. Give browser clients the offset."""
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _json_value(value: Any) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json", by_alias=True)
    if isinstance(value, tuple):
        return [_json_value(item) for item in value]
    if isinstance(value, list):
        return [_json_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    return value


def _safe_json(raw: str | None) -> dict[str, Any] | list[Any] | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if isinstance(parsed, (dict, list)):
        from app.connectors.redaction import redact_mapping

        def scrub(value: Any) -> Any:
            if isinstance(value, dict):
                return redact_mapping({key: scrub(item) for key, item in value.items()})
            if isinstance(value, list):
                return [scrub(item) for item in value]
            return value

        return scrub(parsed)
    return None


def _safe_json_object(raw: str | None) -> dict[str, Any] | None:
    value = _safe_json(raw)
    return value if isinstance(value, dict) else None


def _catalog_namespace(locator: dict[str, Any] | None, fallback: str) -> str:
    if locator and locator.get("kind") == "databricks_table":
        workspace, catalog, schema = (
            locator.get("workspace_id"),
            locator.get("catalog"),
            locator.get("schema"),
        )
        if isinstance(workspace, str) and isinstance(catalog, str) and isinstance(schema, str):
            return databricks_namespace_key(workspace, catalog, schema)
    return fallback


def _pipeline_dtos(db: Session, pipelines: list[PipelineDefinition]) -> list[dict[str, Any]]:
    ids = [item.id for item in pipelines]
    latest = latest_pipeline_runs(db, ids)
    active = pipelines_with_active_runs(db, ids)
    return [
        _pipeline_dto(item)
        | {
            "last_run": _last_run_dto(latest[item.id]) if item.id in latest else None,
            "has_active_run": item.id in active,
        }
        for item in pipelines
    ]


def _last_run_dto(run: PipelineRun) -> dict[str, Any]:
    return {
        "id": run.id,
        "status": run.status,
        "queued_at": _utc_timestamp(run.queued_at),
        "finished_at": _utc_timestamp(run.finished_at),
        "error_summary": run.error_summary or "",
    }


def _pipeline_dto(pipeline: PipelineDefinition) -> dict[str, Any]:
    source = _safe_json_object(pipeline.source_locator_json)
    destination = _safe_json_object(pipeline.destination_locator_json)
    return {
        "id": pipeline.id,
        "name": pipeline.name,
        "source_provider": pipeline.source_provider,
        "source_namespace": _catalog_namespace(source, pipeline.source_schema),
        "source_object": pipeline.source_table,
        "source_upload_id": pipeline.source_upload_id,
        "destination_provider": pipeline.destination_provider,
        "destination_namespace": _catalog_namespace(destination, pipeline.destination_schema),
        "destination_object": pipeline.destination_table,
        "destination_create": pipeline.destination_create,
        "write_mode": pipeline.write_mode,
        "source_locator": source,
        "destination_locator": destination,
        "write_policy": _safe_json(pipeline.write_policy_json),
        "guardrail_actions": _safe_json(pipeline.guardrail_actions_json) or [],
        "updated_at": _utc_timestamp(pipeline.updated_at),
    }


def _event_dto(event: PipelineRunEvent) -> dict[str, Any]:
    return {
        "sequence": event.sequence,
        "occurred_at": _utc_timestamp(event.occurred_at),
        "level": event.level,
        "stage": event.stage,
        "message": event.message,
        "detail": _safe_json(event.detail_json) or {},
    }


def _find_run_replay(
    db: Session,
    *,
    user_id: str,
    key: str,
    pipeline_id: str | None = None,
    retry_of: str | None = None,
) -> PipelineRun | None:
    try:
        return find_browser_submission(
            db, user_id=user_id, key=key, pipeline_id=pipeline_id, retry_of=retry_of
        )
    except RunConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def _run_start_response(db: Session, run: PipelineRun, *, replayed: bool) -> dict[str, Any]:
    return {
        "run": _run_dto(run, events_after(db, run=run, latest=True), db=db),
        "replayed": replayed,
    }


def _run_endpoint(
    snapshot: dict[str, Any], side: Literal["source", "destination"], db: Session, user_id: str
) -> RunEndpointResponse | None:
    provider = snapshot.get(f"{side}_provider")
    if not isinstance(provider, str):
        return None
    specification = next(
        (item for item in provider_specifications() if item.name == provider), None
    )
    if specification is None:
        return None
    try:
        locator = parse_locator(snapshot.get(side))
    except ValueError:
        return None

    if isinstance(locator, CsvUploadLocator):
        filename = db.scalar(
            select(PipelineUpload.filename).where(
                PipelineUpload.id == locator.upload_id, PipelineUpload.user_id == user_id
            )
        )
        label = filename or f"Upload {locator.upload_id}"
    elif isinstance(locator, DatabricksTableLocator):
        label = f"{locator.catalog}.{locator.schema_name}.{locator.table}"
    elif isinstance(locator, PostgresTableLocator):
        label = f"{locator.schema_name}.{locator.table}"
    elif isinstance(locator, FoundryDatasetFilesLocator):
        paths = locator.file_paths
        files = "All supported files" if paths == "all_supported" else ", ".join(paths)
        label = f"{locator.dataset_rid} · {locator.branch} · {files}"
    elif isinstance(locator, FoundryUploadLocator):
        label = f"{locator.dataset_rid} · {locator.branch} · {locator.file_name}"
    else:
        return None
    return RunEndpointResponse(
        provider=specification.capabilities.label, object_label=redact_text(label)
    )


def _run_dto(
    run: PipelineRun, events: list[PipelineRunEvent] | None = None, *, db: Session | None = None
) -> dict[str, Any]:
    source = _safe_json(run.source_manifest_json)
    destination = _safe_json(run.destination_manifest_json)
    verification = _safe_json(run.verification_json)
    # Only project browser labels from the run's frozen route. Never send the snapshot itself.
    snapshot = _safe_json_object(run.definition_snapshot_json) if db is not None else None
    return {
        "source_endpoint": _run_endpoint(snapshot, "source", db, run.user_id)
        if snapshot and db is not None
        else None,
        "destination_endpoint": _run_endpoint(snapshot, "destination", db, run.user_id)
        if snapshot and db is not None
        else None,
        "schema_evidence": schema_evidence(source, destination, verification)
        if db is not None
        else None,
        "publication": publication_evidence(db, run) if db is not None else None,
        "id": run.id,
        "pipeline_id": run.pipeline_definition_id,
        "status": run.status,
        "stage": run.stage,
        "attempt": run.attempt,
        "parent_run_id": run.parent_run_id,
        "queued_at": _utc_timestamp(run.queued_at),
        "started_at": _utc_timestamp(run.started_at),
        "finished_at": _utc_timestamp(run.finished_at),
        "source_rows": str(run.source_rows),
        "source_rows_measured": run.source_rows_measured,
        "source_bytes": str(run.source_bytes),
        "loaded_rows": str(run.loaded_rows),
        "loaded_rows_measured": run.loaded_rows_measured,
        "loaded_bytes": str(run.loaded_bytes),
        "error_code": run.error_code,
        "error_summary": run.error_summary or "",
        "retryable": run.retryable,
        "reconciliation_required": run.reconciliation_required,
        "reconciliation_reviewed_at": _utc_timestamp(run.reconciliation_reviewed_at),
        "data_impact": run.data_impact or "",
        "last_safe_stage": run.last_safe_stage or "",
        "source_manifest": source,
        "destination_manifest": destination,
        "verification": verification,
        "guardrail": _safe_json(run.guardrail_json),
        "next_event_sequence": run.next_event_sequence,
        "events": [_event_dto(item) for item in events or []],
    }


def _operation_error_detail(exc: Exception) -> str:
    """Return a readable message without Pydantic's input echo or documentation links."""
    if isinstance(exc, ConnectorError):
        return exc.summary
    if isinstance(exc, ValidationError):
        messages = []
        for error in exc.errors(include_url=False, include_input=False):
            cause = error.get("ctx", {}).get("error")
            field = str(error["loc"][-1]).replace("_", " ") if error["loc"] else ""
            if isinstance(cause, ValueError):
                messages.append(str(cause))
            elif field:
                messages.append(f"{field[:1].upper()}{field[1:]}: {error['msg']}.")
            else:
                messages.append(f"{error['msg']}.")
        return " ".join(dict.fromkeys(messages))
    return str(exc)


def _connection_dto(db: Session, user: User, settings) -> list[dict[str, Any]]:
    result = []
    for specification, secret in list_user_secrets(db, user, settings):
        edit_hints = connection_edit_hints(settings, secret)
        fields = []
        for field in specification.fields:
            labels = dict(field.option_labels) if field.option_labels else {}
            fields.append(
                {
                    "name": field.name,
                    "label": field.label,
                    "placeholder": field.placeholder,
                    "default": field.default,
                    "input_type": field.input_type,
                    "autocomplete": field.autocomplete,
                    "required": field.required,
                    "options": [
                        {"value": value, "label": labels.get(value, value)}
                        for value in field.options
                    ],
                    "present": field.name in edit_hints.present_fields,
                }
            )
        result.append(
            {
                "provider": specification.name,
                "label": specification.label,
                "mark": specification.mark,
                "setup_hint": specification.setup_hint,
                "fields": fields,
                "configured": secret is not None,
                "revision": connection_edit_revision(secret) if secret else "",
                "status": secret.validation_status if secret else "not_configured",
                "status_message": secret.validation_message if secret else "",
                "checked_at": _utc_timestamp(secret.validated_at if secret else None),
                "runtime_status": secret.runtime_status if secret else "",
                "token_expires_at": _utc_timestamp(secret.token_expires_at if secret else None),
                "token_expiry_source": secret.token_expiry_source if secret else "unknown",
                "edit_hints": {
                    "present_fields": sorted(edit_hints.present_fields),
                    "startup_policy": edit_hints.startup_policy,
                    "readable": edit_hints.readable,
                    "entered_expiry": edit_hints.entered_expiry,
                },
            }
        )
    return result


@router.get("/session")
def session_bootstrap(request: Request, auth: OptionalAuth, settings: SettingsDep):
    if auth:
        identity = _user_dto(auth.user)
        csrf = auth.session.csrf_token
        result = {
            "authenticated": True,
            "user": identity,
            "csrf_token": csrf,
            "api_base": mounted_path(request, "/api/ui/v1"),
            "mount_path": mounted_path(request, "/").rstrip("/"),
            "authentication_mode": settings.authentication_mode,
            "features": {
                "registration": True,
                "local_password": settings.authentication_mode == "local_password",
                "demo": settings.is_demo_mode,
            },
        }
    else:
        csrf = preauth_csrf_for_request(request, settings)
        result = {
            "authenticated": False,
            "user": None,
            "csrf_token": csrf,
            "api_base": mounted_path(request, "/api/ui/v1"),
            "mount_path": mounted_path(request, "/").rstrip("/"),
            "authentication_mode": settings.authentication_mode,
            "features": {
                "registration": True,
                "local_password": settings.authentication_mode == "local_password",
                "demo": settings.is_demo_mode,
            },
        }
    response = JSONResponse(result, headers={"Cache-Control": "no-store"})
    if not auth:
        set_preauth_csrf_cookie(response, request, csrf, settings)
    return response


@router.get("/auth/preauth")
def auth_preauth_proof(request: Request, settings: SettingsDep):
    csrf = preauth_csrf_for_request(request, settings)
    response = JSONResponse({"csrf_token": csrf}, headers={"Cache-Control": "no-store"})
    set_preauth_csrf_cookie(response, request, csrf, settings)
    return response


@router.post("/auth/login")
def login(
    body: LoginInput,
    request: Request,
    db: DbSession,
    settings: SettingsDep,
):
    require_preauth_csrf(request, body.csrf_token, settings)
    if settings.authentication_mode != "local_password":
        raise HTTPException(status_code=403, detail="Password sign-in is disabled.")
    check_rate_limit(
        db,
        settings,
        request,
        scope="login",
        source_limit=settings.rate_limit_login_per_source,
        account_limit=settings.rate_limit_login_per_account,
        account_key=body.email,
    )
    try:
        user = authenticate_user(db, settings, body.email, body.password, request)
        tokens = create_session(
            db,
            settings,
            user,
            request,
            expected_security_version=user.security_version,
        )
    except (AuthenticationError, ValueError) as exc:
        log_event(
            log,
            "auth.login.rejected",
            outcome="rejected",
            error_code="auth_invalid",
            reference_id=request.state.support_reference,
            operation="password_login",
            exception_type=type(exc).__name__,
        )
        raise HTTPException(
            status_code=401, detail="Unable to sign in with those credentials."
        ) from exc
    log_event(
        log,
        "auth.login.completed",
        outcome="success",
        reference_id=request.state.support_reference,
        user_id=user.id,
        operation="password_login",
    )
    response = JSONResponse(
        {"user": _user_dto(user), "next": safe_next_path(body.next)},
        headers={"Cache-Control": "no-store"},
    )
    set_auth_cookies(response, tokens, settings, request)
    set_color_mode_cookie(
        response, request=request, settings=settings, color_mode=user.preferred_color_mode
    )
    clear_preauth_csrf_cookie(response, request, settings)
    return response


@router.post("/auth/federated")
def federated_login(
    body: FederatedInput,
    request: Request,
    db: DbSession,
    settings: SettingsDep,
):
    require_preauth_csrf(request, body.csrf_token, settings)
    check_rate_limit(
        db,
        settings,
        request,
        scope="federated_login",
        source_limit=settings.rate_limit_login_per_source,
        account_limit=settings.rate_limit_login_per_account,
        account_key="",
    )
    try:
        user = authenticate_trusted_identity(db, settings, request)
        tokens = create_session(
            db, settings, user, request, expected_security_version=user.security_version
        )
    except (AuthenticationError, ValueError) as exc:
        log_event(
            log,
            "auth.federated.rejected",
            outcome="rejected",
            error_code="auth_invalid",
            reference_id=request.state.support_reference,
            operation="federated_login",
            exception_type=type(exc).__name__,
        )
        raise HTTPException(
            status_code=401, detail="Federated sign-in could not be verified."
        ) from exc
    log_event(
        log,
        "auth.federated.completed",
        outcome="success",
        reference_id=request.state.support_reference,
        user_id=user.id,
        operation="federated_login",
    )
    response = JSONResponse(
        {"user": _user_dto(user), "next": safe_next_path(body.next)},
        headers={"Cache-Control": "no-store"},
    )
    set_auth_cookies(response, tokens, settings, request)
    set_color_mode_cookie(
        response, request=request, settings=settings, color_mode=user.preferred_color_mode
    )
    clear_preauth_csrf_cookie(response, request, settings)
    return response


@router.post("/auth/logout")
def logout(request: Request, db: DbSession, settings: SettingsDep, auth: OptionalAuth):
    if auth:
        from app.security.csrf import assert_csrf

        assert_csrf(request.headers.get("x-csrf-token", ""), auth.session.csrf_token)
        revoke_session(db, auth.session, actor=auth.user, request=request)
    response = JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})
    clear_auth_cookies(response, settings, request)
    clear_preauth_csrf_cookie(response, request, settings)
    return response


@router.post("/auth/register", status_code=202)
async def register(
    body: RegisterInput,
    request: Request,
    db: DbSession,
    settings: SettingsDep,
    background_tasks: BackgroundTasks,
):
    require_preauth_csrf(request, body.csrf_token, settings)
    from app.services.directory import (
        DirectoryEligibilityError,
        DirectoryUnavailableError,
        validate_directory_email,
    )

    check_rate_limit(
        db,
        settings,
        request,
        scope="registration",
        source_limit=settings.rate_limit_registration_per_source,
        account_limit=settings.rate_limit_registration_per_account,
        account_key=body.email,
    )
    try:
        record = await validate_directory_email(body.email, settings)
        request_self_registration(
            db,
            settings,
            email=body.email,
            full_name=body.full_name or (record.display_name if record else ""),
            request=request,
        )
    except (DirectoryUnavailableError, DirectoryEligibilityError, ValueError) as exc:
        service_unavailable = isinstance(exc, DirectoryUnavailableError)
        log_event(
            log,
            "auth.registration.rejected",
            outcome="failed",
            error_code="auth_account_unavailable" if service_unavailable else "auth_invalid",
            reference_id=request.state.support_reference,
            operation="registration_request",
            exception_type=type(exc).__name__,
        )
        if service_unavailable:
            raise HTTPException(
                status_code=503, detail="The eligibility service is unavailable."
            ) from exc
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    schedule_email_delivery(background_tasks, settings)
    return {"message": "If the address is eligible, a verification message will be sent."}


@router.post("/auth/verify")
def verify_registration(
    body: TokenPasswordInput,
    request: Request,
    db: DbSession,
    settings: SettingsDep,
    background_tasks: BackgroundTasks,
):
    require_preauth_csrf(request, body.csrf_token, settings)
    check_rate_limit(
        db,
        settings,
        request,
        scope="registration_verify",
        source_limit=settings.rate_limit_registration_per_source,
    )
    if settings.authentication_mode == "local_password" and body.password != body.password_confirm:
        raise HTTPException(status_code=422, detail="Passwords do not match.")
    try:
        get_valid_registration_verification(db, settings, body.token)
        user = complete_self_registration(
            db, settings, raw_token=body.token, password=body.password, request=request
        )
    except PasswordPolicyError as exc:
        # The link itself is valid and stays usable.
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (TokenFlowError, ValueError) as exc:
        log_event(
            log,
            "auth.registration_verification.rejected",
            outcome="rejected",
            error_code="auth_link_invalid",
            reference_id=request.state.support_reference,
            operation="registration_verification",
            exception_type=type(exc).__name__,
        )
        raise HTTPException(
            status_code=400, detail="This verification link is invalid or expired."
        ) from exc
    schedule_email_delivery(background_tasks, settings)
    return {"verified": bool(user.email_verified_at), "status": user.status}


@router.post("/auth/password/forgot")
def forgot_password(
    body: RegisterInput,
    request: Request,
    db: DbSession,
    settings: SettingsDep,
    background_tasks: BackgroundTasks,
):
    require_preauth_csrf(request, body.csrf_token, settings)
    if settings.authentication_mode != "local_password":
        raise HTTPException(status_code=404, detail="Password reset is not available.")
    check_rate_limit(
        db,
        settings,
        request,
        scope="reset",
        source_limit=settings.rate_limit_reset_per_source,
        account_limit=settings.rate_limit_reset_per_account,
        account_key=body.email,
    )
    request_password_reset(db, settings, body.email, request)
    schedule_email_delivery(background_tasks, settings)
    return {
        "message": "If the account exists and can sign in with a password, a reset link was sent."
    }


@router.post("/auth/password/reset")
def reset_password(
    body: TokenPasswordInput,
    request: Request,
    db: DbSession,
    settings: SettingsDep,
    background_tasks: BackgroundTasks,
):
    require_preauth_csrf(request, body.csrf_token, settings)
    check_rate_limit(
        db,
        settings,
        request,
        scope="reset_complete",
        source_limit=settings.rate_limit_reset_per_source,
    )
    if settings.authentication_mode == "local_password" and body.password != body.password_confirm:
        raise HTTPException(status_code=422, detail="Passwords do not match.")
    try:
        get_valid_password_reset(db, settings, body.token)
        complete_password_reset(
            db, settings, raw_token=body.token, password=body.password, request=request
        )
    except PasswordPolicyError as exc:
        # The link itself is valid and stays usable.
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (TokenFlowError, ValueError) as exc:
        log_event(
            log,
            "auth.password_reset.rejected",
            outcome="rejected",
            error_code="auth_link_invalid",
            reference_id=request.state.support_reference,
            operation="password_reset",
            exception_type=type(exc).__name__,
        )
        raise HTTPException(
            status_code=400, detail="This reset link is invalid or expired."
        ) from exc
    schedule_email_delivery(background_tasks, settings)
    return {"reset": True}


@router.post("/auth/invitations/accept")
def accept_invite(
    body: InvitationAcceptInput,
    request: Request,
    db: DbSession,
    settings: SettingsDep,
    background_tasks: BackgroundTasks,
):
    require_preauth_csrf(request, body.csrf_token, settings)
    check_rate_limit(
        db,
        settings,
        request,
        scope="invitation_accept",
        source_limit=settings.rate_limit_registration_per_source,
    )
    if settings.authentication_mode == "local_password" and body.password != body.password_confirm:
        raise HTTPException(status_code=422, detail="Passwords do not match.")
    try:
        get_valid_invitation(db, settings, body.token)
        accept_invitation(
            db,
            settings,
            raw_token=body.token,
            password=body.password,
            full_name=body.full_name,
            request=request,
        )
    except PasswordPolicyError as exc:
        # The link itself is valid and stays usable.
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (TokenFlowError, ValueError) as exc:
        log_event(
            log,
            "auth.invitation.rejected",
            outcome="rejected",
            error_code="auth_link_invalid",
            reference_id=request.state.support_reference,
            operation="invitation_accept",
            exception_type=type(exc).__name__,
        )
        raise HTTPException(
            status_code=400, detail="This invitation is invalid or expired."
        ) from exc
    schedule_email_delivery(background_tasks, settings)
    return {"accepted": True}


@router.get("/account")
def read_account(auth: Auth, settings: SettingsDep):
    return {
        "user": _user_dto(auth.user),
        "local_password": settings.authentication_mode == "local_password",
    }


@router.patch("/account", dependencies=[Depends(require_api_csrf)])
def update_account(body: ProfileInput, request: Request, auth: Auth, db: DbSession):
    user = update_profile(
        db,
        user=auth.user,
        values=ProfileValues(**body.model_dump()),
        request=request,
    )
    return {"user": _user_dto(user)}


@router.put("/account/theme", dependencies=[Depends(require_api_csrf)])
def update_theme(
    body: ThemeInput, request: Request, auth: Auth, db: DbSession, settings: SettingsDep
):
    auth.user.preferred_color_mode = body.color_mode
    db.commit()
    response = JSONResponse({"color_mode": body.color_mode}, headers={"Cache-Control": "no-store"})
    set_color_mode_cookie(response, request=request, settings=settings, color_mode=body.color_mode)
    return response


@router.post("/account/password", dependencies=[Depends(require_api_csrf)])
def update_password(
    body: PasswordChangeInput,
    request: Request,
    auth: Auth,
    db: DbSession,
    settings: SettingsDep,
    background_tasks: BackgroundTasks,
):
    if settings.authentication_mode != "local_password":
        raise HTTPException(status_code=403, detail="Password changes are disabled.")
    if body.new_password != body.password_confirm:
        raise HTTPException(status_code=422, detail="New passwords do not match.")
    try:
        change_password(
            db,
            settings,
            user=auth.user,
            current_password=body.current_password,
            new_password=body.new_password,
            request=request,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    schedule_email_delivery(background_tasks, settings)
    response = JSONResponse({"changed": True}, headers={"Cache-Control": "no-store"})
    clear_auth_cookies(response, settings, request)
    return response


@router.get("/account/sessions")
def account_sessions(auth: Auth, db: DbSession):
    sessions = db.scalars(
        select(RefreshSession)
        .where(RefreshSession.user_id == auth.user.id, RefreshSession.revoked_at.is_(None))
        .order_by(RefreshSession.last_seen_at.desc())
        .limit(100)
    ).all()
    return {
        "items": [
            {
                "id": item.id,
                "current": item.id == auth.session.id,
                "user_agent": item.user_agent,
                "source_ip": item.source_ip,
                "last_seen_at": _utc_timestamp(item.last_seen_at),
                "expires_at": _utc_timestamp(item.idle_expires_at),
            }
            for item in sessions
        ]
    }


@router.delete("/account/sessions/{session_id}", dependencies=[Depends(require_api_csrf)])
def revoke_account_session(session_id: str, request: Request, auth: Auth, db: DbSession):
    session = db.get(RefreshSession, session_id)
    if session is None or session.user_id != auth.user.id:
        raise HTTPException(status_code=404, detail="Session not found.")
    revoke_session(db, session, actor=auth.user, request=request)
    return {"revoked": True}


@router.get("/account/activity")
def account_activity(auth: Auth, db: DbSession, settings: SettingsDep):
    values = security_page_values(db, auth.user, settings)
    return {
        "items": [
            {
                "id": event.id,
                "event_type": event.event_type,
                "outcome": event.outcome,
                "occurred_at": _utc_timestamp(event.occurred_at),
                "request_id": event.request_id,
            }
            for event in values["events"]
        ]
    }


@router.get("/connections", response_model=ConnectionListResponse)
def connections(auth: Auth, db: DbSession, settings: SettingsDep):
    return {"items": _connection_dto(db, auth.user, settings)}


@router.put(
    "/connections/{provider}",
    dependencies=[Depends(require_api_csrf)],
    response_model=ConnectionListResponse,
)
def save_connection(
    provider: str,
    body: ConnectionSaveInput,
    request: Request,
    auth: Auth,
    db: DbSession,
    settings: SettingsDep,
):
    try:
        specification = require_secret_provider(provider, settings)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Connection provider is unavailable.") from exc
    fields = {item.name for item in specification.fields}
    changes = {
        key: str(value) for key, value in body.changes.items() if key in fields and value != ""
    }
    try:
        if body.revision:
            result = edit_saved_connection(
                db,
                settings,
                user=auth.user,
                provider=provider,
                revision=body.revision,
                changes=changes,
                clear_fields=body.clear_fields,
                replace_all=body.replace_all,
                request=request,
            )
            requires_test = result.requires_test
        else:
            if body.clear_fields:
                raise ValueError("A new connection cannot clear saved fields.")
            result = store_user_credentials_if_changed(
                db,
                settings,
                user=auth.user,
                provider=provider,
                credentials=changes,
                request=request,
            )
            requires_test = result.changed
    except ConnectionEditConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SecretStorageError as exc:
        log_event(
            log,
            "connection.save.failed",
            outcome="failed",
            error_code="connection_storage_unavailable",
            reference_id=request.state.support_reference,
            user_id=auth.user.id,
            provider=provider,
            operation="save_credentials",
            exception_type=type(exc).__name__,
        )
        raise HTTPException(
            status_code=503, detail="The saved connection could not be read or stored."
        ) from exc
    except (ValueError, PermissionError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if requires_test:
        try:
            test_user_connection(
                db, user=auth.user, provider=provider, settings=settings, request=request
            )
        except (SecretStorageError, ConnectorError, ValueError) as exc:
            log_event(
                log,
                "connection.save_test.failed",
                outcome="failed",
                error_code="connection_test_unavailable",
                reference_id=request.state.support_reference,
                user_id=auth.user.id,
                provider=provider,
                operation="save_and_test_credentials",
                exception_type=type(exc).__name__,
            )
            raise HTTPException(
                status_code=503,
                detail="The credentials were saved, but the connection test could not finish.",
            ) from exc
    return {"items": _connection_dto(db, auth.user, settings)}


@router.post("/connections/{provider}/test", dependencies=[Depends(require_api_csrf)])
def test_connection(
    provider: str, request: Request, auth: Auth, db: DbSession, settings: SettingsDep
):
    try:
        secret = test_user_connection(
            db, user=auth.user, provider=provider, settings=settings, request=request
        )
    except ConnectionNotConfiguredError as exc:
        raise HTTPException(status_code=404, detail="This connection is not configured.") from exc
    except SecretStorageError as exc:
        raise HTTPException(
            status_code=503, detail="The saved connection could not be read."
        ) from exc
    except (ValueError, ConnectorError) as exc:
        raise HTTPException(status_code=422, detail="The connection test did not succeed.") from exc
    return {
        "provider": provider,
        "status": secret.validation_status,
        "message": secret.validation_message,
        "checked_at": _utc_timestamp(secret.validated_at),
        "runtime_status": secret.runtime_status,
    }


@router.delete("/connections/{provider}", dependencies=[Depends(require_api_csrf)])
def remove_connection(
    provider: str, request: Request, auth: Auth, db: DbSession, settings: SettingsDep
):
    try:
        deleted = delete_user_secret(
            db, user=auth.user, provider=provider, request=request, settings=settings
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Connection provider is unavailable.") from exc
    return {"deleted": deleted}


@router.get("/connections/databricks/compute-attempts", response_model=ComputeAttemptListResponse)
def databricks_compute_attempts(auth: Auth, db: DbSession):
    attempts = db.scalars(
        select(DatabricksComputeAttempt)
        .where(DatabricksComputeAttempt.user_id == auth.user.id)
        .order_by(DatabricksComputeAttempt.requested_at.desc())
        .limit(5)
    ).all()
    return {
        "items": [
            {
                "id": attempt.id,
                "status": attempt.status,
                "compute_kind": attempt.compute_kind,
                "last_state": attempt.last_state,
                "poll_count": attempt.poll_count,
                "requested_at": _utc_timestamp(attempt.requested_at),
                "deadline_at": _utc_timestamp(attempt.deadline_at),
                "checked_at": _utc_timestamp(attempt.checked_at),
                "completed_at": _utc_timestamp(attempt.completed_at),
                "error_code": attempt.error_code,
                "error_summary": attempt.error_summary,
            }
            for attempt in attempts
        ]
    }


@router.post(
    "/connections/databricks/compute/start",
    dependencies=[Depends(require_api_csrf)],
    response_model=ComputeStartResponse,
)
async def start_databricks_compute(request: Request, auth: Auth, settings: SettingsDep):
    try:
        require_secret_provider("databricks", settings)
        outcome = await run_owned_sync(
            request,
            start_databricks_compute_in_thread,
            settings,
            auth.user.id,
            getattr(request.state, "request_id", ""),
            getattr(request.state, "support_reference", ""),
        )
    except (ConnectorError, ValueError, SecretStorageError) as exc:
        detail = (
            exc.summary
            if isinstance(exc, ConnectorError)
            else "Save and test the Databricks connection before starting compute."
        )
        raise HTTPException(status_code=422, detail=detail) from exc
    return outcome


@router.post(
    "/connections/databricks/compute/{attempt_id}/cancel", dependencies=[Depends(require_api_csrf)]
)
def cancel_databricks_compute(attempt_id: str, auth: Auth, db: DbSession):
    return {
        "cancelled": cancel_compute_observation(db, user_id=auth.user.id, attempt_id=attempt_id)
    }


@router.post(
    "/connections/databricks/compute/{attempt_id}/resume", dependencies=[Depends(require_api_csrf)]
)
def resume_databricks_compute(attempt_id: str, auth: Auth, db: DbSession):
    outcome = resume_compute_observation(db, user_id=auth.user.id, attempt_id=attempt_id)
    if outcome is None:
        raise HTTPException(status_code=404, detail="No resumable compute observation was found.")
    return {"outcome": outcome}


@router.post(
    "/foundry/datasets",
    dependencies=[Depends(require_api_csrf)],
    response_model=FoundryDatasetResponse,
    status_code=201,
)
async def create_foundry_dataset_api(
    body: FoundryDatasetCreateInput,
    request: Request,
    auth: Auth,
    settings: SettingsDep,
):
    try:
        created = await run_owned_sync(
            request,
            with_user_session,
            settings,
            auth.user.id,
            lambda thread_db, user: create_foundry_dataset(
                thread_db,
                settings,
                user=user,
                provider=body.provider,
                parent_folder_rid=body.parent_folder_rid,
                name=body.name,
                request=request,
                writer_policy=lambda provider: writer_enabled(provider, settings=settings),
            ),
        )
    except (ConnectorError, ValueError) as exc:
        detail = _operation_error_detail(exc)
        raise HTTPException(status_code=422, detail=detail) from exc
    return {
        "id": created.id,
        "provider": created.provider,
        "dataset_rid": created.dataset_rid,
        "name": created.name,
        "parent_folder_rid": created.parent_folder_rid,
        "branch": created.branch,
    }


@router.get("/providers")
def providers(auth: Auth, db: DbSession, settings: SettingsDep):
    connection_statuses = {
        specification.name: secret.validation_status if secret else "not_configured"
        for specification, secret in list_user_secrets(db, auth.user, settings)
    }
    values = []
    for spec in provider_specifications():
        caps = spec.capabilities
        values.append(
            {
                "provider": caps.provider,
                "label": caps.label,
                "technology": caps.technology,
                "mark": caps.mark,
                "source": caps.source,
                "destination": caps.destination,
                "write_modes": list(caps.write_modes),
                "namespaces_label": caps.namespaces_label,
                "objects_label": caps.objects_label,
                "writer_enabled": writer_enabled(caps.provider, settings=settings),
                "schema_inspection": caps.schema_inspection,
                "dataset_creation": caps.dataset_creation,
                "limitations": list(caps.limitations),
                "connection_status": "not_required"
                if caps.provider == "csv"
                else connection_statuses.get(caps.provider, "not_configured"),
            }
        )
    return {"items": values}


def _catalog_runner(request: Request):
    runtime = getattr(request.state, "execution", None)
    if runtime is None:
        raise HTTPException(status_code=503, detail="The application runtime is unavailable.")
    from app.infrastructure.catalog_factory import build_catalog_runner

    return build_catalog_runner(runtime)


def _actor(auth: Any, request: Request) -> ActorContext:
    meta = request_metadata(request.state.settings, request)
    return ActorContext(user_id=auth.user.id, request_id=meta.request_id, source_ip=meta.source_ip)


@router.get("/catalog/{provider}/namespaces")
async def catalog_namespaces(provider: str, request: Request, auth: Auth):
    values = await run_owned_sync(
        request,
        _catalog_runner(request),
        _actor(auth, request),
        lambda catalog: catalog.list_namespaces(provider),
    )
    return {"items": [_json_value(item) for item in values]}


@router.get("/catalog/{provider}/objects")
async def catalog_objects(provider: str, namespace: str, request: Request, auth: Auth):
    page = await run_owned_sync(
        request,
        _catalog_runner(request),
        _actor(auth, request),
        lambda catalog: catalog.list_objects(provider, namespace),
    )
    return {"items": [_json_value(item) for item in page.items], "cursor": page.cursor}


class InspectInput(BaseModel):
    locator: dict[str, Any]


class ScanInput(BaseModel):
    locator: dict[str, Any]
    source_upload_id: str = ""


def _expected_guardrail_source_key(
    provider: str,
    locator: Locator | None,
    *,
    namespace: str = "",
    object_name: str = "",
    upload_id: str = "",
    owner_id: str = "",
) -> str:
    provider = provider.casefold()
    if provider == "databricks" and locator is not None:
        return databricks_guardrail_source_key(locator, owner_id=owner_id)
    if provider == "csv":
        selected_upload_id = upload_id or getattr(locator, "upload_id", "")
        return guardrail_source_key("csv", upload_id=selected_upload_id)
    if isinstance(locator, PostgresTableLocator):
        namespace, object_name = locator.schema_name, locator.table
    elif isinstance(locator, FoundryDatasetFilesLocator):
        namespace = locator.dataset_rid
        object_name = (
            ", ".join(locator.file_paths)
            if isinstance(locator.file_paths, list)
            else "all_supported"
        )
    return guardrail_source_key(provider, namespace, object_name, upload_id)


@router.post(
    "/catalog/{provider}/inspect",
    dependencies=[Depends(require_api_csrf)],
    response_model=InspectResponse,
)
async def inspect_catalog_object(provider: str, body: InspectInput, request: Request, auth: Auth):
    try:
        locator = _locator_adapter.validate_python(body.locator)
    except Exception as exc:
        raise HTTPException(
            status_code=422, detail="The selected object reference is invalid."
        ) from exc
    schema = await run_owned_sync(
        request,
        _catalog_runner(request),
        _actor(auth, request),
        lambda catalog: catalog.inspect_object(provider, locator),
    )
    return {
        "locator": _json_value(schema.locator),
        "columns": [
            {
                "name": column.name,
                "data_type": column.data_type,
                "nullable": column.nullable,
                "sensitivity_markers": list(column.sensitivity_markers),
            }
            for column in schema.columns
        ],
        "primary_key": list(schema.primary_key),
        "unique_constraints": [list(item) for item in schema.unique_constraints],
        "estimated_rows": str(schema.estimated_rows) if schema.estimated_rows is not None else None,
        "sensitivity_markers": list(schema.sensitivity_markers),
        "column_sensitivity_markers": [
            {"column": name, "markers": list(markers)}
            for name, markers in schema.column_sensitivity_markers
        ],
        "removed_columns": list(schema.removed_columns),
        "metadata_coverage": schema.metadata_coverage,
        "schema_fingerprint": schema.schema_fingerprint,
        "sensitivity_fingerprint": schema.sensitivity_fingerprint,
        "guardrail_source_key": _expected_guardrail_source_key(
            provider,
            schema.locator,
            owner_id=auth.user.id,
        ),
    }


@router.post(
    "/catalog/{provider}/scan",
    dependencies=[Depends(require_api_csrf)],
    response_model=SensitiveFindingListResponse,
)
async def scan_catalog_object(provider: str, body: ScanInput, request: Request, auth: Auth):
    try:
        locator = _locator_adapter.validate_python(body.locator)
    except Exception as exc:
        raise HTTPException(
            status_code=422, detail="The selected object reference is invalid."
        ) from exc
    findings = await run_owned_sync(
        request,
        _catalog_runner(request),
        _actor(auth, request),
        lambda catalog: catalog.scan_sensitive_content(
            provider, locator, source_upload_id=body.source_upload_id
        ),
    )
    return {
        "items": [
            {
                "detector": str(item.get("detector") or ""),
                "source": str(item.get("source") or "Content scan"),
                "column": str(item.get("column") or ""),
                "count": str(item["count"]) if item.get("count") is not None else None,
                "review_key": str(item.get("review_key") or ""),
            }
            for item in findings
        ]
    }


@router.post(
    "/uploads/csv", dependencies=[Depends(require_api_csrf)], response_model=CsvUploadResponse
)
async def upload_csv(
    request: Request,
    auth: Auth,
    db: DbSession,
    file: UploadFile = File(...),
):
    content = b""
    try:
        content = await file.read(MAX_CSV_UPLOAD_BYTES + 1)
        if len(content) > MAX_CSV_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="CSV files must be 5 MiB or smaller.")
        upload, inspection = store_csv_upload(
            db,
            user=auth.user,
            filename=file.filename or "upload.csv",
            content_type=file.content_type or "text/csv",
            content=content,
            request=request,
        )
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        await file.close()
    locator = {
        "kind": "csv_upload",
        "upload_id": upload.id,
        "checksum_sha256": upload.checksum_sha256,
    }
    return CsvUploadResponse(
        id=upload.id,
        filename=inspection.filename,
        size_bytes=inspection.size_bytes,
        row_count=inspection.row_count,
        column_count=len(inspection.columns),
        columns=[
            {key: value for key, value in asdict(column).items() if key != "example"}
            for column in inspection.columns
        ],
        locator=locator,
        guardrail_source_key=_expected_guardrail_source_key(
            "csv", None, upload_id=upload.id, owner_id=auth.user.id
        ),
    )


@router.get("/uploads/csv/{upload_id}")
def get_csv_upload(upload_id: str, auth: Auth, db: DbSession):
    upload = db.scalar(
        select(PipelineUpload).where(
            PipelineUpload.id == upload_id, PipelineUpload.user_id == auth.user.id
        )
    )
    if upload is None or (upload.storage_key or "").startswith("diagnostic-smoke:"):
        raise HTTPException(status_code=404, detail="CSV upload not found.")
    try:
        inspection = inspection_from_upload(upload)
    except CsvTimestampPrecisionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "id": upload.id,
        "filename": inspection.filename,
        "size_bytes": inspection.size_bytes,
        "row_count": inspection.row_count,
        "columns": [
            {key: value for key, value in asdict(column).items() if key != "example"}
            for column in inspection.columns
        ],
        "locator": {
            "kind": "csv_upload",
            "upload_id": upload.id,
            "checksum_sha256": upload.checksum_sha256,
        },
        "guardrail_source_key": _expected_guardrail_source_key(
            "csv", None, upload_id=upload.id, owner_id=auth.user.id
        ),
    }


@router.get("/pipelines", response_model=PipelineListResponse)
def pipelines(auth: Auth, db: DbSession):
    items = list_pipelines(db, auth.user)
    return {"items": _pipeline_dtos(db, items)}


@router.post(
    "/pipelines", dependencies=[Depends(require_api_csrf)], response_model=PipelineResponse
)
async def save_pipeline_api(body: PipelineSaveInput, request: Request, auth: Auth, db: DbSession):
    provider = body.source_provider.strip().casefold()
    actions = [
        GuardrailAction(
            detector=action.detector,
            column=action.column,
            action=action.action,
            source_key=body.guardrail_source_key if provider == "databricks" else "",
            review_key=action.review_key,
        )
        for action in body.guardrail_actions
    ]
    try:
        summary = await run_owned_sync(
            request,
            build_pipeline_authoring_operation(request.state.execution),
            _actor(auth, request),
            SavePipelineAuthoringCommand(
                name=body.name,
                source_provider=provider,
                destination_provider=body.destination_provider,
                write_mode=body.write_mode,
                source_schema=body.source_namespace,
                source_table=body.source_object,
                source_branch=body.source_branch,
                destination_schema=body.destination_namespace,
                destination_table=body.destination_object,
                destination_branch=body.destination_branch,
                destination_table_new=body.destination_table_new,
                source_upload_id=body.source_upload_id or "",
                conflict_columns=body.conflict_columns,
                column_type_overrides=body.column_type_overrides,
                guardrail_actions=actions,
                guardrail_source_key=body.guardrail_source_key,
                primary_key_columns=body.primary_key_columns,
                auto_increment_primary_key=body.auto_increment_primary_key,
                upsert_action=body.upsert_action,
                pipeline_id=body.id,
            ),
        )
    except (ConnectorError, ValueError, PermissionError) as exc:
        detail = _operation_error_detail(exc)
        raise HTTPException(status_code=422, detail=detail) from exc
    saved = db.get(PipelineDefinition, summary.id)
    if saved is None or saved.user_id != auth.user.id:
        raise HTTPException(status_code=404, detail="Pipeline not found.")
    return {"pipeline": _pipeline_dtos(db, [saved])[0]}


@router.patch(
    "/pipelines/{pipeline_id}",
    dependencies=[Depends(require_api_csrf)],
    response_model=PipelineResponse,
)
def rename_pipeline_api(
    pipeline_id: str, body: PipelineRenameInput, request: Request, auth: Auth, db: DbSession
):
    try:
        renamed = rename_pipeline(
            db, user=auth.user, pipeline_id=pipeline_id, name=body.name, request=request
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if renamed is None:
        raise HTTPException(status_code=404, detail="Pipeline not found.")
    return {"pipeline": _pipeline_dtos(db, [renamed])[0]}


@router.delete("/pipelines/{pipeline_id}", dependencies=[Depends(require_api_csrf)])
def delete_pipeline_api(pipeline_id: str, auth: Auth, db: DbSession):
    pipeline = db.scalar(
        select(PipelineDefinition).where(PipelineDefinition.id == pipeline_id).with_for_update()
    )
    if pipeline is None or pipeline.user_id != auth.user.id or pipeline.diagnostic_suite_id:
        raise HTTPException(status_code=404, detail="Pipeline not found.")
    active_runs = db.scalars(
        select(PipelineRun).where(
            PipelineRun.pipeline_definition_id == pipeline.id,
            PipelineRun.status.in_(ACTIVE_STATUSES),
        )
    )
    for run in active_runs:
        facts = _safe_json_object(run.definition_snapshot_json)
        if facts is not None and not facts.get("pipeline_id"):
            facts["pipeline_id"] = pipeline.id
            try:
                snapshot = parse_snapshot(facts)
                bind_legacy_postgres_creation(snapshot, pipeline, queued_at=run.queued_at)
            except ValueError:
                # Older invalid snapshots should not prevent pipeline deletion.
                pass
            else:
                facts["write_policy"] = snapshot.write_policy.model_dump(mode="json")
            run.definition_snapshot_json = json.dumps(facts, separators=(",", ":"))
    db.delete(pipeline)
    db.commit()
    return {"deleted": True}


@router.get("/pipelines/{pipeline_id}/runs", response_model=PipelineRunHistoryResponse)
def pipeline_run_history(
    pipeline_id: str,
    auth: Auth,
    db: DbSession,
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=25, ge=1, le=100),
):
    pipeline = db.scalar(
        select(PipelineDefinition).where(
            PipelineDefinition.id == pipeline_id, PipelineDefinition.user_id == auth.user.id
        )
    )
    if pipeline is None or pipeline.diagnostic_suite_id:
        raise HTTPException(status_code=404, detail="Pipeline not found.")
    return _run_history_page(db, auth.user.id, pipeline.id, page, limit)


@router.get("/history/deleted-pipelines", response_model=PipelineRunHistoryResponse)
def deleted_pipeline_runs(
    auth: Auth,
    db: DbSession,
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=25, ge=1, le=100),
):
    # The definition foreign key is cleared on deletion. Diagnostic runs have their own UI.
    return _run_history_page(db, auth.user.id, None, page, limit)


def _run_history_page(
    db: Session, user_id: str, pipeline_id: str | None, page: int, limit: int
) -> dict[str, Any]:
    conditions = (
        PipelineRun.user_id == user_id,
        PipelineRun.pipeline_definition_id == pipeline_id,
        PipelineRun.is_diagnostic.is_(False),
    )
    total = int(db.scalar(select(func.count()).select_from(PipelineRun).where(*conditions)) or 0)
    pages = max(1, (total + limit - 1) // limit)
    selected_page = min(page, pages)
    runs = list(
        db.scalars(
            select(PipelineRun)
            .where(*conditions)
            .order_by(PipelineRun.created_at.desc(), PipelineRun.id.desc())
            .offset((selected_page - 1) * limit)
            .limit(limit)
        ).all()
    )
    items = []
    for run in runs:
        item = _run_dto(run, [])
        if pipeline_id is None:
            snapshot = _safe_json_object(run.definition_snapshot_json)
            if snapshot:
                item["destination_endpoint"] = _run_endpoint(snapshot, "destination", db, user_id)
        items.append(item)
    return {
        "items": items,
        "page": selected_page,
        "pages": pages,
        "total": total,
    }


async def _submit_pipeline_run(
    *,
    request: Request,
    auth: Auth,
    db: Session,
    settings: Settings,
    pipeline: PipelineDefinition,
    key: str,
    background_tasks: BackgroundTasks,
    allow_concurrent: bool,
    parent: PipelineRun | None = None,
):
    pipeline_id = pipeline.id
    retry_of = parent.id if parent else None
    user_id = auth.user.id
    try:
        if submissions_paused(db):
            raise SubmissionsPaused()
        snapshot = snapshot_from_definition(pipeline)
        csv_schema = None
        if snapshot.source_provider.casefold() == "csv":
            csv_schema = csv_source_schema_before_run(
                db, upload_id=snapshot.source_upload_id, source=snapshot.source, user_id=user_id
            )
        await run_owned_sync(
            request,
            _catalog_runner(request),
            _actor(auth, request),
            lambda catalog: read_only_pipeline_preflight(catalog, snapshot, csv_schema),
        )
        result = enqueue_run_result(
            db,
            user=auth.user,
            pipeline=pipeline,
            snapshot=snapshot,
            attempt=parent.attempt + 1 if parent else 1,
            parent_run_id=retry_of,
            idempotency_token=key,
            request=request,
            route_policy=route_allowed,
            writer_policy=lambda provider: writer_enabled(provider, settings=settings),
            browser_submission=True,
            allow_concurrent=allow_concurrent,
        )
    except (
        PipelineReadinessError,
        SubmissionsPaused,
        IntegrityError,
        ConnectorError,
        ValueError,
        LookupError,
        PermissionError,
    ) as exc:
        db.rollback()
        replay = _find_run_replay(
            db, user_id=user_id, key=key, pipeline_id=pipeline_id, retry_of=retry_of
        )
        if replay is not None:
            return _run_start_response(db, replay, replayed=True)
        if isinstance(exc, (SubmissionsPaused, ActiveRunError)):
            raise
        if isinstance(exc, PipelineReadinessError):
            outcome = preflight_failure(
                reason=exc.reason_code,
                reason_code=exc.reason_code,
                field_errors=exc.field_errors,
                operation="pipeline_readiness",
            )
            fields = " ".join(
                f"{name}: {message}" for name, message in outcome.field_errors.items()
            )
            detail = f"{outcome.message} {fields}".strip()
            raise HTTPException(status_code=422, detail=detail) from exc
        if isinstance(exc, IntegrityError):
            raise HTTPException(
                status_code=409, detail="A concurrent run submission could not be recovered."
            ) from exc
        if isinstance(exc, RunConflictError):
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        detail = _operation_error_detail(exc)
        raise HTTPException(status_code=409 if parent else 422, detail=detail) from exc
    if result.created:
        schedule_pipeline_run(
            background_tasks, settings, result.run.id, runtime=request.state.execution
        )
    return _run_start_response(db, result.run, replayed=not result.created)


@router.post(
    "/pipelines/{pipeline_id}/runs",
    dependencies=[Depends(require_api_csrf)],
    response_model=PipelineStartResponse,
)
async def start_pipeline(
    pipeline_id: str,
    body: StartRunInput,
    request: Request,
    auth: Auth,
    db: DbSession,
    settings: SettingsDep,
    background_tasks: BackgroundTasks,
):
    replay = _find_run_replay(
        db, user_id=auth.user.id, key=body.idempotency_key, pipeline_id=pipeline_id
    )
    if replay is not None:
        return _run_start_response(db, replay, replayed=True)
    pipeline = db.get(PipelineDefinition, pipeline_id)
    if pipeline is None or pipeline.user_id != auth.user.id or pipeline.diagnostic_suite_id:
        raise HTTPException(status_code=404, detail="Pipeline not found.")
    return await _submit_pipeline_run(
        request=request,
        auth=auth,
        db=db,
        settings=settings,
        pipeline=pipeline,
        key=body.idempotency_key,
        background_tasks=background_tasks,
        allow_concurrent=body.allow_concurrent,
    )


@router.get("/runs/{run_id}", response_model=PipelineRunResponse)
def get_run(
    run_id: str,
    auth: Auth,
    db: DbSession,
    after_sequence: int = Query(default=0, ge=0),
    limit: int = Query(default=200, ge=1, le=500),
    latest: bool = False,
):
    try:
        run = owned_run(db, user=auth.user, run_id=run_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Run not found.") from exc
    return {
        "run": _run_dto(
            run,
            events_after(db, run=run, after_sequence=after_sequence, limit=limit, latest=latest),
            db=db,
        )
    }


@router.get("/runs/{run_id}/events", response_model=RunEventListResponse)
def get_run_events(
    run_id: str,
    auth: Auth,
    db: DbSession,
    after_sequence: int = Query(default=0, ge=0),
    limit: int = Query(default=200, ge=1, le=500),
):
    try:
        run = owned_run(db, user=auth.user, run_id=run_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Run not found.") from exc
    return {
        "items": [
            _event_dto(item)
            for item in events_after(db, run=run, after_sequence=after_sequence, limit=limit)
        ]
    }


@router.post(
    "/runs/{run_id}/cancel",
    dependencies=[Depends(require_api_csrf)],
    response_model=PipelineRunResponse,
)
def cancel_run(run_id: str, auth: Auth, db: DbSession):
    try:
        run = request_cancel(db, user=auth.user, run_id=run_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Run not found.") from exc
    return {"run": _run_dto(run, events_after(db, run=run, latest=True), db=db)}


@router.post(
    "/runs/{run_id}/reconcile",
    dependencies=[Depends(require_api_csrf)],
    response_model=PipelineRunResponse,
)
def reconcile_run(run_id: str, auth: Auth, db: DbSession):
    try:
        run = record_reconciliation_review(db, user=auth.user, run_id=run_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Run not found.") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"run": _run_dto(run, events_after(db, run=run, latest=True), db=db)}


@router.post(
    "/runs/{run_id}/release-target",
    dependencies=[Depends(require_api_csrf)],
    response_model=PipelineRunResponse,
)
def release_run_target(run_id: str, request: Request, auth: Auth, db: DbSession):
    try:
        release_publication_target(db, run_id=run_id, actor=auth.user, request=request)
        run = owned_run(db, user=auth.user, run_id=run_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Run not found.") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"run": _run_dto(run, events_after(db, run=run, latest=True), db=db)}


@router.post(
    "/runs/{run_id}/retry",
    dependencies=[Depends(require_api_csrf)],
    response_model=PipelineStartResponse,
)
async def retry_run(
    run_id: str,
    body: StartRunInput,
    request: Request,
    auth: Auth,
    db: DbSession,
    settings: SettingsDep,
    background_tasks: BackgroundTasks,
):
    replay = _find_run_replay(db, user_id=auth.user.id, key=body.idempotency_key, retry_of=run_id)
    if replay is not None:
        return _run_start_response(db, replay, replayed=True)
    try:
        parent = owned_run(db, user=auth.user, run_id=run_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Run not found.") from exc
    if parent.is_diagnostic:
        raise HTTPException(status_code=404, detail="Run not found.")
    if not parent.retryable:
        raise HTTPException(status_code=409, detail="This run is not eligible for retry.")
    pipeline = (
        db.get(PipelineDefinition, parent.pipeline_definition_id)
        if parent.pipeline_definition_id
        else None
    )
    if pipeline is None or pipeline.user_id != auth.user.id or pipeline.diagnostic_suite_id:
        raise HTTPException(status_code=404, detail="Pipeline not found.")
    return await _submit_pipeline_run(
        request=request,
        auth=auth,
        db=db,
        settings=settings,
        pipeline=pipeline,
        key=body.idempotency_key,
        background_tasks=background_tasks,
        allow_concurrent=body.allow_concurrent,
        parent=parent,
    )


@router.get("/admin/users")
def admin_users(
    auth: AdminAuth,
    db: DbSession,
    q: str = "",
    status_filter: str = "",
    page: int = Query(default=1, ge=1),
):
    values = user_listing_values(db, query=q, status_filter=status_filter, page=page)
    return {
        "items": [
            {
                "id": user.id,
                "email": user.email_original,
                "full_name": user.full_name,
                "status": user.status,
                "roles": sorted(user.role_names),
                "verified": bool(user.email_verified_at),
                "created_at": _utc_timestamp(user.created_at),
            }
            for user in values["users"]
        ],
        "page": values["current_page"],
        "pages": values["page_count"],
        "total": values["total_users"],
        "query": values["user_query"],
        "status_filter": values["status_filter"],
    }


@router.get("/admin/invitations")
def admin_invitations(auth: AdminAuth, db: DbSession):
    items = db.scalars(select(Invitation).order_by(Invitation.created_at.desc()).limit(25)).all()
    return {
        "items": [
            {
                "id": item.id,
                "email": item.email_original,
                "role": item.role_name,
                "created_at": _utc_timestamp(item.created_at),
                "expires_at": _utc_timestamp(item.expires_at),
                "accepted": item.accepted_at is not None,
                "revoked": item.revoked_at is not None,
            }
            for item in items
        ]
    }


@router.post("/admin/invitations", dependencies=[Depends(require_api_csrf)])
async def admin_invite(
    body: InviteInput,
    request: Request,
    auth: AdminAuth,
    db: DbSession,
    settings: SettingsDep,
    background_tasks: BackgroundTasks,
):
    from app.services.directory import (
        DirectoryEligibilityError,
        DirectoryUnavailableError,
        validate_directory_email,
    )

    try:
        await validate_directory_email(body.email, settings)
        invite, _ = create_invitation(
            db,
            settings,
            email=body.email,
            role_name=body.role_name,
            inviter=auth.user,
            request=request,
        )
    except DirectoryUnavailableError as exc:
        raise HTTPException(
            status_code=503, detail="The eligibility service is unavailable."
        ) from exc
    except (DirectoryEligibilityError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    schedule_email_delivery(background_tasks, settings)
    return {
        "id": invite.id,
        "email": invite.email_original,
        "role": invite.role_name,
        "expires_at": _utc_timestamp(invite.expires_at),
    }


@router.delete("/admin/invitations/{invitation_id}", dependencies=[Depends(require_api_csrf)])
def admin_revoke_invitation(invitation_id: str, request: Request, auth: AdminAuth, db: DbSession):
    invite = db.get(Invitation, invitation_id)
    if invite is None:
        raise HTTPException(status_code=404, detail="Invitation not found.")
    try:
        revoke_invitation(db, invitation=invite, administrator=auth.user, request=request)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"revoked": True}


@router.post("/admin/users/{user_id}/action", dependencies=[Depends(require_api_csrf)])
def admin_user_action(
    user_id: str,
    body: AdminUserAction,
    request: Request,
    auth: AdminAuth,
    db: DbSession,
    settings: SettingsDep,
    background_tasks: BackgroundTasks,
):
    if not lock_administrator_action(db, auth.user):
        db.rollback()
        raise HTTPException(status_code=403, detail="Administrator required.")
    user = db.get(User, user_id, populate_existing=True)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found.")
    try:
        if body.action == "approve":
            approve_self_registration(
                db, settings, user=user, administrator=auth.user, request=request
            )
            schedule_email_delivery(background_tasks, settings)
        elif body.action == "deny":
            deny_self_registration(
                db, settings, user=user, administrator=auth.user, request=request
            )
            schedule_email_delivery(background_tasks, settings)
        else:
            if user.id == auth.user.id:
                raise HTTPException(status_code=400, detail="You cannot disable your own account.")
            if user.status == UserStatus.PENDING.value:
                raise HTTPException(status_code=400, detail="Use the registration approval action.")
            if user.status == UserStatus.DISABLED.value and (
                not user.email_verified_at
                or (settings.authentication_mode == "local_password" and not user.password_hash)
            ):
                raise HTTPException(
                    status_code=400, detail="Verify the account before enabling it."
                )
            user.status = (
                UserStatus.DISABLED.value
                if user.status == UserStatus.ACTIVE.value
                else UserStatus.ACTIVE.value
            )
            user.security_version += 1
            if user.is_active:
                user.failed_login_attempts = 0
                user.locked_until = None
            else:
                revoke_all_sessions(db, user)
            record_event(
                db,
                "admin.user.status_changed",
                request=request,
                actor=auth.user,
                target=user,
                detail={"status": user.status},
            )
            db.commit()
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"user": {"id": user.id, "status": user.status, "roles": sorted(user.role_names)}}


@router.post("/admin/users/{user_id}/promote", dependencies=[Depends(require_api_csrf)])
def admin_promote(
    user_id: str, request: Request, auth: AdminAuth, db: DbSession, settings: SettingsDep
):
    try:
        result = promote_user(
            db,
            actor_id=auth.user.id,
            target_id=user_id,
            authentication_mode=settings.authentication_mode,
            request=request_metadata(settings, request),
        )
    except PromotionRejected as exc:
        status_code = 404 if exc.code.value == "user_not_found" else 409
        raise HTTPException(
            status_code=status_code, detail="The account could not be promoted."
        ) from exc
    return {"result": str(result)}


@router.get("/admin/audit")
def admin_audit(
    auth: AdminAuth,
    db: DbSession,
    event_type: str = "",
    outcome: str = "",
    page: int = Query(default=1, ge=1),
    include_routine: bool = False,
):
    items, total, current_page, selected_type, selected_outcome = list_audit_events(
        db, event_type=event_type, outcome=outcome, page=page, include_routine=include_routine
    )
    return {
        "items": [
            {
                "id": item.id,
                "event_type": item.event_type,
                "outcome": item.outcome,
                "occurred_at": _utc_timestamp(item.occurred_at),
                "actor": item.actor.email_original if item.actor else "",
                "target": item.target.email_original if item.target else "",
                "request_id": item.request_id,
                "detail": _safe_json(item.detail) or {},
            }
            for item in items
        ],
        "total": total,
        "page": current_page,
        "pages": max(1, (total + AUDIT_PAGE_SIZE - 1) // AUDIT_PAGE_SIZE),
        "event_type": selected_type,
        "outcome": selected_outcome,
    }


def _diagnostic_dto(run: LiveDiagnosticRun) -> dict[str, Any]:
    raw_checks = _safe_json(run.checks_json) or []
    allowed_statuses = {
        "pending",
        "running",
        "passed",
        "failed",
        "blocked",
        "disabled",
        "skipped",
        "missing",
        "unknown",
    }
    checks = []
    for check in raw_checks if isinstance(raw_checks, list) else []:
        if not isinstance(check, dict):
            continue
        raw_key = check.get("key")
        raw_status = check.get("status")
        raw_code = check.get("code")
        key = raw_key if isinstance(raw_key, str) else ""
        status_value = raw_status if isinstance(raw_status, str) else "unknown"
        code = raw_code if isinstance(raw_code, str) else ""
        checks.append(
            {
                "key": key[:120],
                "label": REPORT_LABELS.get(key, key[:120] or "Diagnostic check"),
                "status": status_value if status_value in allowed_statuses else "unknown",
                "code": code[:80],
            }
        )
    return {
        "id": run.id,
        "status": run.status,
        "suite_version": run.suite_version,
        "mode": run.mode,
        "created_at": _utc_timestamp(run.created_at),
        "started_at": _utc_timestamp(run.started_at),
        "finished_at": _utc_timestamp(run.finished_at),
        "cancel_requested_at": _utc_timestamp(run.cancel_requested_at),
        "deadline_at": _utc_timestamp(run.deadline_at),
        "checks": checks,
    }


def _diagnostic_preview_dto(
    preview: LiveDiagnosticPreview, settings: Settings | None = None
) -> dict[str, Any]:
    bindings = _safe_json_object(preview.bindings_json) or {}
    target = _safe_json_object(preview.target_locator_json) or {}
    preflight = _safe_json_object(preview.preflight_json) or {}
    provider = preview.provider
    if provider == "postgres":
        target_label = f"{target.get('schema', '')}.{target.get('table', '')}"
    elif provider in {"mss", "mcscop"}:
        target_label = (
            f"{target.get('dataset_rid', '')} · {target.get('branch', '')} · "
            f"{target.get('file_name', '')}"
        )
    else:
        target_label = (
            f"{target.get('catalog', '')}.{target.get('schema', '')}.{target.get('table', '')}"
        )
    source = bindings.get("source_locator", {})
    source_label = (
        f"Built-in CSV fixture {source.get('fixture_id')} · version {source.get('version')}"
        if isinstance(source, dict) and source.get("fixture_id") == "ld3-synthetic-v1"
        else f"Approved {bindings.get('source_provider', 'provider')} fixture"
    )
    checks = []
    for name, value in preflight.items():
        if isinstance(value, dict):
            checks.append(
                {
                    "name": str(name),
                    "status": str(value.get("status", "not_checked"))[:40],
                    "code": str(value.get("code", ""))[:80],
                }
            )
    limits = bindings.get("limits", {})
    limits = limits if isinstance(limits, dict) else {}
    fixture = bindings.get("fixture_manifest", {})
    fixture = fixture if isinstance(fixture, dict) else {}
    from app.services.diagnostic_smoke_fixture import MANIFEST, manifest_matches

    can_run = bool(
        settings is not None
        and preview.status == "accepted"
        and (preview.expires_at > utcnow() or preview.accepted_suite_id)
        and provider == "postgres"
        and manifest_matches(bindings)
        and bindings.get("execution_mode") == ("demo" if settings.is_demo_mode else "live")
        and int(limits.get("rows", 0) or 0) >= MANIFEST["rows"]
        and int(limits.get("bytes", 0) or 0) >= MANIFEST["bytes"]
        and settings.pipeline_max_source_bytes >= MANIFEST["bytes"]
    )
    return {
        "id": preview.id,
        "status": preview.status,
        "provider": provider,
        "approval_id": preview.approval_id,
        "scenario_id": preview.scenario_id,
        "expires_at": _utc_timestamp(preview.expires_at),
        "source_label": source_label,
        "target_label": target_label,
        "rows_limit": int(limits.get("rows", 0) or 0),
        "bytes_limit": int(limits.get("bytes", 0) or 0),
        "cleanup": str(bindings.get("cleanup", "unknown")),
        "compute_label": (
            f"{bindings.get('destination_compute_kind', '')} · "
            f"{bindings.get('destination_compute_id', '')}"
            if provider == "databricks"
            else "No compute is started by previewing."
        ),
        "checks": checks,
        "expected_rows": int(fixture["rows"]) if fixture.get("rows") is not None else None,
        "can_accept": preview.status == "previewed" and preview.expires_at > utcnow(),
        "can_run": can_run,
        "accepted_run_id": preview.accepted_suite_id,
    }


def _diagnostic_matrix_plan_dto(plan: LiveDiagnosticMatrixPlan, db: Session) -> dict[str, Any]:
    manifest = plan_manifest(plan)
    safe_cases = [
        {
            "key": item.get("key", ""),
            "status": item.get("status", "unknown"),
            "code": item.get("code", ""),
        }
        for item in manifest.get("cases", [])
    ]
    safe_provisions = [
        {
            "key": item.get("key", ""),
            "status": item.get("status", "unknown"),
            "code": item.get("code", ""),
            "binding": {
                "name": item.get("binding", {}).get("name", ""),
                "parent_folder": item.get("binding", {}).get("parent_folder", ""),
            }
            if isinstance(item.get("binding"), dict)
            else None,
        }
        for item in manifest.get("provision", [])
    ]
    previews = []
    for item in manifest.get("cases", []):
        preview_id = item.get("preview_id")
        if not preview_id:
            continue
        preview = db.get(LiveDiagnosticPreview, preview_id)
        if preview is None or preview.user_id != plan.user_id:
            continue
        dto = _diagnostic_preview_dto(preview)
        case = SCENARIOS.get(item.get("key", ""))
        previews.append(
            {
                "key": item.get("key", ""),
                "label": case.label if case else "Diagnostic case",
                "status": item.get("status", "unknown"),
                "target_label": dto["target_label"],
                "source_label": dto["source_label"],
                "rows_limit": dto["rows_limit"],
                "bytes_limit": dto["bytes_limit"],
                "cleanup": dto["cleanup"],
            }
        )
    return {
        "id": plan.id,
        "status": plan.status,
        "expires_at": _utc_timestamp(plan.expires_at),
        "accepted_run_id": plan.accepted_suite_id,
        "manifest": {
            "selection": manifest["selection"],
            "reference": manifest["reference"],
            "mode": manifest["mode"],
            "startup": manifest["startup"],
            "cases": safe_cases,
            "provision": safe_provisions,
        },
        "case_previews": previews,
    }


def _diagnostic_resource_dto(
    db: Session, resource: LiveDiagnosticResource, run: LiveDiagnosticRun
) -> dict[str, Any]:
    active = run.status in {"queued", "running", "waiting_child", "cancelling"}
    preview = db.get(LiveDiagnosticPreview, resource.preview_id) if resource.preview_id else None
    if preview is not None and (
        preview.user_id != run.user_id
        or preview.accepted_suite_id not in {None, run.id}
        or preview.approval_digest != resource.approval_digest
    ):
        preview = None
    target_label = "Target details unavailable; reconcile in the approved provider namespace."
    if resource.resource_kind == "foundry_dataset":
        intent = _safe_json_object(resource.resource_intent) or {}
        target_label = (
            f"Dataset {intent.get('name', '')} · parent {intent.get('parent_folder', '')} · "
            f"RID {resource.remote_identity or 'not confirmed'}"
        )
    elif preview is not None:
        target = _safe_json_object(preview.target_locator_json) or {}
        if resource.provider == "postgres":
            target_label = f"{target.get('schema', '')}.{target.get('table', '')}"
        elif resource.provider in {"mss", "mcscop"}:
            target_label = (
                f"{target.get('dataset_rid', '')} · {target.get('branch', '')} · "
                f"{target.get('file_name', '')}"
            )
        elif resource.provider == "databricks":
            target_label = (
                f"{target.get('workspace_id', '')} · {target.get('catalog', '')}."
                f"{target.get('schema', '')}.{target.get('table', '')}"
            )
    eligible_state = resource.state in {
        "planned",
        "creating",
        "created",
        "cleanup_due",
        "cleaning",
        "cleanup_failed",
        "uncertain",
        "reconciliation_required",
        "manual_cleanup",
    }
    preview_bindings = _safe_json_object(preview.bindings_json) or {} if preview is not None else {}
    cleanup_allowed = bool(
        not active
        and resource.provider == "postgres"
        and preview is not None
        and preview_bindings.get("cleanup") == "automatic"
        and resource.state in {"created", "cleanup_due", "cleaning", "cleanup_failed"}
    )
    return {
        "id": resource.id,
        "provider": resource.provider,
        "resource_kind": resource.resource_kind,
        "state": resource.state,
        "cleanup_status": resource.cleanup_status,
        "check_key": resource.check_key,
        "target_label": target_label,
        "active_run": active,
        "can_resolve": not active and eligible_state,
        "can_cleanup": cleanup_allowed,
    }


@router.get("/admin/diagnostics/catalog", response_model=DiagnosticCatalogResponse)
def admin_diagnostic_catalog(auth: AdminAuth):
    fanout = selected_cases("fanout")
    remote = {provider: selected_cases("remote", provider) for provider in DESTINATIONS}
    cases = [
        {
            "key": case.key,
            "label": case.label,
            "source": case.source,
            "destination": case.destination,
            "mode": case.mode,
            "fanout": case.key in fanout,
            "remote_references": [
                provider for provider, case_ids in remote.items() if case.key in case_ids
            ],
        }
        for case in SCENARIOS.values()
    ]
    return {
        "selections": [
            {"value": "fanout", "label": "CSV fan-out (one representative policy per writer)"},
            {"value": "remote", "label": "Remote source verification (one reference sink)"},
            {"value": "full", "label": "Full route and write mode coverage"},
        ],
        "destinations": [
            {"value": provider, "label": LABELS[provider]} for provider in DESTINATIONS
        ],
        "cases": cases,
        "provisions": [
            {"value": provider, "label": LABELS[provider]} for provider in PROVISION_CASES.values()
        ],
    }


@router.get("/admin/diagnostics", response_model=DiagnosticStateResponse)
def admin_diagnostics(
    auth: AdminAuth,
    db: DbSession,
    settings: SettingsDep,
    run_id: str = "",
    preview_id: str = "",
    matrix_plan_id: str = "",
):
    reconcile_stale_diagnostic_runs(db, user_id=auth.user.id)
    runs = list_diagnostic_runs(db, user_id=auth.user.id)
    active = active_diagnostic_run(db, user_id=auth.user.id)
    deployment = deployment_diagnostic_run(db)
    selected = None
    if run_id:
        try:
            selected = owned_diagnostic_run(db, run_id=run_id, user_id=auth.user.id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="Diagnostic run not found.") from exc
    elif runs:
        selected = runs[0]
    preview = None
    if preview_id:
        preview = db.scalar(
            select(LiveDiagnosticPreview).where(
                LiveDiagnosticPreview.id == preview_id,
                LiveDiagnosticPreview.user_id == auth.user.id,
            )
        )
        if preview is None or is_matrix_preview(preview):
            raise HTTPException(status_code=404, detail="Diagnostic preview not found.")
    matrix_plan = None
    if matrix_plan_id:
        try:
            matrix_plan = owned_plan(db, user_id=auth.user.id, plan_id=matrix_plan_id)
        except (LookupError, ValueError) as exc:
            raise HTTPException(status_code=404, detail="Diagnostic plan not found.") from exc
    approvals = [
        {
            "approval_id": item.approval_id,
            "provider": item.provider,
            "cleanup": item.cleanup,
        }
        for item in scratch_approvals(settings)
        if not (item.matrix and item.matrix.source_only)
    ]
    resources = (
        [
            _diagnostic_resource_dto(db, item, selected)
            for item in list_diagnostic_resources(db, run_id=selected.id, user_id=auth.user.id)
            if item.state not in {"removed", "resolved", "cleanup_not_required", "failed"}
        ]
        if selected is not None
        else []
    )
    children = []
    if selected is not None:
        stored_checks = _safe_json(selected.checks_json)
        checks = (
            {
                check["key"]: check
                for check in stored_checks
                if isinstance(check, dict) and isinstance(check.get("key"), str)
            }
            if isinstance(stored_checks, list)
            else {}
        )
        for child in verified_child_runs(db, selected):
            facts = child_display_facts(child, checks.get(child.check_key, {}))
            children.append(
                DiagnosticChildResponse(
                    id=child.run.id,
                    check_key=child.check_key,
                    status=facts.status,
                    stage=facts.stage,
                    impact=facts.impact,
                    verification=facts.verification,
                    readback=smoke_readback_summary(
                        child, active=selected.status in ACTIVE_DIAGNOSTIC_STATUSES
                    )
                    if child.check_key.startswith("matrix.")
                    or child.check_key == "diagnostic.transfer.csv_postgres_smoke"
                    else None,
                )
            )
    return {
        "items": [_diagnostic_dto(run) for run in runs],
        "active_run_id": active.id if active else None,
        "deployment_busy": bool(deployment and deployment.user_id != auth.user.id),
        "approvals": approvals,
        "selected_run": _diagnostic_dto(selected) if selected else None,
        "child_runs": children,
        "resources": resources,
        "preview": _diagnostic_preview_dto(preview, settings) if preview else None,
        "matrix_plan": _diagnostic_matrix_plan_dto(matrix_plan, db) if matrix_plan else None,
    }


@router.post(
    "/admin/diagnostics/scratch/previews",
    dependencies=[Depends(require_api_csrf)],
    response_model=DiagnosticPreviewResponse,
)
async def admin_diagnostic_scratch_preview(
    body: DiagnosticScratchPreviewInput,
    request: Request,
    auth: AdminAuth,
    settings: SettingsDep,
):
    approval = next(
        (item for item in scratch_approvals(settings) if item.approval_id == body.approval_id),
        None,
    )
    if approval is None:
        raise HTTPException(status_code=409, detail="The operator scratch approval is unavailable.")

    def operation(thread_db: Session, user: User):
        credentials, secret_id, revision = decrypt_user_credentials_for_run_with_revision(
            thread_db,
            settings,
            user=user,
            provider=approval.provider,
            request=request,
            purpose="diagnostic_scratch_preview",
        )
        preview, _ = create_scratch_preview(
            thread_db,
            user_id=user.id,
            settings=settings,
            approval_id=body.approval_id,
            submission_key=body.submission_key,
            scenario_id="csv-smoke-v1",
            destination_credentials=credentials,
            destination_secret_id=secret_id,
            destination_revision=revision.isoformat(),
            source_provider="csv",
            source_locator={"fixture_id": "ld3-synthetic-v1", "version": "1"},
        )
        return _diagnostic_preview_dto(preview, settings)

    try:
        return await run_owned_sync(request, with_user_session, settings, auth.user.id, operation)
    except (PermissionError, ValueError, SecretStorageError, ConnectorError) as exc:
        detail = (
            "Save and test this approved destination connection before previewing."
            if isinstance(exc, SecretStorageError)
            else exc.summary
            if isinstance(exc, ConnectorError)
            else str(exc)
        )
        raise HTTPException(status_code=409, detail=detail) from exc


@router.post(
    "/admin/diagnostics/scratch/previews/{preview_id}/accept",
    dependencies=[Depends(require_api_csrf)],
    response_model=DiagnosticPreviewResponse,
)
def admin_diagnostic_scratch_accept(
    preview_id: str, auth: AdminAuth, db: DbSession, settings: SettingsDep
):
    try:
        preview = require_current_preview(
            db, preview_id=preview_id, user_id=auth.user.id, settings=settings
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Diagnostic preview not found.") from exc
    except (PermissionError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if is_matrix_preview(preview):
        raise HTTPException(status_code=409, detail="Accept this preview through its matrix plan.")
    if preview.status == "previewed":
        preview.status = "accepted"
        db.commit()
    return _diagnostic_preview_dto(preview, settings)


@router.post(
    "/admin/diagnostics/matrix/previews",
    dependencies=[Depends(require_api_csrf)],
    response_model=DiagnosticMatrixPlanResponse,
)
def admin_diagnostic_matrix_preview(
    body: DiagnosticMatrixPreviewInput,
    request: Request,
    auth: AdminAuth,
    db: DbSession,
    settings: SettingsDep,
):
    requested = tuple(body.case_ids)
    try:
        if body.case_scope == "subset" and not requested:
            raise ValueError("Choose at least one case for a subset preview.")
        if body.case_scope == "all" and requested:
            raise ValueError("Case IDs are only accepted for subset previews.")
        selected_cases(body.selection, body.reference, requested)
        plan = create_matrix_plan(
            db,
            user=auth.user,
            settings=settings,
            submission_key=body.submission_key,
            selection=body.selection,
            reference=body.reference,
            subset=requested,
            startup=body.startup,
            provision=tuple(body.provision),
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="Administrator required.") from exc
    except ValueError as exc:
        db.rollback()
        log_event(
            log,
            "diagnostic.matrix.preview_rejected",
            outcome="rejected",
            error_code="diagnostic_matrix_invalid",
            reference_id=request.state.support_reference,
            operation="diagnostic_matrix_preview",
            exception_type=type(exc).__name__,
        )
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _diagnostic_matrix_plan_dto(plan, db)


@router.post(
    "/admin/diagnostics/matrix/plans/{plan_id}/accept",
    dependencies=[Depends(require_api_csrf)],
    response_model=DiagnosticMatrixPlanResponse,
)
def admin_diagnostic_matrix_accept(
    plan_id: str, auth: AdminAuth, db: DbSession, settings: SettingsDep
):
    try:
        plan = accept_matrix_plan(db, user_id=auth.user.id, settings=settings, plan_id=plan_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Diagnostic matrix plan not found.") from exc
    except (PermissionError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _diagnostic_matrix_plan_dto(plan, db)


@router.post(
    "/admin/diagnostics/matrix/plans/{plan_id}/run",
    dependencies=[Depends(require_api_csrf)],
    response_model=DiagnosticStartResponse,
)
def admin_diagnostic_matrix_run(
    plan_id: str, request: Request, auth: AdminAuth, db: DbSession, settings: SettingsDep
):
    try:
        current_plan = owned_plan(db, user_id=auth.user.id, plan_id=plan_id)
    except (LookupError, ValueError) as exc:
        raise HTTPException(status_code=404, detail="Diagnostic matrix plan not found.") from exc
    replayed = current_plan.status == "launched"
    runtime = getattr(request.state, "execution", None)
    if not replayed and (runtime is None or not runtime.is_accepting()):
        raise HTTPException(status_code=503, detail="The application runtime is unavailable.")
    try:
        run = launch_matrix_plan(db, user=auth.user, settings=settings, plan_id=plan_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Diagnostic matrix plan not found.") from exc
    except (PermissionError, ValueError, DiagnosticRunBusy) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"run": _diagnostic_dto(run), "replayed": replayed}


@router.post(
    "/admin/diagnostics",
    dependencies=[Depends(require_api_csrf)],
    response_model=DiagnosticStartResponse,
)
def start_diagnostics(
    body: DiagnosticStartInput,
    request: Request,
    auth: AdminAuth,
    db: DbSession,
    settings: SettingsDep,
):
    existing = db.scalar(
        select(LiveDiagnosticRun).where(
            LiveDiagnosticRun.user_id == auth.user.id,
            LiveDiagnosticRun.submission_key == body.submission_key,
        )
    )
    if existing is not None:
        if existing.suite_version != "readiness-v1" or existing.credential_bindings_json != "{}":
            raise HTTPException(
                status_code=409, detail="This submission key is bound to another diagnostic action."
            )
        return {"run": _diagnostic_dto(existing), "replayed": True}
    runtime = getattr(request.state, "execution", None)
    if runtime is None or not runtime.is_accepting():
        raise HTTPException(status_code=503, detail="The application runtime is unavailable.")
    try:
        run = create_diagnostic_run(
            db,
            user=auth.user,
            settings=settings,
            submission_key=body.submission_key,
        )
    except DiagnosticRunBusy as exc:
        raise HTTPException(
            status_code=409,
            detail="A diagnostic suite is already running in this deployment.",
        ) from exc
    except (ValueError, LookupError, PermissionError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"run": _diagnostic_dto(run), "replayed": False}


@router.post("/admin/diagnostics/{run_id}/cancel", dependencies=[Depends(require_api_csrf)])
def cancel_diagnostics(run_id: str, auth: AdminAuth, db: DbSession):
    try:
        run = request_diagnostic_cancel(db, run_id=run_id, user_id=auth.user.id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Diagnostic run not found.") from exc
    return {"run": _diagnostic_dto(run)}


@router.post(
    "/admin/diagnostics/scratch/previews/{preview_id}/run",
    dependencies=[Depends(require_api_csrf)],
    response_model=DiagnosticStartResponse,
)
def run_diagnostic_scratch_preview(
    preview_id: str, request: Request, auth: AdminAuth, db: DbSession, settings: SettingsDep
):
    preview = db.scalar(
        select(LiveDiagnosticPreview).where(
            LiveDiagnosticPreview.id == preview_id,
            LiveDiagnosticPreview.user_id == auth.user.id,
        )
    )
    if preview is None:
        raise HTTPException(status_code=404, detail="Diagnostic preview not found.")
    replayed = bool(preview and preview.accepted_suite_id)
    runtime = getattr(request.state, "execution", None)
    if not replayed and (runtime is None or not runtime.is_accepting()):
        raise HTTPException(status_code=503, detail="The application runtime is unavailable.")
    try:
        run = create_diagnostic_run(
            db, user=auth.user, settings=settings, smoke_preview_id=preview_id
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Diagnostic preview not found.") from exc
    except (ValueError, PermissionError, DiagnosticRunBusy) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"run": _diagnostic_dto(run), "replayed": replayed}


@router.get("/admin/diagnostics/runs/{run_id}/report")
def diagnostic_report_api(run_id: str, auth: AdminAuth, db: DbSession):
    try:
        run = owned_diagnostic_run(db, run_id=run_id, user_id=auth.user.id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Diagnostic run not found.") from exc
    if run.status in {"queued", "running", "waiting_child"}:
        return PlainTextResponse(
            "The support report is available when connection checks finish.",
            status_code=409,
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )
    return PlainTextResponse(
        format_readiness_report(run, db=db),
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": 'attachment; filename="data-mover-readiness-report.txt"',
        },
    )


@router.post(
    "/admin/diagnostics/resources/{resource_id}/resolve",
    dependencies=[Depends(require_api_csrf)],
)
def resolve_diagnostic_resource_api(
    resource_id: str,
    body: DiagnosticResourceResolveInput,
    auth: AdminAuth,
    db: DbSession,
):
    if not body.confirm_reconciliation:
        raise HTTPException(
            status_code=422,
            detail="Confirm that you verified the provider destination and completed required cleanup.",
        )
    try:
        resource = resolve_diagnostic_resource(db, resource_id=resource_id, user_id=auth.user.id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Diagnostic resource not found.") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"resolved": True, "run_id": resource.run_id}


@router.post(
    "/admin/diagnostics/resources/{resource_id}/cleanup",
    dependencies=[Depends(require_api_csrf)],
)
async def cleanup_diagnostic_resource_api(
    resource_id: str,
    request: Request,
    auth: AdminAuth,
    settings: SettingsDep,
):
    def operation(thread_db: Session, user: User):
        resource = thread_db.scalar(
            select(LiveDiagnosticResource)
            .join(LiveDiagnosticRun, LiveDiagnosticRun.id == LiveDiagnosticResource.run_id)
            .where(
                LiveDiagnosticResource.id == resource_id,
                LiveDiagnosticRun.user_id == user.id,
            )
        )
        if resource is None or resource.preview_id is None:
            raise LookupError("Diagnostic resource not found.")
        preview = thread_db.get(LiveDiagnosticPreview, resource.preview_id)
        if preview is None or preview.provider != "postgres":
            raise ValueError("Safe automatic cleanup is unavailable.")
        credentials, secret_id, revision = decrypt_user_credentials_for_run_with_revision(
            thread_db,
            settings,
            user=user,
            provider=preview.provider,
            request=request,
            purpose="diagnostic_scratch_cleanup",
        )
        cleanup_tracked_resource(
            thread_db,
            resource_id=resource_id,
            user_id=user.id,
            settings=settings,
            destination_credentials=credentials,
            destination_secret_id=secret_id,
            destination_revision=revision.isoformat(),
            expected_approval_digest=preview.approval_digest,
        )
        return {"cleaned": True, "run_id": resource.run_id}

    try:
        return await run_owned_sync(request, with_user_session, settings, auth.user.id, operation)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Diagnostic resource not found.") from exc
    except (PermissionError, ValueError, SecretStorageError, ConnectorError) as exc:
        detail = (
            "Save and test the approved PostgreSQL connection before cleanup."
            if isinstance(exc, SecretStorageError)
            else exc.summary
            if isinstance(exc, ConnectorError)
            else str(exc)
        )
        raise HTTPException(status_code=409, detail=detail) from exc
