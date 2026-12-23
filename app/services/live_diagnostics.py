"""Read-only administrator checks against the live deployment and connectors."""

from __future__ import annotations

import hashlib
import json
import logging
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from typing import cast

from pydantic import BaseModel
from sqlalchemy import ColumnElement, and_, func, or_, select, text, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app import APP_VERSION
from app.application.catalogs import CatalogAccess
from app.application.ports import RequestMetadata
from app.config import Settings
from app.connectors.base import ConnectionHealth, ConnectionTester, Credentials, ObjectSchema
from app.connectors.databricks_budget import databricks_diagnostic_io
from app.connectors.errors import ConnectorError, TransferErrorCode
from app.connectors.registry import connection_tester_for
from app.database import current_session_factory
from app.db_compat import execute_dml
from app.domain.locators import DatabricksTableLocator, FoundryUploadLocator, PostgresTableLocator
from app.logging_config import log_event, safe_exception_traceback
from app.models import (
    LiveDiagnosticChild,
    LiveDiagnosticPreview,
    LiveDiagnosticResource,
    LiveDiagnosticRun,
    PipelineDefinition,
    PipelineRun,
    PipelineRunStatus,
    User,
    UserSecret,
    utcnow,
)
from app.schema import head_revision
from app.services.catalogs import UserCatalog
from app.services.databricks_publication import databricks_target_key
from app.services.diagnostic_guards import (
    DiagnosticAdministratorUnavailable,
    DiagnosticCleanupUnavailable,
    DiagnosticCredentialsStale,
    SmokeSettlementLeaseLost,
    diagnostic_cleanup_lock,
)
from app.services.diagnostic_reports import (
    REPORT_CODES,
    build_support_report,
    report_gates,
    safe_http_status,
    safe_sqlstate,
)
from app.services.secrets import (
    ConnectionNotConfiguredError,
    SecretStorageError,
    decrypt_user_credentials_for_run_with_revision,
)

PROVIDER_LABELS = {
    "mss": "MSS",
    "mcscop": "MCS-COP",
    "postgres": "PostgreSQL",
    "databricks": "Databricks",
}
CATALOG_LABELS = {
    **PROVIDER_LABELS,
    "databricks": "Databricks SQL endpoint and catalog",
}
HISTORY_LIMIT = 20
RUN_LEASE_SECONDS = 300
RUN_HEARTBEAT_SECONDS = RUN_LEASE_SECONDS / 3
RUN_DEADLINE = timedelta(minutes=30)
_DIAGNOSTIC_STOP_EVENT: ContextVar[threading.Event | None] = ContextVar(
    "diagnostic_stop_event", default=None
)
_DATABRICKS_READY_STATES = frozenset({"RUNNING", "RESIZING"})
_DATABRICKS_STOPPED_STATES = frozenset({"TERMINATED", "STOPPED"})
_DATABRICKS_STARTING_STATES = frozenset({"PENDING", "STARTING", "RESTARTING"})
_DATABRICKS_FAILED_STATES = frozenset({"INTERNAL_ERROR", "ERROR", "FAILED", "DELETED"})
_DATABRICKS_STATE_VALUES = (
    _DATABRICKS_READY_STATES
    | _DATABRICKS_STOPPED_STATES
    | _DATABRICKS_STARTING_STATES
    | _DATABRICKS_FAILED_STATES
    | {"TERMINATING", "STOPPING", "UNKNOWN"}
)
_DATABRICKS_START_OUTCOMES = frozenset(
    {
        "not_requested",
        "start_submitted",
        "already_starting",
        "start_uncertain",
        "already_running",
        "waiting_for_existing_start",
    }
)
_DATABRICKS_TERMINAL_OBSERVATION_ERRORS = frozenset(
    {
        TransferErrorCode.AUTHENTICATION_FAILED,
        TransferErrorCode.CREDENTIALS_MISSING,
        TransferErrorCode.CREDENTIALS_STALE,
        TransferErrorCode.ENDPOINT_BLOCKED,
        TransferErrorCode.PERMISSION_DENIED,
        TransferErrorCode.UNSUPPORTED_TYPE,
    }
)
ACTIVE_DIAGNOSTIC_STATUSES = ("queued", "running", "waiting_child")
TERMINAL_DIAGNOSTIC_CHECK_STATUSES = frozenset(
    {"passed", "succeeded", "failed", "missing", "disabled", "blocked", "skipped"}
)
_DIAGNOSTIC_DATABASE_TIMEOUT_SECONDS = 5
_DIAGNOSTIC_DATABASE_TIMEOUT_MS = _DIAGNOSTIC_DATABASE_TIMEOUT_SECONDS * 1_000
_DIAGNOSTIC_SPOOL_TIMEOUT_SECONDS = 5
_DIAGNOSTIC_SPOOL_CLEANUP_TIMEOUT_SECONDS = 2
_DATABASE_PROBE_SCRIPT = r"""
import json
import sys

from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

request = json.load(sys.stdin)
url = make_url(request["url"])
dialect = url.get_backend_name()
connect_args = {}
if dialect == "postgresql":
    connect_args["connect_timeout"] = 3
elif dialect == "sqlite":
    connect_args["timeout"] = 5
engine = create_engine(
    url,
    connect_args=connect_args,
    poolclass=NullPool,
    pool_pre_ping=False,
)
try:
    try:
        with engine.connect() as connection:
            if dialect == "sqlite":
                connection.exec_driver_sql("PRAGMA busy_timeout = 5000")
            elif dialect == "postgresql":
                connection.exec_driver_sql("SET statement_timeout = '5000ms'")
                connection.exec_driver_sql("SET lock_timeout = '5000ms'")
            if request["operation"] == "database":
                connection.exec_driver_sql("SELECT 1").scalar_one()
                result = {"ok": True}
            else:
                revisions = connection.exec_driver_sql(
                    "SELECT version_num FROM alembic_version"
                ).scalars().all()
                result = {
                    "ok": True,
                    "revision": revisions[0] if len(revisions) == 1 else None,
                }
    except Exception as exc:
        original = getattr(exc, "orig", exc)
        sqlstate = getattr(original, "sqlstate", "") or getattr(original, "pgcode", "")
        message = str(original).casefold()
        timed_out = sqlstate in {"57014", "55P03"} or any(
            marker in message
            for marker in ("timeout", "timed out", "database is locked", "database is busy")
        )
        result = {"ok": False, "timeout": timed_out}
    print(json.dumps(result, separators=(",", ":")))
finally:
    engine.dispose()
"""
_SPOOL_PROBE_SCRIPT = r"""
import json
import sys
from pathlib import Path

request = json.load(sys.stdin)
path = Path(request["root"]) / request["name"]
payload = b"data-mover-diagnostic"
if request["operation"] == "cleanup":
    try:
        path.unlink(missing_ok=True)
        result = {"ok": not path.exists()}
    except OSError:
        result = {"ok": False}
else:
    cleanup_ok = True
    try:
        with path.open("xb") as stream:
            stream.write(payload)
            stream.flush()
        with path.open("rb") as stream:
            matches = stream.read() == payload
        result = {"ok": matches, "code": "spool_available" if matches else "spool_unavailable"}
    except OSError:
        result = {"ok": False, "code": "spool_unavailable"}
    finally:
        try:
            path.unlink(missing_ok=True)
            cleanup_ok = not path.exists()
        except OSError:
            cleanup_ok = False
    result["cleanup_ok"] = cleanup_ok
print(json.dumps(result, separators=(",", ":")))
"""
log = logging.getLogger(__name__)


class _DatabaseProbeTimeout(Exception):
    pass


class _DatabaseProbeUnavailable(Exception):
    pass


class _SpoolProbeUnavailable(Exception):
    pass


class _SpoolProbeLaunchFailure(_SpoolProbeUnavailable):
    pass


class _FoundryDiagnosticConnectionTester:
    def __init__(self, connector: ConnectionTester) -> None:
        self.connector = connector
        self.capabilities = connector.capabilities

    def test_connection(self, credentials: Credentials) -> ConnectionHealth:
        test = cast(
            Callable[[Credentials], ConnectionHealth] | None,
            getattr(self.connector, "test_diagnostic_connection", None),
        )
        if not callable(test):
            raise ConnectorError(
                TransferErrorCode.INTERNAL_ERROR,
                "The Foundry adapter does not support the diagnostic connection check.",
                retryable=False,
            )
        return test(credentials)


def _diagnostic_connection_tester_for(provider: str) -> ConnectionTester:
    connector = connection_tester_for(provider)
    if provider.casefold() in {"mss", "mcscop"}:
        return _FoundryDiagnosticConnectionTester(connector)
    return connector


def _test_diagnostic_connection(
    db: Session,
    *,
    run: LiveDiagnosticRun,
    user: User,
    provider: str,
    settings: Settings,
    expected_identity: tuple[str, datetime],
) -> ConnectionHealth:
    """Probe one provider without changing the saved connection's health state."""
    if _active_administrator(db, user.id) is None:
        raise DiagnosticAdministratorUnavailable()
    try:
        credentials, secret_id, revision = decrypt_user_credentials_for_run_with_revision(
            db,
            settings,
            user=user,
            provider=provider,
            request=RequestMetadata(reference_id=run.id),
            purpose="diagnostic_connection",
        )
    except ConnectionNotConfiguredError as exc:
        raise DiagnosticCredentialsStale() from exc
    if (secret_id, revision) != expected_identity:
        raise DiagnosticCredentialsStale()

    if _active_administrator(db, user.id) is None:
        raise DiagnosticAdministratorUnavailable()
    if _credential_identity(db, user.id, provider) != expected_identity:
        raise DiagnosticCredentialsStale()

    health: ConnectionHealth | None = None
    provider_error: Exception | None = None
    try:
        with (
            _diagnostic_databricks_io(run.deadline_at or utcnow() + RUN_DEADLINE)
            if provider == "databricks"
            else nullcontext()
        ):
            health = _diagnostic_connection_tester_for(provider).test_connection(credentials)
    except Exception as exc:
        provider_error = exc

    if provider == "databricks":
        _require_diagnostic_wait_authorized(db, run, user, expected_identity)
    if _active_administrator(db, user.id) is None:
        raise DiagnosticAdministratorUnavailable()
    if _credential_identity(db, user.id, provider) != expected_identity:
        raise DiagnosticCredentialsStale()
    if provider_error is not None:
        raise provider_error
    if health is None:
        raise ConnectorError(
            TransferErrorCode.PROVIDER_UNAVAILABLE,
            "The provider returned no connection result.",
        )
    return health


def create_diagnostic_run(
    db: Session,
    *,
    user: User,
    settings: Settings,
    submission_key: str | None = None,
    smoke_preview_id: str | None = None,
) -> LiveDiagnosticRun:
    from app.services.diagnostic_scratch import require_current_preview, scratch_approvals
    from app.services.diagnostic_smoke_fixture import (
        CHECK,
        MANIFEST,
        SCENARIO,
        SUITE,
        manifest_matches,
    )
    from app.services.submission_admission import (
        SubmissionsPaused,
        require_new_submission,
        submissions_paused,
    )

    preview = None
    approval = None
    if (
        smoke_preview_id is None
        and submission_key
        and submission_key.startswith(("smoke:", "matrix:"))
    ):
        raise ValueError("The submission key is reserved for diagnostic smoke transfers.")
    if smoke_preview_id is not None:
        preview = db.scalar(
            select(LiveDiagnosticPreview)
            .where(
                LiveDiagnosticPreview.id == smoke_preview_id,
                LiveDiagnosticPreview.user_id == user.id,
            )
            .with_for_update()
        )
        if preview is None:
            raise LookupError("Diagnostic preview not found.")
        if _active_administrator(db, user.id) is None:
            raise PermissionError("An active administrator is required.")
        if preview.accepted_suite_id:
            existing = owned_diagnostic_run(db, run_id=preview.accepted_suite_id, user_id=user.id)
            if (
                existing.suite_version != SUITE
                or existing.submission_key != f"smoke:{preview.id}"
                or existing.approval_digest != preview.approval_digest
                or existing.credential_bindings_json != preview.bindings_json
            ):
                raise ValueError("The accepted preview does not match the original smoke suite.")
            return existing
        preview = require_current_preview(
            db, preview_id=preview.id, user_id=user.id, settings=settings
        )
        bindings = json.loads(preview.bindings_json)
        if (
            preview.status != "accepted"
            or preview.provider != "postgres"
            or preview.scenario_id != SCENARIO
            or not manifest_matches(bindings)
            or bindings.get("execution_mode") != ("demo" if settings.is_demo_mode else "live")
            or bindings["limits"]["rows"] < MANIFEST["rows"]
            or bindings["limits"]["bytes"] < MANIFEST["bytes"]
            or settings.pipeline_max_source_bytes < MANIFEST["bytes"]
        ):
            raise ValueError(
                "Create and accept a current PostgreSQL smoke preview with sufficient limits."
            )
        approval = next(
            item for item in scratch_approvals(settings) if item.approval_id == preview.approval_id
        )
        submission_key = f"smoke:{preview.id}"
    submission_key = submission_key or str(uuid.uuid4())
    existing = db.scalar(
        select(LiveDiagnosticRun).where(
            LiveDiagnosticRun.user_id == user.id,
            LiveDiagnosticRun.submission_key == submission_key,
        )
    )
    if existing is not None:
        return existing
    if submissions_paused(db):
        raise SubmissionsPaused()
    reconcile_stale_diagnostic_runs(db)
    active = active_diagnostic_run(db, user_id=user.id)
    if active is not None:
        existing = db.scalar(
            select(LiveDiagnosticRun).where(
                LiveDiagnosticRun.user_id == user.id,
                LiveDiagnosticRun.submission_key == submission_key,
            )
        )
        if existing is not None:
            return existing
        raise DiagnosticRunBusy()
    deployment_active = db.scalar(
        select(LiveDiagnosticRun.id).where(LiveDiagnosticRun.active_slot == "deployment").limit(1)
    )
    if deployment_active is not None:
        existing = db.scalar(
            select(LiveDiagnosticRun).where(
                LiveDiagnosticRun.user_id == user.id,
                LiveDiagnosticRun.submission_key == submission_key,
            )
        )
        if existing is not None:
            return existing
        raise DiagnosticRunBusy()
    planned_checks: list[dict[str, object]] = [
        {"key": "deployment.database", "label": "Application database", "status": "pending"},
        {"key": "deployment.spool", "label": "Private transfer storage", "status": "pending"},
        {"key": "deployment.schema", "label": "Database schema", "status": "pending"},
    ]
    for provider in ("postgres",) if preview is not None else PROVIDER_LABELS:
        enabled = provider != "databricks" or settings.pipeline_enable_databricks
        connection_label = (
            "Databricks management API and compute visibility"
            if provider == "databricks"
            else f"{PROVIDER_LABELS[provider]} connection"
        )
        planned_checks.append(
            {
                "key": f"{provider}.connection",
                "label": connection_label,
                "status": "pending" if enabled else "disabled",
                **({} if enabled else {"code": "provider_disabled"}),
            }
        )
        if provider == "databricks":
            planned_checks.append(
                {
                    "key": "databricks.compute",
                    "label": "Databricks compute readiness",
                    "status": "pending" if enabled else "disabled",
                    **({} if enabled else {"code": "provider_disabled"}),
                }
            )
        planned_checks.append(
            {
                "key": f"{provider}.catalog",
                "label": f"{CATALOG_LABELS[provider]} access",
                "status": "pending" if enabled else "disabled",
                **({} if enabled else {"code": "provider_disabled"}),
            }
        )
    planned_checks[0]["report_gates"] = report_gates(settings)
    if preview is not None:
        planned_checks.append(
            {"key": CHECK, "label": "CSV to PostgreSQL smoke transfer", "status": "pending"}
        )
    require_new_submission(db)
    run = LiveDiagnosticRun(
        id=str(uuid.uuid4()),
        suite_version=SUITE if preview is not None else "readiness-v1",
        approval_digest=preview.approval_digest if preview is not None else None,
        approval_snapshot_json=approval.model_dump_json() if approval is not None else "{}",
        credential_bindings_json=preview.bindings_json if preview is not None else "{}",
        user_id=user.id,
        app_version=APP_VERSION,
        status="queued",
        active_slot="deployment",
        submission_key=submission_key,
        deadline_at=utcnow() + RUN_DEADLINE,
        mode="demo" if settings.is_demo_mode else "live",
        checks_json=json.dumps(planned_checks, separators=(",", ":")),
    )
    db.add(run)
    try:
        if preview is not None:
            db.flush()
            preview.accepted_suite_id = run.id
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.scalar(
            select(LiveDiagnosticRun).where(
                LiveDiagnosticRun.user_id == user.id,
                LiveDiagnosticRun.submission_key == submission_key,
            )
        )
        if existing is not None:
            return existing
        raise DiagnosticRunBusy() from None
    db.refresh(run)
    return run


def list_diagnostic_runs(db: Session, *, user_id: str) -> list[LiveDiagnosticRun]:
    recent_run_ids = (
        select(LiveDiagnosticRun.id)
        .where(LiveDiagnosticRun.user_id == user_id)
        .order_by(LiveDiagnosticRun.created_at.desc())
        .limit(HISTORY_LIMIT)
    )
    unresolved_resource_run_ids = (
        select(LiveDiagnosticResource.run_id)
        .join(LiveDiagnosticRun, LiveDiagnosticRun.id == LiveDiagnosticResource.run_id)
        .where(
            LiveDiagnosticRun.user_id == user_id,
            LiveDiagnosticResource.state.not_in(("removed", "resolved")),
        )
    )
    unresolved_child_run_ids = (
        select(LiveDiagnosticChild.run_id)
        .join(LiveDiagnosticRun, LiveDiagnosticRun.id == LiveDiagnosticChild.run_id)
        .where(
            LiveDiagnosticRun.user_id == user_id,
            LiveDiagnosticChild.dispatch_state.in_(
                ("prepared", "dispatching", "linked", "uncertain")
            ),
        )
    )
    return list(
        db.scalars(
            select(LiveDiagnosticRun)
            .where(
                LiveDiagnosticRun.user_id == user_id,
                or_(
                    LiveDiagnosticRun.id.in_(recent_run_ids),
                    LiveDiagnosticRun.id.in_(unresolved_resource_run_ids),
                    LiveDiagnosticRun.id.in_(unresolved_child_run_ids),
                ),
            )
            .order_by(LiveDiagnosticRun.created_at.desc())
        ).all()
    )


def active_diagnostic_run(db: Session, *, user_id: str) -> LiveDiagnosticRun | None:
    return db.scalar(
        select(LiveDiagnosticRun)
        .where(
            LiveDiagnosticRun.user_id == user_id,
            LiveDiagnosticRun.status.in_(ACTIVE_DIAGNOSTIC_STATUSES),
        )
        .order_by(LiveDiagnosticRun.created_at.desc())
        .limit(1)
    )


def deployment_diagnostic_run(db: Session) -> LiveDiagnosticRun | None:
    return db.scalar(
        select(LiveDiagnosticRun)
        .where(LiveDiagnosticRun.active_slot == "deployment")
        .order_by(LiveDiagnosticRun.created_at.asc())
        .limit(1)
    )


def request_diagnostic_cancel(db: Session, *, run_id: str, user_id: str) -> LiveDiagnosticRun:
    run = db.scalar(
        select(LiveDiagnosticRun)
        .where(LiveDiagnosticRun.id == run_id, LiveDiagnosticRun.user_id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if run is None:
        raise LookupError("Diagnostic run not found.")
    if run.status in ACTIVE_DIAGNOSTIC_STATUSES:
        run.cancel_requested_at = utcnow()
        children = db.scalars(
            select(LiveDiagnosticChild)
            .where(
                LiveDiagnosticChild.run_id == run.id,
                LiveDiagnosticChild.dispatch_state.in_(
                    ("prepared", "dispatching", "linked", "uncertain")
                ),
            )
            .with_for_update()
        ).all()
        from app.services.pipeline_runs import (
            TERMINAL_STATUSES,
            request_cancel,
        )

        for child in children:
            pipeline_run = (
                db.get(PipelineRun, child.pipeline_run_id)
                if child.pipeline_run_id
                else find_diagnostic_child_run(db, child)
            )
            if pipeline_run is None or pipeline_run.status in TERMINAL_STATUSES:
                continue
            request_cancel(
                db,
                user=run.user,
                run_id=pipeline_run.id,
            )
        db.commit()
        db.refresh(run)
    return run


def diagnostic_child_cancel_requested(db: Session, *, pipeline_run_id: str) -> bool:
    """Poll the parent suite cancellation and deadline at pipeline safe points."""
    state = db.execute(
        select(LiveDiagnosticRun.cancel_requested_at, LiveDiagnosticRun.deadline_at)
        .join(LiveDiagnosticChild, LiveDiagnosticChild.run_id == LiveDiagnosticRun.id)
        .where(LiveDiagnosticChild.pipeline_run_id == pipeline_run_id)
    )
    parent_state = state.one_or_none()
    if parent_state is None:
        return False
    return bool(
        parent_state.cancel_requested_at is not None
        or (parent_state.deadline_at is not None and parent_state.deadline_at <= utcnow())
    )


def prepare_diagnostic_child(
    db: Session,
    *,
    run: LiveDiagnosticRun,
    check_key: str,
    pipeline_definition_id: str,
    preview_id: str | None = None,
    settings: Settings | None = None,
) -> LiveDiagnosticChild:
    """Persist deterministic dispatch intent before the caller enqueues a pipeline run."""
    worker_token = run.worker_token
    locked_run = db.scalar(
        select(LiveDiagnosticRun)
        .where(LiveDiagnosticRun.id == run.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if (
        locked_run is None
        or locked_run.status != "running"
        or locked_run.active_slot != "deployment"
        or locked_run.worker_token is None
        or locked_run.worker_token != worker_token
        or locked_run.lease_expires_at is None
        or locked_run.lease_expires_at <= utcnow()
    ):
        raise DiagnosticLeaseLost()
    run = locked_run
    token = hashlib.sha256(f"diagnostic:{run.id}:{check_key}".encode()).hexdigest()
    child = db.scalar(
        select(LiveDiagnosticChild).where(
            LiveDiagnosticChild.run_id == run.id,
            LiveDiagnosticChild.check_key == check_key,
        )
    )
    if child is not None:
        if (
            child.pipeline_definition_id != pipeline_definition_id
            or child.user_id != run.user_id
            or child.preview_id != preview_id
        ):
            raise ValueError("The diagnostic child does not match its persisted dispatch intent.")
        if run.suite_version == "route-matrix-v1":
            from app.config import get_settings
            from app.services.diagnostic_matrix import preview_for_phase, validate_phase

            authority = settings or get_settings()
            preview = preview_for_phase(db, run, check_key, authority)
            definition = db.get(PipelineDefinition, pipeline_definition_id)
            if preview.id != child.preview_id or definition is None:
                raise ValueError("The matrix child binding changed.")
            validate_phase(
                db,
                run=run,
                check=check_key,
                preview=preview,
                definition=definition,
                settings=authority,
            )
        elif child.preview_id is not None:
            from app.config import get_settings
            from app.services.diagnostic_scratch import (
                require_current_preview,
                require_preview_matches_pipeline,
                scratch_approvals,
            )

            authority = settings or get_settings()
            preview = require_current_preview(
                db,
                preview_id=child.preview_id,
                user_id=run.user_id,
                settings=authority,
                allow_expired_linked_run=True,
            )
            definition = db.get(PipelineDefinition, pipeline_definition_id)
            approval = next(
                (
                    item
                    for item in scratch_approvals(authority)
                    if item.approval_id == preview.approval_id
                ),
                None,
            )
            if (
                definition is None
                or approval is None
                or run.approval_digest != preview.approval_digest
                or run.credential_bindings_json != preview.bindings_json
                or preview.accepted_suite_id not in {None, run.id}
            ):
                raise ValueError("The diagnostic child preview binding is no longer current.")
            require_preview_matches_pipeline(
                preview,
                approval=approval,
                user_id=run.user_id,
                source_provider=definition.source_provider,
                source_locator=json.loads(definition.source_locator_json or "{}"),
                destination_provider=definition.destination_provider,
                destination_locator=json.loads(definition.destination_locator_json or "{}"),
                write_mode=definition.write_mode,
                destination_create=definition.destination_create,
            )
        elif run.approval_digest is not None:
            raise ValueError("The diagnostic suite's accepted preview binding is required.")
        return child
    if run.cancel_requested_at is not None or (
        run.deadline_at is not None and run.deadline_at <= utcnow()
    ):
        raise ValueError("The diagnostic suite is not accepting child transfers.")
    try:
        checks = json.loads(run.checks_json)
    except (TypeError, ValueError):
        checks = []
    if not isinstance(checks, list) or not any(
        isinstance(item, dict) and item.get("key") == check_key and item.get("status") == "pending"
        for item in checks
    ):
        raise ValueError("The diagnostic transfer check is not pending in this suite.")
    definition = db.get(PipelineDefinition, pipeline_definition_id)
    if definition is None or definition.user_id != run.user_id:
        raise ValueError("The diagnostic pipeline definition is unavailable.")
    if definition.diagnostic_suite_id not in {None, run.id}:
        raise ValueError("The diagnostic pipeline belongs to another suite.")
    preview = None
    if run.suite_version == "route-matrix-v1":
        from app.config import get_settings
        from app.services.diagnostic_matrix import preview_for_phase, validate_phase

        authority = settings or get_settings()
        preview = preview_for_phase(db, run, check_key, authority)
        if preview.id != preview_id:
            raise ValueError("The matrix phase preview changed.")
        validate_phase(
            db, run=run, check=check_key, preview=preview, definition=definition, settings=authority
        )
    elif preview_id is not None:
        from app.config import get_settings
        from app.services.diagnostic_scratch import (
            require_current_preview,
            require_preview_matches_pipeline,
            scratch_approvals,
        )

        authority = settings or get_settings()
        preview = require_current_preview(
            db,
            preview_id=preview_id,
            user_id=run.user_id,
            settings=authority,
            allow_expired_linked_run=run.suite_version
            in {"csv-postgres-smoke-v1", "route-matrix-v1"},
        )
        if preview.status != "accepted" or preview.accepted_suite_id not in {None, run.id}:
            raise ValueError("Accept an unexpired preview before dispatching its transfer.")
        approval = next(
            (
                item
                for item in scratch_approvals(authority)
                if item.approval_id == preview.approval_id
            ),
            None,
        )
        if approval is None:
            raise ValueError("The operator scratch approval is no longer available.")
        require_preview_matches_pipeline(
            preview,
            approval=approval,
            user_id=run.user_id,
            source_provider=definition.source_provider,
            source_locator=json.loads(definition.source_locator_json or "{}"),
            destination_provider=definition.destination_provider,
            destination_locator=json.loads(definition.destination_locator_json or "{}"),
            write_mode=definition.write_mode,
            destination_create=definition.destination_create,
        )
        if run.approval_digest not in {None, preview.approval_digest}:
            raise ValueError("The diagnostic suite is already bound to another preview.")
        run.approval_snapshot_json = approval.model_dump_json()
        run.approval_digest = preview.approval_digest
        run.credential_bindings_json = preview.bindings_json
    elif run.approval_digest is not None:
        raise ValueError("The diagnostic suite's accepted preview binding is required.")
    definition.diagnostic_suite_id = run.id
    definition.diagnostic_check_key = check_key
    child = LiveDiagnosticChild(
        run_id=run.id,
        user_id=run.user_id,
        check_key=check_key,
        pipeline_definition_id=pipeline_definition_id,
        idempotency_token=token,
        dispatch_state="prepared",
        preview_id=preview.id if preview is not None else None,
    )
    db.add(child)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        child = db.scalar(
            select(LiveDiagnosticChild).where(
                LiveDiagnosticChild.run_id == run.id,
                LiveDiagnosticChild.check_key == check_key,
            )
        )
        if (
            child is None
            or child.pipeline_definition_id != pipeline_definition_id
            or child.preview_id != (preview.id if preview is not None else None)
        ):
            raise ValueError(
                "The diagnostic dispatch intent conflicts with another request."
            ) from None
    db.refresh(child)
    return child


def dispatch_diagnostic_child(
    db: Session,
    *,
    run: LiveDiagnosticRun,
    check_key: str,
    pipeline: PipelineDefinition,
    catalog: CatalogAccess,
    enqueue: Callable[[str, str, str], PipelineRun],
    csv_source_schema: ObjectSchema | None = None,
    preview_id: str | None = None,
    settings: Settings | None = None,
) -> PipelineRun | None:
    """Persist dispatch intent, run ordinary preflight, then use idempotent enqueue."""
    expected_worker_token = run.worker_token
    target_identity = diagnostic_resource_identity(db, user_id=pipeline.user_id, pipeline=pipeline)
    require_diagnostic_target_available(
        db,
        user_id=pipeline.user_id,
        provider=pipeline.destination_provider.casefold(),
        resource_identity=target_identity,
        legacy_resource_identity=diagnostic_target_identity(pipeline),
        exclude_run_id=run.id,
        exclude_preview_id=preview_id,
        destination_locator=json.loads(pipeline.destination_locator_json or "{}"),
    )
    child = prepare_diagnostic_child(
        db,
        run=run,
        check_key=check_key,
        pipeline_definition_id=pipeline.id,
        preview_id=preview_id,
        settings=settings,
    )
    existing = find_diagnostic_child_run(db, child)
    if existing is not None:
        _yield_diagnostic_run_for_child(db, run, child)
        return existing
    if child.dispatch_state == "uncertain":
        raise ValueError("The diagnostic dispatch needs reconciliation before it can continue.")
    if child.dispatch_state not in {"prepared", "dispatching"}:
        raise ValueError("The diagnostic transfer check has already reached a terminal state.")

    from app.services.pipeline_preflight import PipelineReadinessError, read_only_pipeline_preflight
    from app.services.pipeline_runs import snapshot_from_definition

    try:
        read_only_pipeline_preflight(
            catalog,
            snapshot_from_definition(pipeline),
            csv_source_schema,
        )
    except PipelineReadinessError as exc:
        code = exc.reason_code if exc.reason_code in REPORT_CODES else "transfer_blocked"
        finalized = _finish_waiting_diagnostic_child(
            db,
            run=run,
            child=child,
            child_state="failed",
            status="queued",
            code=code,
            check_status="blocked",
            pending_code="diagnostic_not_run",
            details={"preflight_reason": code},
            terminal=False,
        )
        if not finalized:
            raise DiagnosticLeaseLost() from exc
        return None

    db.refresh(run)
    if (
        run.status != "running"
        or run.worker_token is None
        or run.worker_token != expected_worker_token
        or run.lease_expires_at is None
        or run.lease_expires_at <= utcnow()
    ):
        raise DiagnosticLeaseLost()
    if run.cancel_requested_at is not None:
        finalized = _finish_waiting_diagnostic_child(
            db,
            run=run,
            child=child,
            child_state="cancelled",
            status="cancelled",
            code="transfer_cancelled",
            check_status="skipped",
            pending_code="diagnostic_cancelled",
        )
        if not finalized:
            raise DiagnosticLeaseLost()
        raise DiagnosticCancelled()
    if run.deadline_at is not None and run.deadline_at <= utcnow():
        finalized = _finish_waiting_diagnostic_child(
            db,
            run=run,
            child=child,
            child_state="failed",
            status="completed_with_failures",
            code="transfer_deadline_expired",
            check_status="failed",
            pending_code="diagnostic_deadline_expired",
        )
        if not finalized:
            raise DiagnosticLeaseLost()
        raise DiagnosticDeadlineExpired()
    if child.preview_id is not None:
        from app.config import get_settings
        from app.services.diagnostic_scratch import (
            create_resource_intent,
            require_current_preview,
        )

        authority = settings or get_settings()
        preview = require_current_preview(
            db,
            preview_id=child.preview_id,
            user_id=run.user_id,
            settings=authority,
            allow_expired_linked_run=run.suite_version
            in {"csv-postgres-smoke-v1", "route-matrix-v1"},
        )
        if preview.status != "accepted" or preview.accepted_suite_id not in {None, run.id}:
            raise ValueError("The accepted diagnostic preview is already linked elsewhere.")
        preview.accepted_suite_id = run.id
        destination = json.loads(preview.target_locator_json)
        intent_key = check_key
        intent_write = pipeline.write_mode
        if run.suite_version == "route-matrix-v1":
            from app.services.diagnostic_matrix_catalog import scenario_for_check

            scenario, _ = scenario_for_check(check_key)
            intent_key = scenario.key
            intent_write = scenario.write_mode
        create_resource_intent(
            db,
            run_id=run.id,
            check_key=intent_key,
            provider=pipeline.destination_provider.casefold(),
            kind="pipeline_destination",
            intent={
                "preview_id": preview.id,
                "target_locator": destination,
                "write_mode": intent_write,
            },
            binding_digest=preview.approval_digest,
            resource_identity=preview.resource_identity,
            preview_id=preview.id,
        )
    result = execute_dml(
        db,
        update(LiveDiagnosticChild)
        .where(
            LiveDiagnosticChild.id == child.id,
            LiveDiagnosticChild.dispatch_state.in_(("prepared", "dispatching")),
        )
        .values(dispatch_state="dispatching", updated_at=utcnow()),
    )
    if result.rowcount != 1:
        db.rollback()
        raise DiagnosticLeaseLost()
    db.commit()
    if not run.worker_token:
        raise DiagnosticLeaseLost()
    pipeline_run = enqueue(child.id, child.idempotency_token, run.worker_token)
    attach_diagnostic_child(db, child=child, pipeline_run=pipeline_run)
    _yield_diagnostic_run_for_child(db, run, child)
    return pipeline_run


def attach_diagnostic_child(
    db: Session,
    *,
    child: LiveDiagnosticChild,
    pipeline_run: PipelineRun,
) -> LiveDiagnosticChild:
    db.refresh(child)
    if (
        pipeline_run.user_id != child.user_id
        or pipeline_run.pipeline_definition_id != child.pipeline_definition_id
        or pipeline_run.idempotency_token != child.idempotency_token
    ):
        execute_dml(
            db,
            update(LiveDiagnosticChild)
            .where(
                LiveDiagnosticChild.id == child.id,
                LiveDiagnosticChild.dispatch_state.in_(("prepared", "dispatching", "linked")),
            )
            .values(dispatch_state="uncertain", updated_at=utcnow()),
        )
        db.commit()
        db.refresh(child)
        raise ValueError("The queued pipeline run does not match its diagnostic dispatch intent.")
    if child.dispatch_state not in {"prepared", "dispatching", "linked"}:
        return child
    if child.pipeline_run_id not in {None, pipeline_run.id}:
        execute_dml(
            db,
            update(LiveDiagnosticChild)
            .where(
                LiveDiagnosticChild.id == child.id,
                LiveDiagnosticChild.dispatch_state.in_(("prepared", "dispatching", "linked")),
            )
            .values(dispatch_state="uncertain", updated_at=utcnow()),
        )
        db.commit()
        db.refresh(child)
        raise ValueError("The diagnostic child is linked to a different pipeline run.")
    result = execute_dml(
        db,
        update(LiveDiagnosticChild)
        .where(
            LiveDiagnosticChild.id == child.id,
            LiveDiagnosticChild.dispatch_state.in_(("prepared", "dispatching", "linked")),
            or_(
                LiveDiagnosticChild.pipeline_run_id.is_(None),
                LiveDiagnosticChild.pipeline_run_id == pipeline_run.id,
            ),
        )
        .values(
            pipeline_run_id=pipeline_run.id,
            dispatch_state="linked",
            updated_at=utcnow(),
        ),
    )
    if result.rowcount != 1:
        db.rollback()
        db.refresh(child)
        return child
    db.commit()
    db.refresh(child)
    return child


def find_diagnostic_child_run(db: Session, child: LiveDiagnosticChild) -> PipelineRun | None:
    run = db.scalar(
        select(PipelineRun).where(
            PipelineRun.user_id == child.user_id,
            PipelineRun.idempotency_token == child.idempotency_token,
        )
    )
    if run is None:
        return None
    if run.pipeline_definition_id != child.pipeline_definition_id:
        execute_dml(
            db,
            update(LiveDiagnosticChild)
            .where(
                LiveDiagnosticChild.id == child.id,
                LiveDiagnosticChild.dispatch_state.in_(("prepared", "dispatching", "linked")),
            )
            .values(dispatch_state="uncertain", updated_at=utcnow()),
        )
        db.commit()
        db.refresh(child)
        return None
    attach_diagnostic_child(db, child=child, pipeline_run=run)
    return run


def _yield_diagnostic_run_for_child(
    db: Session, run: LiveDiagnosticRun, child: LiveDiagnosticChild
) -> None:
    now = utcnow()
    result = execute_dml(
        db,
        update(LiveDiagnosticRun)
        .where(
            LiveDiagnosticRun.id == run.id,
            LiveDiagnosticRun.status == "running",
            LiveDiagnosticRun.worker_token == run.worker_token,
            LiveDiagnosticRun.lease_expires_at > now,
        )
        .values(
            status="waiting_child",
            worker_token=None,
            lease_expires_at=None,
        ),
    )
    if result.rowcount != 1:
        db.rollback()
        raise DiagnosticLeaseLost()
    db.commit()
    db.refresh(run)
    db.refresh(child)


def _update_diagnostic_run_state(
    db: Session,
    run: LiveDiagnosticRun,
    *,
    status: str,
    terminal: bool,
) -> bool:
    statement = update(LiveDiagnosticRun).where(
        LiveDiagnosticRun.id == run.id,
        LiveDiagnosticRun.status == run.status,
        LiveDiagnosticRun.worker_token == run.worker_token,
        LiveDiagnosticRun.lease_expires_at == run.lease_expires_at,
        LiveDiagnosticRun.checks_json == run.checks_json,
        LiveDiagnosticRun.active_slot == "deployment",
    )
    result = execute_dml(
        db,
        statement.values(
            status=status,
            active_slot=None if terminal else "deployment",
            worker_token=None,
            lease_expires_at=None,
            finished_at=utcnow() if terminal else None,
        ),
    )
    if result.rowcount != 1:
        db.rollback()
        return False
    db.commit()
    db.refresh(run)
    return True


def _finish_waiting_diagnostic_child(
    db: Session,
    *,
    run: LiveDiagnosticRun,
    child: LiveDiagnosticChild,
    child_state: str,
    status: str,
    code: str,
    check_status: str,
    pending_code: str,
    details: dict[str, str] | None = None,
    terminal: bool = True,
    hold_pipeline: PipelineDefinition | None = None,
    hold_connection_identity: str | None = None,
) -> bool:
    """Commit child outcome, report progress, target hold, and parent transition together."""

    expected_parent = (
        run.status,
        run.worker_token,
        run.checks_json,
        run.lease_expires_at,
    )
    expected_child_state = child.dispatch_state
    # Keep the same suite -> child lock order used by enqueue and cancellation.
    db.scalar(
        select(LiveDiagnosticRun)
        .where(LiveDiagnosticRun.id == run.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    db.scalar(
        select(LiveDiagnosticChild)
        .where(LiveDiagnosticChild.id == child.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    original_checks_json = expected_parent[2]
    checks = json.loads(original_checks_json)
    now = utcnow()
    completed_at = now.isoformat()
    for item in checks:
        if item.get("key") == child.check_key and item.get("status") in {"pending", "running"}:
            item.update(
                status=check_status,
                code=code,
                completed_at=completed_at,
            )
            if details is not None:
                item["details"] = details
        elif terminal and item.get("status") in {"pending", "running"}:
            item.update(
                status="skipped",
                code=pending_code,
                completed_at=completed_at,
            )

    child_result = execute_dml(
        db,
        update(LiveDiagnosticChild)
        .where(
            LiveDiagnosticChild.id == child.id,
            LiveDiagnosticChild.run_id == run.id,
            LiveDiagnosticChild.dispatch_state == expected_child_state,
        )
        .values(dispatch_state=child_state, updated_at=now),
    )
    if child_result.rowcount != 1:
        db.rollback()
        return False
    if (
        (
            child.check_key == "diagnostic.transfer.csv_postgres_smoke"
            or child.check_key.startswith("matrix.")
        )
        and child_state in {"failed", "cancelled"}
        and child.pipeline_run_id is None
        and db.scalar(
            select(PipelineRun.id)
            .where(
                PipelineRun.user_id == child.user_id,
                PipelineRun.idempotency_token == child.idempotency_token,
            )
            .limit(1)
        )
        is None
    ):
        # A fenced, abandoned dispatch with no durable child never acquired the
        # write. Release only its planned resource, never an uncertain creation.
        db.execute(
            update(LiveDiagnosticResource)
            .where(
                LiveDiagnosticResource.run_id == child.run_id,
                LiveDiagnosticResource.check_key == child.check_key.removesuffix(".seed"),
                LiveDiagnosticResource.preview_id == child.preview_id,
                LiveDiagnosticResource.state == "planned",
            )
            .values(state="failed", cleanup_status="not_started")
        )
    if child_state == "uncertain":
        _record_uncertain_diagnostic_target(
            db,
            child=child,
            pipeline=hold_pipeline,
            connection_identity=hold_connection_identity,
        )

    result = execute_dml(
        db,
        update(LiveDiagnosticRun)
        .where(
            LiveDiagnosticRun.id == run.id,
            LiveDiagnosticRun.status == expected_parent[0],
            LiveDiagnosticRun.worker_token == expected_parent[1],
            LiveDiagnosticRun.checks_json == expected_parent[2],
            LiveDiagnosticRun.active_slot == "deployment",
            *(
                [LiveDiagnosticRun.lease_expires_at > now]
                if expected_parent[0] == "running"
                else [
                    LiveDiagnosticRun.lease_expires_at == expected_parent[3],
                    LiveDiagnosticRun.lease_expires_at > now,
                ]
                if expected_parent[3] is not None
                else [LiveDiagnosticRun.lease_expires_at.is_(None)]
            ),
        )
        .values(
            checks_json=json.dumps(checks, separators=(",", ":")),
            status=status,
            active_slot=None if terminal else "deployment",
            worker_token=None,
            lease_expires_at=None,
            finished_at=now if terminal else None,
        ),
    )
    if result.rowcount != 1:
        db.rollback()
        return False
    db.commit()
    db.refresh(run)
    db.refresh(child)
    return True


def diagnostic_target_identity(pipeline: PipelineDefinition) -> str:
    try:
        destination = json.loads(pipeline.destination_locator_json)
    except (TypeError, ValueError):
        destination = {}
    return diagnostic_target_identity_for(pipeline.destination_provider, destination)


def diagnostic_target_identity_for(provider: str, destination: object) -> str:
    if provider.casefold() == "databricks":
        try:
            locator = DatabricksTableLocator.model_validate(destination)
        except ValueError as exc:
            raise ValueError("The Databricks diagnostic target identity is invalid.") from exc
        return databricks_target_key(locator)
    if provider.casefold() == "postgres":
        try:
            locator = PostgresTableLocator.model_validate(destination)
        except ValueError:
            pass
        else:
            destination = locator.model_dump(mode="json", by_alias=True)
    if isinstance(destination, BaseModel):
        destination = destination.model_dump(mode="json", by_alias=True)
    if not isinstance(destination, dict):
        destination = {}
    canonical = json.dumps(destination, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(f"{provider.casefold()}:{canonical}".encode()).hexdigest()


def diagnostic_resource_identity_for(
    provider: str, destination: object, connection_identity: str | None
) -> str:
    """Return a resource identity scoped to a stable destination endpoint when known."""
    target_identity = diagnostic_target_identity_for(provider, destination)
    if connection_identity is None:
        return target_identity
    canonical = f"{provider.casefold()}:{connection_identity}:{target_identity}"
    return hashlib.sha256(canonical.encode()).hexdigest()


def _diagnostic_resource_identity(
    pipeline: PipelineDefinition, connection_identity: str | None
) -> str:
    return diagnostic_resource_identity_for(
        pipeline.destination_provider,
        json.loads(pipeline.destination_locator_json or "{}"),
        connection_identity,
    )


def diagnostic_resource_identity(db: Session, *, user_id: str, pipeline: PipelineDefinition) -> str:
    """Return a target identity scoped to its stable configured destination."""
    from app.services.destination_identity import destination_connection_identity

    return _diagnostic_resource_identity(
        pipeline,
        destination_connection_identity(
            db, user_id=user_id, provider=pipeline.destination_provider
        ),
    )


def _record_uncertain_diagnostic_target(
    db: Session,
    *,
    child: LiveDiagnosticChild,
    pipeline: PipelineDefinition | None,
    connection_identity: str | None,
) -> None:
    if pipeline is None:
        return
    from app.services.diagnostic_scratch import ACTIVE_RESOURCE_STATES

    identity = _diagnostic_resource_identity(pipeline, connection_identity)
    preview = db.get(LiveDiagnosticPreview, child.preview_id) if child.preview_id else None
    if (
        child.check_key == "diagnostic.transfer.csv_postgres_smoke"
        and preview is not None
        and preview.user_id == child.user_id
        and preview.accepted_suite_id == child.run_id
    ):
        identity = preview.resource_identity
    existing = db.scalar(
        select(LiveDiagnosticResource).where(
            LiveDiagnosticResource.run_id == child.run_id,
            LiveDiagnosticResource.check_key == child.check_key.removesuffix(".seed"),
            LiveDiagnosticResource.state.in_(ACTIVE_RESOURCE_STATES),
        )
    )
    if existing is None:
        db.add(
            LiveDiagnosticResource(
                run_id=child.run_id,
                check_key=child.check_key.removesuffix(".seed"),
                provider=pipeline.destination_provider.casefold(),
                resource_kind="pipeline_destination",
                resource_intent="diagnostic destination write",
                resource_identity=identity,
                approval_digest=preview.approval_digest if preview else None,
                preview_id=child.preview_id,
                state="reconciliation_required",
            )
        )
    else:
        existing.resource_identity = identity
        existing.state = "reconciliation_required"
        if preview is not None:
            existing.approval_digest = preview.approval_digest
            existing.preview_id = preview.id


def _set_diagnostic_child_check(
    db: Session,
    *,
    child: LiveDiagnosticChild,
    run: LiveDiagnosticRun,
    pipeline_run: PipelineRun,
) -> None:
    checks = json.loads(run.checks_json)
    now = datetime.now(UTC).isoformat()
    status = "running"
    code = (
        "transfer_queued"
        if pipeline_run.status == PipelineRunStatus.QUEUED.value
        else "transfer_running"
    )
    details: dict[str, str] = {
        "pipeline_run_id": pipeline_run.id,
        "pipeline_status": pipeline_run.status,
        "destination_impact": pipeline_run.data_impact or "not_applicable",
        "verification": "pending",
    }
    child.dispatch_state = "linked"

    for item in checks:
        if item.get("key") != child.check_key:
            continue
        current_status = item.get("status")
        if current_status not in {
            "passed",
            "succeeded",
            "failed",
            "missing",
            "disabled",
            "blocked",
            "skipped",
        }:
            item.update(status=status, code=code, details=details)
            item["started_at"] = item.get("started_at", now)
        break
    run.checks_json = json.dumps(checks, separators=(",", ":"))
    db.commit()


def _terminal_diagnostic_child_result(
    pipeline_run: PipelineRun,
) -> tuple[str, str, str, dict[str, str]] | None:
    details = {
        "pipeline_run_id": pipeline_run.id,
        "pipeline_status": pipeline_run.status,
        "destination_impact": pipeline_run.data_impact or "not_applicable",
        "verification": "unverified",
    }
    if pipeline_run.status == PipelineRunStatus.SUCCEEDED.value:
        return "succeeded", "succeeded", "transfer_completed_unverified", details
    if pipeline_run.status == PipelineRunStatus.CANCELLED.value:
        return "cancelled", "skipped", "transfer_cancelled", details
    if pipeline_run.status == PipelineRunStatus.BLOCKED.value:
        return "failed", "blocked", "transfer_blocked", details
    if pipeline_run.status == PipelineRunStatus.FAILED_NEEDS_RECONCILIATION.value:
        details["destination_impact"] = "uncertain"
        details["reconciliation_required"] = "true"
        return "uncertain", "failed", "transfer_reconciliation_required", details
    if pipeline_run.status == PipelineRunStatus.FAILED.value:
        return "failed", "failed", "transfer_failed", details
    return None


def reconcile_diagnostic_children(db: Session, settings: Settings | None = None) -> bool:
    """Reconcile child runs and parent progress atomically at terminal outcomes."""
    child_ids = db.scalars(
        select(LiveDiagnosticChild.id)
        .join(LiveDiagnosticRun, LiveDiagnosticRun.id == LiveDiagnosticChild.run_id)
        .where(
            LiveDiagnosticRun.active_slot == "deployment",
            LiveDiagnosticRun.status.in_(ACTIVE_DIAGNOSTIC_STATUSES),
            LiveDiagnosticChild.dispatch_state.in_(
                (
                    "prepared",
                    "dispatching",
                    "linked",
                    "uncertain",
                    "succeeded",
                    "failed",
                    "cancelled",
                )
            ),
        )
        .order_by(LiveDiagnosticChild.created_at.asc())
    ).all()
    changed = False
    for child_id in child_ids:
        child_run_id = db.scalar(
            select(LiveDiagnosticChild.run_id).where(LiveDiagnosticChild.id == child_id)
        )
        if child_run_id is None:
            continue
        # Match enqueue/cancel lock order (suite then child) so reconciliation
        # cannot deadlock dispatch admission under PostgreSQL row locking.
        run = db.scalar(
            select(LiveDiagnosticRun)
            .where(
                LiveDiagnosticRun.id == child_run_id,
                LiveDiagnosticRun.active_slot == "deployment",
                LiveDiagnosticRun.status.in_(ACTIVE_DIAGNOSTIC_STATUSES),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if run is None:
            continue
        child = db.scalar(
            select(LiveDiagnosticChild)
            .where(LiveDiagnosticChild.id == child_id)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        if child is None or child.run_id != run.id:
            continue
        terminal_child = child.dispatch_state in {
            "succeeded",
            "failed",
            "cancelled",
            "uncertain",
        }
        try:
            parent_checks = json.loads(run.checks_json)
        except (TypeError, ValueError):
            parent_checks = []
        child_check = next(
            (
                item
                for item in parent_checks
                if isinstance(item, dict) and item.get("key") == child.check_key
            ),
            None,
        )
        if (
            terminal_child
            and child_check is not None
            and child_check.get("status") in TERMINAL_DIAGNOSTIC_CHECK_STATUSES
        ):
            other_active_child_id = db.scalar(
                select(LiveDiagnosticChild.id)
                .where(
                    LiveDiagnosticChild.run_id == run.id,
                    LiveDiagnosticChild.id != child.id,
                    LiveDiagnosticChild.dispatch_state.in_(
                        ("prepared", "dispatching", "linked", "uncertain")
                    ),
                )
                .limit(1)
            )
            if other_active_child_id is not None:
                continue
            if run.status == "waiting_child":
                # Older versions committed the child and check result separately
                # from the parent transition. Preserve the already recorded check
                # result while repairing the still-active suite state.
                deadline_expired = run.deadline_at is not None and run.deadline_at <= utcnow()
                if child.dispatch_state == "uncertain":
                    parent_status, terminal, pending_code = (
                        "completed_with_failures",
                        True,
                        "diagnostic_not_run",
                    )
                elif run.cancel_requested_at is not None:
                    parent_status, terminal, pending_code = (
                        ("completed_with_failures", True, "diagnostic_deadline_expired")
                        if deadline_expired
                        else ("cancelled", True, "diagnostic_cancelled")
                    )
                elif deadline_expired:
                    parent_status, terminal, pending_code = (
                        "completed_with_failures",
                        True,
                        "diagnostic_deadline_expired",
                    )
                else:
                    parent_status, terminal, pending_code = (
                        "queued",
                        False,
                        "diagnostic_not_run",
                    )
                hold_pipeline = (
                    db.get(PipelineDefinition, child.pipeline_definition_id)
                    if child.dispatch_state == "uncertain" and child.pipeline_definition_id
                    else None
                )
                hold_pipeline_run = (
                    db.get(PipelineRun, child.pipeline_run_id)
                    if child.dispatch_state == "uncertain" and child.pipeline_run_id
                    else None
                )
                changed = (
                    _finish_waiting_diagnostic_child(
                        db,
                        run=run,
                        child=child,
                        child_state=child.dispatch_state,
                        status=parent_status,
                        code=str(child_check.get("code") or "transfer_result_recorded"),
                        check_status=str(child_check.get("status") or "failed"),
                        pending_code=pending_code,
                        details=child_check.get("details")
                        if isinstance(child_check.get("details"), dict)
                        else None,
                        terminal=terminal,
                        hold_pipeline=hold_pipeline,
                        hold_connection_identity=(
                            hold_pipeline_run.destination_connection_identity
                            if hold_pipeline_run is not None
                            else None
                        ),
                    )
                    or changed
                )
            continue
        if (
            run.deadline_at is not None
            and run.deadline_at <= utcnow()
            and run.cancel_requested_at is None
        ):
            run.cancel_requested_at = utcnow()
            db.commit()
            db.refresh(run)
        pipeline_run = (
            db.get(PipelineRun, child.pipeline_run_id)
            if child.pipeline_run_id
            else find_diagnostic_child_run(db, child)
        )
        if pipeline_run is None:
            if child.dispatch_state in {"prepared", "dispatching"}:
                if (
                    run.status == "running"
                    and run.lease_expires_at is not None
                    and run.lease_expires_at > utcnow()
                    and run.cancel_requested_at is None
                    and (run.deadline_at is None or run.deadline_at > utcnow())
                ):
                    continue
                deadline_expired = run.deadline_at is not None and run.deadline_at <= utcnow()
                cancelled = run.cancel_requested_at is not None
                terminal_status = (
                    "completed_with_failures"
                    if deadline_expired
                    else "cancelled"
                    if cancelled
                    else "queued"
                )
                terminal_code = (
                    "transfer_deadline_expired"
                    if deadline_expired
                    else "transfer_cancelled"
                    if cancelled
                    else "transfer_dispatch_interrupted"
                )
                changed = (
                    _finish_waiting_diagnostic_child(
                        db,
                        run=run,
                        child=child,
                        child_state="cancelled" if cancelled and not deadline_expired else "failed",
                        status=terminal_status,
                        code=terminal_code,
                        check_status="skipped" if cancelled and not deadline_expired else "failed",
                        pending_code="diagnostic_deadline_expired"
                        if deadline_expired
                        else "diagnostic_cancelled"
                        if cancelled
                        else "diagnostic_not_run",
                        terminal=deadline_expired or cancelled,
                    )
                    or changed
                )
            continue

        if (
            run.cancel_requested_at is not None
            and pipeline_run.cancel_requested_at is None
            and pipeline_run.status
            not in {
                PipelineRunStatus.BLOCKED.value,
                PipelineRunStatus.SUCCEEDED.value,
                PipelineRunStatus.FAILED.value,
                PipelineRunStatus.CANCELLED.value,
                PipelineRunStatus.FAILED_NEEDS_RECONCILIATION.value,
            }
        ):
            from app.services.pipeline_runs import request_cancel

            user = db.get(User, child.user_id)
            if user is not None:
                request_cancel(db, user=user, run_id=pipeline_run.id)
                db.refresh(pipeline_run)

        terminal_result = _terminal_diagnostic_child_result(pipeline_run)
        if terminal_result is not None:
            from app.services.diagnostic_smoke_fixture import CHECK

            if child.check_key == CHECK or run.suite_version == "route-matrix-v1":
                from app.config import get_settings
                from app.services.diagnostic_matrix_execution import settle_matrix
                from app.services.diagnostic_smoke import settle_smoke

                settle = settle_matrix if run.suite_version == "route-matrix-v1" else settle_smoke

                if (
                    run.status == "waiting_child"
                    and run.worker_token
                    and run.lease_expires_at
                    and run.lease_expires_at > utcnow()
                ):
                    continue
                # Only settle once the original dispatch lease is released.
                if (
                    run.status == "running"
                    and run.lease_expires_at
                    and run.lease_expires_at > utcnow()
                ):
                    continue
                settlement_token = str(uuid.uuid4())
                result = execute_dml(
                    db,
                    update(LiveDiagnosticRun)
                    .where(
                        LiveDiagnosticRun.id == run.id,
                        LiveDiagnosticRun.status == run.status,
                        LiveDiagnosticRun.worker_token == run.worker_token,
                        LiveDiagnosticRun.lease_expires_at == run.lease_expires_at,
                    )
                    .values(
                        status="waiting_child",
                        worker_token=settlement_token,
                        lease_expires_at=utcnow() + timedelta(seconds=RUN_LEASE_SECONDS),
                    ),
                )
                if result.rowcount != 1:
                    db.rollback()
                    continue
                db.commit()
                db.refresh(run)
                try:
                    with _diagnostic_heartbeat(run.id, settlement_token, status="waiting_child"):
                        try:
                            terminal_result = settle(
                                db,
                                run,
                                child,
                                pipeline_run,
                                settings or get_settings(),
                                settlement_token=settlement_token,
                            )
                        finally:
                            # All phase writes are committed inside their fences; release
                            # any read/row locks before joining the heartbeat thread.
                            db.rollback()
                except (DiagnosticCleanupUnavailable, SmokeSettlementLeaseLost):
                    db.rollback()
                    continue
                db.refresh(run)
                db.refresh(child)
                if (
                    run.status != "waiting_child"
                    or run.worker_token != settlement_token
                    or run.lease_expires_at is None
                    or run.lease_expires_at <= utcnow()
                ):
                    db.rollback()
                    continue
            child_state, check_status, check_code, details = terminal_result
            hold_pipeline = (
                db.get(PipelineDefinition, child.pipeline_definition_id)
                if child_state == "uncertain" and child.pipeline_definition_id
                else None
            )
            if child_state == "uncertain":
                parent_status = "completed_with_failures"
                pending_code = "diagnostic_not_run"
                terminal = True
            elif run.cancel_requested_at is not None:
                deadline_expired = run.deadline_at is not None and run.deadline_at <= utcnow()
                parent_status = "completed_with_failures" if deadline_expired else "cancelled"
                pending_code = (
                    "diagnostic_deadline_expired" if deadline_expired else "diagnostic_cancelled"
                )
                terminal = True
            else:
                parent_status = "queued"
                pending_code = "diagnostic_not_run"
                terminal = False
            changed = (
                _finish_waiting_diagnostic_child(
                    db,
                    run=run,
                    child=child,
                    child_state=child_state,
                    status=parent_status,
                    code=check_code,
                    check_status=check_status,
                    pending_code=pending_code,
                    details=details,
                    terminal=terminal,
                    hold_pipeline=hold_pipeline,
                    hold_connection_identity=pipeline_run.destination_connection_identity,
                )
                or changed
            )
            continue

        previous = (child.dispatch_state, run.status, run.checks_json)
        _set_diagnostic_child_check(db, child=child, run=run, pipeline_run=pipeline_run)
        if child.dispatch_state == "linked":
            if run.status != "waiting_child" or run.worker_token is not None:
                changed = (
                    _update_diagnostic_run_state(db, run, status="waiting_child", terminal=False)
                    or changed
                )
        changed = changed or previous != (child.dispatch_state, run.status, run.checks_json)
    return changed


def require_diagnostic_target_available(
    db: Session,
    *,
    user_id: str,
    provider: str,
    resource_identity: str,
    legacy_resource_identity: str | None = None,
    exclude_run_id: str | None = None,
    exclude_preview_id: str | None = None,
    destination_locator: object | None = None,
) -> None:
    from app.services.diagnostic_scratch import ACTIVE_RESOURCE_STATES

    if (
        legacy_resource_identity
        and resource_identity == legacy_resource_identity
        and provider.casefold() != "databricks"
    ):
        # A locator-only identity cannot establish that another owner's
        # connection reaches this same endpoint. Keep old and unfingerprinted
        # holds fail-closed for their owner only.
        identity_clause = and_(
            LiveDiagnosticRun.user_id == user_id,
            LiveDiagnosticResource.resource_identity == legacy_resource_identity,
        )
    elif legacy_resource_identity:
        identity_clause = or_(
            LiveDiagnosticResource.resource_identity == resource_identity,
            and_(
                LiveDiagnosticRun.user_id == user_id,
                LiveDiagnosticResource.resource_identity == legacy_resource_identity,
            ),
        )
    else:
        identity_clause = LiveDiagnosticResource.resource_identity == resource_identity
    providers = (provider,)
    preview_identities = {resource_identity}
    if provider in {"mss", "mcscop"} and destination_locator is not None:
        # MSS and MCS-COP may be two labels for the same Foundry endpoint.
        # Conservatively reserve the exact RID/branch/path globally across both
        # slots and publication modes; old locator-scoped holds remain valid.
        foundry = FoundryUploadLocator.model_validate(destination_locator)
        providers = ("mss", "mcscop")
        for label in providers:
            for publication in ("committed_upload", "preview_upload"):
                preview_identities.add(
                    diagnostic_target_identity_for(
                        label, foundry.model_copy(update={"publication": publication})
                    )
                )
        identity_clause = or_(
            LiveDiagnosticResource.resource_identity.in_(preview_identities),
            and_(
                LiveDiagnosticResource.resource_kind == "foundry_dataset",
                LiveDiagnosticResource.remote_identity == foundry.dataset_rid,
            ),
        )
    resource_query = (
        select(LiveDiagnosticResource.id)
        .join(LiveDiagnosticRun, LiveDiagnosticRun.id == LiveDiagnosticResource.run_id)
        .where(
            LiveDiagnosticResource.provider.in_(providers),
            # Existing holds used a locator-only identity before connection
            # fingerprints were persisted. Keep them fail-closed for the same
            # credential owner while new holds are endpoint-scoped.
            identity_clause,
            LiveDiagnosticResource.state.in_(ACTIVE_RESOURCE_STATES),
        )
    )
    if exclude_run_id:
        resource_query = resource_query.where(LiveDiagnosticResource.run_id != exclude_run_id)
    if db.scalar(resource_query.limit(1)) is not None:
        raise ValueError("The diagnostic target is held for reconciliation.")

    from app.services.diagnostic_scratch import reserved_preview_query

    for identity in preview_identities:
        preview_query = reserved_preview_query(identity).where(
            LiveDiagnosticPreview.provider.in_(providers)
        )
        if exclude_preview_id:
            preview_query = preview_query.where(LiveDiagnosticPreview.id != exclude_preview_id)
        if db.scalar(preview_query.limit(1)) is not None:
            raise ValueError("The diagnostic target is reserved by an active preview.")


def list_diagnostic_resources(
    db: Session, *, run_id: str, user_id: str
) -> list[LiveDiagnosticResource]:
    """List resources for an administrator's diagnostic suite."""
    return list(
        db.scalars(
            select(LiveDiagnosticResource)
            .join(LiveDiagnosticRun, LiveDiagnosticRun.id == LiveDiagnosticResource.run_id)
            .where(LiveDiagnosticResource.run_id == run_id, LiveDiagnosticRun.user_id == user_id)
            .order_by(LiveDiagnosticResource.created_at, LiveDiagnosticResource.id)
        ).all()
    )


def resolve_diagnostic_resource(
    db: Session, *, resource_id: str, user_id: str
) -> LiveDiagnosticResource:
    """Clear a target hold after its owner reconciles the provider resource."""
    # Check visibility before revealing whether this resource is locked.
    if (
        db.scalar(
            select(LiveDiagnosticResource.id)
            .join(LiveDiagnosticRun, LiveDiagnosticRun.id == LiveDiagnosticResource.run_id)
            .where(LiveDiagnosticResource.id == resource_id, LiveDiagnosticRun.user_id == user_id)
        )
        is None
    ):
        raise LookupError("Diagnostic resource not found.")
    with diagnostic_cleanup_lock(db, resource_id):
        resource, _, previous_state = _confirm_diagnostic_cleanup(
            db, resource_id=resource_id, user_id=user_id
        )
        if previous_state is not None:
            db.commit()
            db.refresh(resource)
        return resource


def confirm_diagnostic_cleanup_as_operator(
    db: Session, *, resource_id: str, operator_uid: int, operator_account: str | None
) -> bool:
    """Record manual scratch cleanup confirmation from the deployment CLI."""
    from app.services.audit import record_event

    with diagnostic_cleanup_lock(db, resource_id):
        resource, suite, previous_state = _confirm_diagnostic_cleanup(
            db, resource_id=resource_id, user_id=None
        )
        if previous_state is None:
            return False
        record_event(
            db,
            "diagnostic.resource.cleanup_confirmed",
            target=suite.user,
            detail={
                "run_id": suite.id,
                "resource_id": resource.id,
                "check_key": resource.check_key,
                "provider": resource.provider,
                "previous_state": previous_state,
                "source": "operator_command",
                "cleanup_confirmed": True,
                "operator_uid": operator_uid,
                "operator_account": operator_account,
            },
        )
        db.commit()
    return True


def _confirm_diagnostic_cleanup(
    db: Session, *, resource_id: str, user_id: str | None
) -> tuple[LiveDiagnosticResource, LiveDiagnosticRun, str | None]:
    """Apply the shared cleanup checks and release one hold in the caller's transaction."""
    from app.services.diagnostic_scratch import ACTIVE_RESOURCE_STATES
    from app.services.pipeline_runs import reconciliation_review_pending
    from app.services.pipeline_state import ACTIVE_STATUSES

    statement = (
        select(LiveDiagnosticResource, LiveDiagnosticRun)
        .join(LiveDiagnosticRun, LiveDiagnosticRun.id == LiveDiagnosticResource.run_id)
        .where(LiveDiagnosticResource.id == resource_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if user_id is not None:
        statement = statement.where(LiveDiagnosticRun.user_id == user_id)
    row = db.execute(statement).one_or_none()
    if row is None:
        raise LookupError("Diagnostic resource not found.")
    resource, suite = row
    if suite.status in ACTIVE_DIAGNOSTIC_STATUSES and (
        user_id is None
        or resource.check_key == "diagnostic.transfer.csv_postgres_smoke"
        or resource.check_key.startswith("matrix.")
    ):
        raise ValueError("Wait until the diagnostic suite finishes before resolving its resource.")
    if resource.state not in ACTIVE_RESOURCE_STATES:
        return resource, suite, None

    children = db.scalars(
        select(LiveDiagnosticChild).where(
            LiveDiagnosticChild.run_id == suite.id,
            LiveDiagnosticChild.check_key.in_((resource.check_key, resource.check_key + ".seed")),
        )
    ).all()
    for child in children:
        if child.pipeline_run_id is not None:
            linked_run = db.get(PipelineRun, child.pipeline_run_id, populate_existing=True)
        else:
            # A dispatch can commit its transfer before persisting the child link.
            linked_run = db.scalar(
                select(PipelineRun)
                .where(
                    PipelineRun.user_id == child.user_id,
                    PipelineRun.idempotency_token == child.idempotency_token,
                    PipelineRun.pipeline_definition_id == child.pipeline_definition_id,
                )
                .execution_options(populate_existing=True)
            )
        if linked_run is None:
            continue
        if linked_run.status in ACTIVE_STATUSES:
            raise ValueError(
                "Wait until the linked pipeline run finishes before resolving this hold."
            )
        if reconciliation_review_pending(linked_run):
            raise ValueError(
                "Review the linked pipeline run's reconciliation before resolving this hold."
            )

    previous_state = resource.state
    updated = execute_dml(
        db,
        update(LiveDiagnosticResource)
        .where(
            LiveDiagnosticResource.id == resource.id,
            LiveDiagnosticResource.state == previous_state,
            LiveDiagnosticResource.updated_at == resource.updated_at,
        )
        .values(state="resolved", cleanup_status="removed")
        .execution_options(synchronize_session=False),
    )
    db.refresh(resource)
    if not updated.rowcount:
        if resource.state in ACTIVE_RESOURCE_STATES:
            raise ValueError("The diagnostic resource changed. Verify the destination again.")
        return resource, suite, None
    for child in children:
        if child.dispatch_state == "uncertain":
            child.dispatch_state = "resolved"
    return resource, suite, previous_state


def prune_diagnostic_history(
    db: Session, *, retention_days: int = 30, now: datetime | None = None
) -> int:
    from app.services.diagnostic_scratch import TERMINAL_RESOURCE_STATES

    cutoff = (now or utcnow()) - timedelta(days=retention_days)
    runs = db.scalars(
        select(LiveDiagnosticRun).where(
            LiveDiagnosticRun.status.not_in(ACTIVE_DIAGNOSTIC_STATUSES),
            LiveDiagnosticRun.finished_at.is_not(None),
            LiveDiagnosticRun.finished_at < cutoff,
        )
    ).all()
    removed = 0
    for run in runs:
        unresolved_resource = db.scalar(
            select(LiveDiagnosticResource.id)
            .where(
                LiveDiagnosticResource.run_id == run.id,
                LiveDiagnosticResource.state.not_in(TERMINAL_RESOURCE_STATES),
            )
            .limit(1)
        )
        unresolved_child = db.scalar(
            select(LiveDiagnosticChild.id)
            .where(
                LiveDiagnosticChild.run_id == run.id,
                LiveDiagnosticChild.dispatch_state.in_(
                    ("prepared", "dispatching", "linked", "uncertain")
                ),
            )
            .limit(1)
        )
        if unresolved_resource is not None or unresolved_child is not None:
            continue
        child_run_ids = select(LiveDiagnosticChild.pipeline_run_id).where(
            LiveDiagnosticChild.run_id == run.id,
            LiveDiagnosticChild.pipeline_run_id.is_not(None),
        )
        definition_ids = select(PipelineDefinition.id).where(
            PipelineDefinition.diagnostic_suite_id == run.id
        )
        db.execute(
            update(PipelineRun)
            .where(
                PipelineRun.user_id == run.user_id,
                or_(
                    PipelineRun.id.in_(child_run_ids),
                    PipelineRun.pipeline_definition_id.in_(definition_ids),
                ),
            )
            .values(is_diagnostic=True)
        )
        db.delete(run)
        removed += 1
    stale_previews = db.scalars(
        select(LiveDiagnosticPreview).where(
            LiveDiagnosticPreview.expires_at < cutoff,
            LiveDiagnosticPreview.accepted_suite_id.is_(None),
        )
    ).all()
    for preview in stale_previews:
        db.delete(preview)
    db.flush()
    from app.models import LiveDiagnosticMatrixPlan, PipelineUpload

    for plan in db.scalars(
        select(LiveDiagnosticMatrixPlan).where(
            LiveDiagnosticMatrixPlan.expires_at < cutoff,
            LiveDiagnosticMatrixPlan.accepted_suite_id.is_(None),
        )
    ):
        db.delete(plan)
    for upload in db.scalars(
        select(PipelineUpload).where(
            PipelineUpload.storage_key.like("diagnostic-smoke:%"),
            PipelineUpload.created_at < cutoff,
        )
    ):
        if (
            db.scalar(
                select(PipelineDefinition.id)
                .where(PipelineDefinition.source_upload_id == upload.id)
                .limit(1)
            )
            is not None
        ):
            continue
        if (
            db.scalar(
                select(PipelineRun.id)
                .where(PipelineRun.definition_snapshot_json.contains(upload.id))
                .limit(1)
            )
            is not None
        ):
            continue
        db.delete(upload)
    db.commit()
    return removed


class DiagnosticRunBusy(RuntimeError):
    """A diagnostic suite is already active for this deployment."""


def reconcile_stale_diagnostic_runs(db: Session, *, user_id: str | None = None) -> None:
    """Return abandoned read-only checks to the durable supervisor queue."""
    now = utcnow()
    conditions: list[ColumnElement[bool]] = [LiveDiagnosticRun.status.in_(("queued", "running"))]
    if user_id is not None:
        conditions.append(LiveDiagnosticRun.user_id == user_id)
    runs = db.scalars(select(LiveDiagnosticRun).where(*conditions)).all()
    for run in runs:
        lease_expired = (
            run.status == "running"
            and run.lease_expires_at is not None
            and run.lease_expires_at <= now
        )
        if run.status != "queued" and not lease_expired:
            continue

        child_keys = set(
            db.scalars(
                select(LiveDiagnosticChild.check_key).where(
                    LiveDiagnosticChild.run_id == run.id,
                    LiveDiagnosticChild.dispatch_state.in_(
                        ("prepared", "dispatching", "linked", "uncertain")
                    ),
                )
            ).all()
        )
        provision_resources = list(
            db.scalars(
                select(LiveDiagnosticResource).where(
                    LiveDiagnosticResource.run_id == run.id,
                    LiveDiagnosticResource.resource_kind == "foundry_dataset",
                    LiveDiagnosticResource.state.in_(
                        ("creating", "uncertain", "reconciliation_required")
                    ),
                )
            )
        )
        provision_keys = {resource.check_key for resource in provision_resources}
        has_pending_child = bool(child_keys)
        checks = json.loads(run.checks_json)
        expired = run.deadline_at is not None and run.deadline_at <= now
        for item in checks:
            if item.get("key") in provision_keys:
                item.update(
                    status="failed", code="matrix_provision_uncertain", completed_at=now.isoformat()
                )
                continue
            if provision_keys and item.get("status") in {"pending", "running"}:
                item.update(
                    status="blocked", code="diagnostic_not_run", completed_at=now.isoformat()
                )
                continue
            if item.get("key") in child_keys:
                continue
            if item.get("status") not in {"pending", "running"}:
                continue
            item.update(
                status="pending"
                if (not expired and run.cancel_requested_at is None) or has_pending_child
                else "skipped",
                code="diagnostic_deadline_expired"
                if expired
                else "diagnostic_cancelled"
                if run.cancel_requested_at is not None
                else None,
            )
            item.pop("started_at", None)
            item.pop("completed_at", None)
            if expired or run.cancel_requested_at is not None:
                item["completed_at"] = now.replace(tzinfo=UTC).isoformat()
        condition = [
            LiveDiagnosticRun.id == run.id,
            LiveDiagnosticRun.status == run.status,
            LiveDiagnosticRun.checks_json == run.checks_json,
        ]
        if user_id is not None:
            condition.append(LiveDiagnosticRun.user_id == user_id)
        if run.status == "queued":
            condition.append(LiveDiagnosticRun.deadline_at == run.deadline_at)
        else:
            condition.extend(
                [
                    LiveDiagnosticRun.worker_token == run.worker_token,
                    LiveDiagnosticRun.lease_expires_at == run.lease_expires_at,
                ]
            )
        result = execute_dml(
            db,
            update(LiveDiagnosticRun)
            .where(*condition)
            .values(
                checks_json=json.dumps(checks, separators=(",", ":")),
                status="completed_with_failures"
                if provision_keys and not has_pending_child
                else "queued"
                if has_pending_child
                else "cancelled"
                if run.cancel_requested_at is not None
                else "completed_with_failures"
                if expired
                else "queued",
                active_slot=None
                if (expired or run.cancel_requested_at is not None or provision_keys)
                and not has_pending_child
                else "deployment",
                worker_token=None,
                lease_expires_at=None,
                finished_at=now
                if (expired or run.cancel_requested_at is not None or provision_keys)
                and not has_pending_child
                else None,
            ),
        )
        if result.rowcount:
            for resource in provision_resources:
                resource.state = "reconciliation_required"
                resource.cleanup_status = "needs_reconciliation"
            db.commit()
        else:
            db.rollback()


def process_pending_diagnostic_runs(runtime) -> bool:
    """Claim durable queued suites from the app supervisor after restart or wakeup."""
    with runtime.context():
        with runtime.sessions() as db:
            reconcile_stale_diagnostic_runs(db)
            reconcile_diagnostic_children(db, runtime.execution_settings)
            run = deployment_diagnostic_run(db)
            run_id = run.id if run is not None and run.status == "queued" else None
        if run_id is None:
            return False
        token = _DIAGNOSTIC_STOP_EVENT.set(runtime.stop_event)
        try:
            return _execute_diagnostic_checks(run_id, runtime.execution_settings)
        finally:
            _DIAGNOSTIC_STOP_EVENT.reset(token)


def owned_diagnostic_run(db: Session, *, run_id: str, user_id: str) -> LiveDiagnosticRun:
    run = db.scalar(
        select(LiveDiagnosticRun).where(
            LiveDiagnosticRun.id == run_id,
            LiveDiagnosticRun.user_id == user_id,
        )
    )
    if run is None:
        raise LookupError("Diagnostic run not found.")
    return run


def format_readiness_report(run: LiveDiagnosticRun, *, db: Session | None = None) -> str:
    """Compatibility entry point for the canonical versioned support report."""
    return build_support_report(
        run,
        db=db,
        checks=diagnostic_checks_for_display(run),
        run_status=diagnostic_run_status(run),
    )


def _diagnostic_check_counts(checks: list[object]) -> dict[str, int]:
    counts = {
        "pending": 0,
        "running": 0,
        "passed": 0,
        "succeeded": 0,
        "failed": 0,
        "missing": 0,
        "blocked": 0,
        "skipped": 0,
        "disabled": 0,
    }
    for item in checks:
        if not isinstance(item, dict):
            continue
        status = item.get("status")
        if isinstance(status, str) and status in counts:
            counts[status] += 1
    return counts


def diagnostic_check_counts(
    checks_json: str,
    *,
    run_status: str | None = None,
) -> dict[str, int]:
    try:
        checks = json.loads(checks_json)
    except (TypeError, ValueError, RecursionError):
        checks = []
    parsed = checks if isinstance(checks, list) else []
    return _diagnostic_check_counts(_normalize_legacy_checks(parsed, run_status))


def diagnostic_checks_for_display(run: LiveDiagnosticRun) -> list[object]:
    try:
        checks = json.loads(run.checks_json)
    except (TypeError, ValueError, RecursionError):
        checks = []
    parsed = checks if isinstance(checks, list) else []
    return _normalize_legacy_checks(parsed, run.status)


def _diagnostic_check(run: LiveDiagnosticRun, key: str) -> dict[str, object]:
    try:
        checks = json.loads(run.checks_json)
    except (TypeError, ValueError):
        return {}
    if not isinstance(checks, list):
        return {}
    return next(
        (item for item in checks if isinstance(item, dict) and item.get("key") == key),
        {},
    )


def _normalize_legacy_checks(checks: list[object], run_status: str | None) -> list[object]:
    if run_status != "completed_with_failures":
        return checks
    normalized: list[object] = []
    for item in checks:
        if (
            isinstance(item, dict)
            and item.get("code") == "default_dataset_not_configured"
            and item.get("status") == "failed"
        ):
            item = {
                **item,
                "status": "missing"
                if str(item.get("key", "")).endswith(".connection")
                else "blocked",
            }
        normalized.append(item)
    return normalized


def diagnostic_run_status(run: LiveDiagnosticRun) -> str:
    """Return the result status, correcting older runs that treated gaps as failures."""
    if run.status != "completed_with_failures":
        return run.status
    try:
        checks = diagnostic_checks_for_display(run)
    except (TypeError, ValueError):
        return run.status
    if not isinstance(checks, list):
        return run.status

    items = [item for item in checks if isinstance(item, dict)]
    if any(
        item.get("status") == "failed"
        or item.get("code")
        in ("diagnostic_worker_failed", "diagnostic_not_run", "diagnostic_deadline_expired")
        for item in items
    ):
        return run.status
    if any(item.get("status") in ("missing", "blocked", "skipped") for item in items):
        return "completed_with_gaps"
    return run.status


def _diagnostic_run_status(checks: list[dict[str, object]]) -> str:
    matrix = any(str(item.get("key", "")).startswith("matrix.") for item in checks)
    if matrix:
        checks = [item for item in checks if item.get("code") != "matrix_case_unselected"]
        if any(item.get("status") == "disabled" for item in checks):
            return (
                "completed_with_failures"
                if any(item.get("status") == "failed" for item in checks)
                else "completed_with_gaps"
            )
    if any(item.get("status") == "failed" for item in checks):
        return "completed_with_failures"
    if checks and all(item.get("status") in {"passed", "succeeded", "disabled"} for item in checks):
        return "succeeded"
    return "completed_with_gaps"


def _execute_diagnostic_checks(run_id: str, settings: Settings) -> bool:
    worker_token = _claim_diagnostic_run(run_id)
    if worker_token is None:
        return False
    with _diagnostic_heartbeat(run_id, worker_token):
        try:
            _run_diagnostic_checks(run_id, settings, worker_token)
        except DiagnosticLeaseLost:
            return True
        except DiagnosticWorkerStopping:
            _requeue_diagnostic_worker(run_id, worker_token)
        except DiagnosticAdministratorUnavailable:
            _finish_diagnostic_worker(run_id, worker_token, "failed", "administrator_unavailable")
        except DiagnosticCancelled:
            _finish_diagnostic_worker(run_id, worker_token, "cancelled", "diagnostic_cancelled")
        except DiagnosticDeadlineExpired:
            _finish_diagnostic_worker(
                run_id, worker_token, "completed_with_failures", "diagnostic_deadline_expired"
            )
        except Exception as exc:
            _record_unexpected_failure(run_id, worker_token, exc)
    return True


class DiagnosticWorkerStopping(RuntimeError):
    """The deployment is shutting down while a diagnostic is waiting for compute."""


def _requeue_diagnostic_worker(run_id: str, worker_token: str) -> None:
    """Release the current diagnostic lease without discarding startup evidence."""
    with current_session_factory()() as db:
        now = utcnow()
        execute_dml(
            db,
            update(LiveDiagnosticRun)
            .where(
                LiveDiagnosticRun.id == run_id,
                LiveDiagnosticRun.status == "running",
                LiveDiagnosticRun.worker_token == worker_token,
                LiveDiagnosticRun.lease_expires_at > now,
            )
            .values(status="queued", worker_token=None, lease_expires_at=None),
        )
        db.commit()


def _finish_diagnostic_worker(run_id: str, worker_token: str, status: str, code: str) -> None:
    with current_session_factory()() as db:
        run = db.get(LiveDiagnosticRun, run_id)
        if (
            run is None
            or run.status != "running"
            or run.worker_token != worker_token
            or run.lease_expires_at is None
            or run.lease_expires_at <= utcnow()
        ):
            return
        original_checks_json = run.checks_json
        checks = json.loads(run.checks_json)
        for item in checks:
            if item["status"] in {"pending", "running"}:
                item.update(
                    status="skipped",
                    code=code,
                    completed_at=datetime.now(UTC).isoformat(),
                )
        now = utcnow()
        result = execute_dml(
            db,
            update(LiveDiagnosticRun)
            .where(
                LiveDiagnosticRun.id == run_id,
                LiveDiagnosticRun.status == "running",
                LiveDiagnosticRun.worker_token == worker_token,
                LiveDiagnosticRun.lease_expires_at > now,
                LiveDiagnosticRun.checks_json == original_checks_json,
            )
            .values(
                checks_json=json.dumps(checks, separators=(",", ":")),
                status=status,
                active_slot=None,
                worker_token=None,
                lease_expires_at=None,
                finished_at=now,
            ),
        )
        if result.rowcount != 1:
            db.rollback()
            return
        db.commit()


def _heartbeat_diagnostic_lease(
    sessions: Callable[[], Session], run_id: str, worker_token: str, *, status: str = "running"
) -> bool:
    with sessions() as db:
        now = utcnow()
        result = execute_dml(
            db,
            update(LiveDiagnosticRun)
            .where(
                LiveDiagnosticRun.id == run_id,
                LiveDiagnosticRun.status == status,
                LiveDiagnosticRun.worker_token == worker_token,
                LiveDiagnosticRun.lease_expires_at > now,
            )
            .values(lease_expires_at=now + timedelta(seconds=RUN_LEASE_SECONDS)),
        )
        db.commit()
        return result.rowcount == 1


@contextmanager
def _diagnostic_heartbeat(
    run_id: str, worker_token: str, *, status: str = "running"
) -> Iterator[None]:
    # Capture the admitted runtime's factory before crossing the thread boundary.
    sessions = current_session_factory()
    stopped = threading.Event()

    def renew() -> None:
        while not stopped.wait(RUN_HEARTBEAT_SECONDS):
            try:
                alive = (
                    _heartbeat_diagnostic_lease(sessions, run_id, worker_token)
                    if status == "running"
                    else _heartbeat_diagnostic_lease(sessions, run_id, worker_token, status=status)
                )
                if not alive:
                    return
            except Exception as exc:
                log.error(
                    "Diagnostic lease heartbeat failed for %s: %s", run_id, type(exc).__name__
                )
                return

    thread = threading.Thread(target=renew, name=f"diagnostic-lease-{run_id[:8]}", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stopped.set()
        thread.join()


def _claim_diagnostic_run(run_id: str) -> str | None:
    now = utcnow()
    worker_token = str(uuid.uuid4())
    with current_session_factory()() as db:
        result = execute_dml(
            db,
            update(LiveDiagnosticRun)
            .where(
                LiveDiagnosticRun.id == run_id,
                LiveDiagnosticRun.status == "queued",
                LiveDiagnosticRun.deadline_at > now,
            )
            .values(
                status="running",
                started_at=func.coalesce(LiveDiagnosticRun.started_at, now),
                worker_token=worker_token,
                lease_expires_at=now + timedelta(seconds=RUN_LEASE_SECONDS),
            ),
        )
        db.commit()
        return worker_token if result.rowcount == 1 else None


class DiagnosticLeaseLost(RuntimeError):
    """The worker no longer owns the diagnostic run's current lease."""


def _run_diagnostic_checks(run_id: str, settings: Settings, worker_token: str) -> None:
    with current_session_factory()() as db:
        run = db.get(LiveDiagnosticRun, run_id)
        if run is None or run.status != "running" or run.worker_token != worker_token:
            return
        user = _active_administrator(db, run.user_id)
        if user is None:
            _block_pending_checks(db, run, "administrator_unavailable")
            _finish_run(db, run, "failed")
            return
        try:
            if _start_check(db, run, "deployment.database"):
                _run_database_probe(db, "database")
        except Exception as exc:
            if isinstance(exc, DiagnosticAdministratorUnavailable):
                _block_pending_checks(db, run, "administrator_unavailable")
                _finish_run(db, run, "failed")
                return
            db.rollback()
            code = _database_error_code(exc)
            _record_check(db, run, "deployment.database", "failed", code)
        else:
            if _diagnostic_check(run, "deployment.database").get("status") == "running":
                # The probe completed in this worker; terminal outcomes are immutable on recovery.
                _record_check(db, run, "deployment.database", "passed", "database_accessible")
        _check_spool(db, run, settings)
        _check_schema(db, run)
        if run.suite_version == "route-matrix-v1":
            from app.services.diagnostic_matrix_execution import dispatch_matrix

            dispatch_matrix(db, run, settings)
            return

        # Spool/schema checks can be recovered independently; the helper reads the refreshed
        # persisted state before deciding whether more work is needed.
        from app.services.diagnostic_smoke_fixture import SUITE

        for provider in ("postgres",) if run.suite_version == SUITE else PROVIDER_LABELS:
            if provider == "databricks" and not settings.pipeline_enable_databricks:
                continue
            user = _active_administrator(db, run.user_id)
            if user is None:
                _block_pending_checks(db, run, "administrator_unavailable")
                break
            secret = db.scalar(
                select(UserSecret).where(
                    UserSecret.user_id == run.user_id,
                    UserSecret.provider == provider,
                )
            )
            connection_check = _diagnostic_check(run, f"{provider}.connection")
            if secret is None:
                previously_tested = connection_check.get("status") == "passed"
                if not previously_tested:
                    _record_check(
                        db, run, f"{provider}.connection", "missing", "credentials_not_configured"
                    )
                code = "credentials_stale" if previously_tested else "connection_check_required"
                _record_check(db, run, f"{provider}.catalog", "blocked", code)
                if provider == "databricks":
                    _record_check(db, run, "databricks.compute", "blocked", code)
                continue
            tested_identity = (secret.id, secret.updated_at)
            checked: ConnectionHealth | None = None
            if connection_check.get("status") == "pending":
                try:
                    if not _start_check(db, run, f"{provider}.connection"):
                        connection_check = _diagnostic_check(run, f"{provider}.connection")
                        if connection_check.get("status") == "passed":
                            details = connection_check.get("details")
                            if isinstance(details, dict):
                                checked = ConnectionHealth(
                                    status="connected",
                                    message="Previously completed diagnostic connection check.",
                                    latency_ms=0,
                                    runtime_status=(_saved_diagnostic_compute_state(details)),
                                    compute_kind=_diagnostic_compute_kind(
                                        details.get("compute_kind")
                                    ),
                                )
                    else:
                        checked = _test_diagnostic_connection(
                            db,
                            run=run,
                            user=user,
                            provider=provider,
                            settings=settings,
                            expected_identity=tested_identity,
                        )
                        connection_check = {"status": "running"}
                except DiagnosticAdministratorUnavailable:
                    db.rollback()
                    _record_check(
                        db,
                        run,
                        f"{provider}.connection",
                        "blocked",
                        "administrator_unavailable",
                    )
                    _block_pending_checks(db, run, "administrator_unavailable")
                    break
                except DiagnosticCredentialsStale:
                    db.rollback()
                    _record_check(db, run, f"{provider}.connection", "blocked", "credentials_stale")
                    if provider == "databricks":
                        _record_check(db, run, "databricks.compute", "blocked", "credentials_stale")
                    _record_check(db, run, f"{provider}.catalog", "blocked", "credentials_stale")
                    continue
                except (SecretStorageError, ConnectorError, ValueError) as exc:
                    db.rollback()
                    safe_code = _connection_error_code(exc)
                    connection_status = (
                        "missing" if safe_code == "default_dataset_not_configured" else "failed"
                    )
                    _record_check(
                        db,
                        run,
                        f"{provider}.connection",
                        connection_status,
                        safe_code,
                        exception=exc,
                    )
                    if provider == "databricks":
                        _record_check(
                            db, run, "databricks.compute", "blocked", "connection_check_failed"
                        )
                    catalog_status = (
                        "failed"
                        if provider in {"mss", "mcscop"} and safe_code == "source_not_found"
                        else "blocked"
                    )
                    _record_check(
                        db,
                        run,
                        f"{provider}.catalog",
                        catalog_status,
                        safe_code
                        if catalog_status == "failed"
                        else "connection_check_required"
                        if safe_code == "default_dataset_not_configured"
                        else "connection_check_failed",
                    )
                    continue
                if connection_check.get("status") == "running":
                    if checked is None:
                        raise DiagnosticLeaseLost()
                    if checked.status != "connected":
                        safe_code = "connection_test_incomplete"
                        _record_check(db, run, f"{provider}.connection", "failed", safe_code)
                        if provider == "databricks":
                            _record_check(
                                db, run, "databricks.compute", "blocked", "connection_check_failed"
                            )
                        _record_check(
                            db, run, f"{provider}.catalog", "blocked", "connection_check_failed"
                        )
                        continue
                    details = {
                        "credential_ref": secret.id,
                        "credential_revision": secret.updated_at.isoformat(),
                    }
                    if provider == "databricks":
                        details["compute_ready"] = (
                            "true"
                            if checked.runtime_status in _DATABRICKS_READY_STATES
                            else "false"
                        )
                        details["compute_state"] = _diagnostic_compute_state(checked.runtime_status)
                        details["compute_kind"] = _diagnostic_compute_kind(checked.compute_kind)
                    _record_check(
                        db,
                        run,
                        f"{provider}.connection",
                        "passed",
                        "management_api_available"
                        if provider == "databricks"
                        else "connection_available",
                        details=details,
                    )
                    connection_check = _diagnostic_check(run, f"{provider}.connection")
            elif connection_check.get("status") == "passed":
                details = connection_check.get("details")
                if not isinstance(details, dict) or (
                    details.get("credential_ref") != tested_identity[0]
                    or details.get("credential_revision") != tested_identity[1].isoformat()
                ):
                    if provider == "databricks":
                        _record_check(db, run, "databricks.compute", "blocked", "credentials_stale")
                    _record_check(db, run, f"{provider}.catalog", "blocked", "credentials_stale")
                    continue
                checked = ConnectionHealth(
                    status="connected",
                    message="Previously completed diagnostic connection check.",
                    latency_ms=0,
                    runtime_status=(_saved_diagnostic_compute_state(details)),
                    compute_kind=_diagnostic_compute_kind(details.get("compute_kind")),
                )
            else:
                _record_check(db, run, f"{provider}.catalog", "blocked", "connection_check_failed")
                continue

            if connection_check.get("status") == "passed":
                details = connection_check.get("details")
                if not isinstance(details, dict) or (
                    details.get("credential_ref") != tested_identity[0]
                    or details.get("credential_revision") != tested_identity[1].isoformat()
                ):
                    _record_check(db, run, f"{provider}.catalog", "blocked", "credentials_stale")
                    continue
                if checked is None:
                    checked = ConnectionHealth(
                        status="connected",
                        message="Previously completed diagnostic connection check.",
                        latency_ms=0,
                        runtime_status=(_saved_diagnostic_compute_state(details)),
                        compute_kind=_diagnostic_compute_kind(details.get("compute_kind")),
                    )
            if checked is None:
                _record_check(db, run, f"{provider}.catalog", "blocked", "connection_check_failed")
                continue

            # At this point the connection result was either completed in this worker or
            # recovered from its safe credential revision reference.
            if provider in {"mss", "mcscop"}:
                if _active_administrator(db, run.user_id) is None:
                    _record_check(
                        db,
                        run,
                        f"{provider}.catalog",
                        "blocked",
                        "administrator_unavailable",
                    )
                    _block_pending_checks(db, run, "administrator_unavailable")
                    break
                if _credential_identity(db, run.user_id, provider) != tested_identity:
                    _record_check(db, run, f"{provider}.catalog", "blocked", "credentials_stale")
                    continue
                if _diagnostic_check(run, f"{provider}.catalog").get("status") == "pending":
                    _record_check(db, run, f"{provider}.catalog", "passed", "catalog_available")
                continue
            if provider == "databricks":
                compute_check = _diagnostic_check(run, "databricks.compute")
                if compute_check.get("status") == "pending":
                    if _start_check(db, run, "databricks.compute"):
                        previous = compute_check.get("details")
                        prior_details = previous if isinstance(previous, dict) else {}
                        management_details = connection_check.get("details")
                        observed_state = (
                            management_details.get("compute_state")
                            if isinstance(management_details, dict)
                            else None
                        )
                        # An older readiness flag may establish readiness, but not an
                        # exact observed provider state. Never turn it into a report fact.
                        state = _diagnostic_compute_state(observed_state)
                        compute_facts = {
                            **prior_details,
                            "compute_kind": _diagnostic_compute_kind(
                                prior_details.get("compute_kind", checked.compute_kind)
                            ),
                            "initial_compute_state": _diagnostic_compute_state(
                                prior_details.get("initial_compute_state", state)
                            ),
                            "last_compute_state": _diagnostic_compute_state(
                                prior_details.get("last_compute_state", state)
                            ),
                            "startup_outcome": prior_details.get(
                                "startup_outcome",
                                "already_running"
                                if checked.runtime_status in _DATABRICKS_READY_STATES
                                else "not_requested",
                            ),
                        }
                        if checked.runtime_status in _DATABRICKS_READY_STATES:
                            _record_check(
                                db,
                                run,
                                "databricks.compute",
                                "passed",
                                "compute_ready",
                                details=compute_facts,
                            )
                        else:
                            startup_errors: deque[Exception] = deque(maxlen=1)

                            try:
                                startup_result = _request_diagnostic_compute_start(
                                    db,
                                    run=run,
                                    user=user,
                                    settings=settings,
                                    expected_identity=tested_identity,
                                    observed_state=checked.runtime_status,
                                    prior_details=compute_facts,
                                    on_error=startup_errors.append,
                                    progress=lambda facts: _record_check(
                                        db,
                                        run,
                                        "databricks.compute",
                                        "running",
                                        "compute_starting",
                                        details=facts,
                                    ),
                                )
                            except DiagnosticCredentialsStale:
                                db.rollback()
                                startup_result = "credentials_stale"
                            recorded_facts = _diagnostic_check(run, "databricks.compute").get(
                                "details"
                            )
                            if isinstance(recorded_facts, dict):
                                compute_facts.update(recorded_facts)
                            if startup_result == "compute_ready":
                                _record_check(
                                    db,
                                    run,
                                    "databricks.compute",
                                    "passed",
                                    "compute_ready_after_start",
                                    details=compute_facts,
                                )
                            else:
                                status = (
                                    "blocked"
                                    if startup_result
                                    in {
                                        "compute_not_ready",
                                        "compute_start_not_authorized",
                                        "sql_operations_disabled",
                                        "permission_denied",
                                        "credentials_stale",
                                    }
                                    else "failed"
                                )
                                _record_check(
                                    db,
                                    run,
                                    "databricks.compute",
                                    status,
                                    startup_result,
                                    details=compute_facts,
                                    exception=startup_errors[-1] if startup_errors else None,
                                )
                                _record_check(
                                    db, run, f"{provider}.catalog", "blocked", startup_result
                                )
                                continue
                    compute_check = _diagnostic_check(run, "databricks.compute")
                if compute_check.get("status") != "passed":
                    _record_check(db, run, f"{provider}.catalog", "blocked", "compute_not_ready")
                    continue
                if not settings.pipeline_databricks_startup_contract_verified:
                    _record_check(
                        db,
                        run,
                        f"{provider}.catalog",
                        "blocked",
                        "sql_operations_disabled",
                    )
                    continue
            if _diagnostic_check(run, f"{provider}.catalog").get("status") != "pending":
                continue
            user = _active_administrator(db, run.user_id)
            if user is None:
                _record_check(
                    db, run, f"{provider}.catalog", "blocked", "administrator_unavailable"
                )
                _block_pending_checks(db, run, "administrator_unavailable")
                break
            if _credential_identity(db, user.id, provider) != tested_identity:
                _record_check(db, run, f"{provider}.catalog", "blocked", "credentials_stale")
                continue
            try:
                if not _start_check(db, run, f"{provider}.catalog"):
                    continue
                _probe_diagnostic_catalog(
                    db,
                    run=run,
                    user=user,
                    provider=provider,
                    settings=settings,
                    expected_identity=tested_identity,
                )
            except (
                DiagnosticCancelled,
                DiagnosticDeadlineExpired,
                DiagnosticLeaseLost,
                DiagnosticWorkerStopping,
            ):
                db.rollback()
                raise
            except DiagnosticAdministratorUnavailable:
                db.rollback()
                _record_check(
                    db, run, f"{provider}.catalog", "blocked", "administrator_unavailable"
                )
                _block_pending_checks(db, run, "administrator_unavailable")
                break
            except DiagnosticCredentialsStale:
                db.rollback()
                _record_check(db, run, f"{provider}.catalog", "blocked", "credentials_stale")
                continue
            except ConnectorError as exc:
                db.rollback()
                if _active_administrator(db, run.user_id) is None:
                    _record_check(
                        db, run, f"{provider}.catalog", "blocked", "administrator_unavailable"
                    )
                    _block_pending_checks(db, run, "administrator_unavailable")
                    break
                if _credential_identity(db, run.user_id, provider) != tested_identity:
                    _record_check(db, run, f"{provider}.catalog", "blocked", "credentials_stale")
                    continue
                if exc.code == TransferErrorCode.COMPUTE_NOT_READY:
                    _record_check(
                        db,
                        run,
                        f"{provider}.catalog",
                        "blocked",
                        "compute_not_ready",
                        exception=exc,
                    )
                else:
                    safe_code = _safe_error_code(exc)
                    _record_check(
                        db, run, f"{provider}.catalog", "failed", safe_code, exception=exc
                    )
            except (SecretStorageError, ValueError) as exc:
                db.rollback()
                if _active_administrator(db, run.user_id) is None:
                    _record_check(
                        db, run, f"{provider}.catalog", "blocked", "administrator_unavailable"
                    )
                    _block_pending_checks(db, run, "administrator_unavailable")
                    break
                if _credential_identity(db, run.user_id, provider) != tested_identity:
                    _record_check(db, run, f"{provider}.catalog", "blocked", "credentials_stale")
                    continue
                safe_code = _safe_error_code(exc)
                _record_check(db, run, f"{provider}.catalog", "failed", safe_code, exception=exc)
            except Exception as exc:
                db.rollback()
                if _active_administrator(db, run.user_id) is None:
                    _record_check(
                        db, run, f"{provider}.catalog", "blocked", "administrator_unavailable"
                    )
                    _block_pending_checks(db, run, "administrator_unavailable")
                    break
                if _credential_identity(db, run.user_id, provider) != tested_identity:
                    _record_check(db, run, f"{provider}.catalog", "blocked", "credentials_stale")
                    continue
                _record_check(
                    db, run, f"{provider}.catalog", "failed", "provider_unavailable", exception=exc
                )
            else:
                if _active_administrator(db, run.user_id) is None:
                    _record_check(
                        db, run, f"{provider}.catalog", "blocked", "administrator_unavailable"
                    )
                    _block_pending_checks(db, run, "administrator_unavailable")
                    break
                if _credential_identity(db, user.id, provider) != tested_identity:
                    _record_check(db, run, f"{provider}.catalog", "blocked", "credentials_stale")
                    continue
                _record_check(
                    db,
                    run,
                    f"{provider}.catalog",
                    "passed",
                    "databricks_sql_catalog_available"
                    if provider == "databricks"
                    else "catalog_available",
                )
        if run.suite_version == SUITE:
            from app.services.diagnostic_smoke_fixture import CHECK

            if _diagnostic_check(run, CHECK).get("status") in {"pending", "running"}:
                if not _dispatch_smoke(db, run, settings):
                    return
        checks = json.loads(run.checks_json)
        _finish_run(db, run, _diagnostic_run_status(checks))


def _dispatch_smoke(db: Session, run: LiveDiagnosticRun, settings: Settings) -> bool:
    """Dispatch one approved fixture through the existing durable pipeline queue."""
    from app.domain.locators import CsvUploadLocator
    from app.services.diagnostic_scratch import require_current_preview
    from app.services.diagnostic_smoke_fixture import CHECK, materialize, validate_upload
    from app.services.pipeline_runs import enqueue_run, snapshot_from_definition
    from app.worker import _credentials_for

    if any(
        item.get("status") != "passed"
        for item in json.loads(run.checks_json)
        if item.get("key") != CHECK
    ):
        _record_check(db, run, CHECK, "blocked", "transfer_prerequisite_failed")
        return True
    try:
        preview = db.scalar(
            select(LiveDiagnosticPreview).where(
                LiveDiagnosticPreview.accepted_suite_id == run.id,
                LiveDiagnosticPreview.user_id == run.user_id,
            )
        )
        if preview is None or run.mode != ("demo" if settings.is_demo_mode else "live"):
            raise ValueError("Missing smoke preview or changed deployment mode.")
        preview = require_current_preview(
            db,
            preview_id=preview.id,
            user_id=run.user_id,
            settings=settings,
            allow_expired_linked_run=True,
        )
        user = _active_administrator(db, run.user_id)
        if user is None:
            raise DiagnosticAdministratorUnavailable()
        definition = materialize(db, run, preview)
        snapshot = snapshot_from_definition(definition)
        if not isinstance(snapshot.source, CsvUploadLocator):
            raise ValueError("Invalid smoke fixture.")
        validate_upload(db, suite_id=run.id, user_id=run.user_id, locator=snapshot.source)
        csv_credentials = _credentials_for(
            db, settings, user=user, provider="csv", snapshot=snapshot
        )
        from app.connectors.registry import object_schema_inspector_for

        csv_schema = object_schema_inspector_for("csv").inspect_object(
            csv_credentials, snapshot.source
        )
        bindings = json.loads(preview.bindings_json)
        expected = (
            bindings["destination_secret_id"],
            datetime.fromisoformat(bindings["destination_revision"]),
        )
        catalog = UserCatalog(
            db,
            settings,
            user,
            cache_enabled=False,
            allow_compute_start=False,
            require_administrator=True,
            expected_credential_identity=expected,
            credential_resolver=_diagnostic_catalog_credential_resolver(
                db, settings, user, "postgres", run.id, expected
            ),
        )
        pipeline_run = dispatch_diagnostic_child(
            db,
            run=run,
            check_key=CHECK,
            pipeline=definition,
            catalog=catalog,
            csv_source_schema=csv_schema,
            preview_id=preview.id,
            settings=settings,
            enqueue=lambda child_id, token, worker_token: enqueue_run(
                db,
                user=user,
                pipeline=definition,
                snapshot=snapshot,
                idempotency_token=token,
                diagnostic_child_id=child_id,
                diagnostic_worker_token=worker_token,
                diagnostic_settings=settings,
            ),
        )
        # Dispatch transitions the suite to waiting_child; blocked preflight also yields.
        return pipeline_run is None and run.status == "running"
    except (
        DiagnosticCredentialsStale,
        ValueError,
        LookupError,
        PermissionError,
        ConnectorError,
    ) as exc:
        db.rollback()
        if run.status != "running":
            return False
        _record_check(
            db, run, CHECK, "blocked", "transfer_fixture_or_preview_invalid", exception=exc
        )
        return True


def _check_spool(db: Session, run: LiveDiagnosticRun, settings: Settings) -> None:
    if not _start_check(db, run, "deployment.spool"):
        return
    if not settings.pipeline_spool_root:
        _record_check(db, run, "deployment.spool", "skipped", "spool_not_configured")
        return
    test_name = f"data-mover-diagnostic-{uuid.uuid4().hex}.tmp"
    try:
        result = _run_spool_process(
            settings.pipeline_spool_root,
            test_name,
            operation="probe",
            timeout=_DIAGNOSTIC_SPOOL_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        cleanup_confirmed = _cleanup_spool_probe(settings.pipeline_spool_root, test_name)
        code = "spool_timeout" if cleanup_confirmed else "spool_cleanup_unconfirmed"
        _record_check(db, run, "deployment.spool", "failed", code)
        return
    except _SpoolProbeLaunchFailure:
        _record_check(db, run, "deployment.spool", "failed", "spool_unavailable")
        return
    except _SpoolProbeUnavailable:
        cleanup_confirmed = _cleanup_spool_probe(settings.pipeline_spool_root, test_name)
        code = "spool_unavailable" if cleanup_confirmed else "spool_cleanup_unconfirmed"
        _record_check(db, run, "deployment.spool", "failed", code)
        return

    if result.get("cleanup_ok") is not True:
        if not _cleanup_spool_probe(settings.pipeline_spool_root, test_name):
            _record_check(db, run, "deployment.spool", "failed", "spool_cleanup_unconfirmed")
            return
        _record_check(db, run, "deployment.spool", "failed", "spool_unavailable")
        return
    if result.get("ok") is True:
        _record_check(db, run, "deployment.spool", "passed", "spool_available")
    else:
        _record_check(db, run, "deployment.spool", "failed", "spool_unavailable")


def _run_spool_process(
    root: str,
    name: str,
    *,
    operation: str,
    timeout: int,
) -> dict[str, object]:
    try:
        completed = subprocess.run(
            [sys.executable, "-c", _SPOOL_PROBE_SCRIPT],
            input=json.dumps(
                {"root": root, "name": name, "operation": operation},
                separators=(",", ":"),
            ),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except OSError as exc:
        raise _SpoolProbeLaunchFailure from exc
    if completed.returncode != 0:
        raise _SpoolProbeUnavailable
    try:
        result = json.loads(completed.stdout)
    except (TypeError, json.JSONDecodeError) as exc:
        raise _SpoolProbeUnavailable from exc
    if not isinstance(result, dict) or not isinstance(result.get("ok"), bool):
        raise _SpoolProbeUnavailable
    return result


def _cleanup_spool_probe(root: str, name: str) -> bool:
    try:
        result = _run_spool_process(
            root,
            name,
            operation="cleanup",
            timeout=_DIAGNOSTIC_SPOOL_CLEANUP_TIMEOUT_SECONDS,
        )
    except (subprocess.TimeoutExpired, _SpoolProbeUnavailable):
        return False
    return result.get("ok") is True


def _check_schema(db: Session, run: LiveDiagnosticRun) -> None:
    if not _start_check(db, run, "deployment.schema"):
        return
    current = None
    expected = None
    code = "schema_revision_unavailable"
    try:
        expected = head_revision()
        current = _run_database_probe(db, "schema")
        ready = current == expected
    except _DatabaseProbeTimeout:
        db.rollback()
        code = "schema_revision_timeout"
        ready = False
    except Exception as exc:
        db.rollback()
        code = (
            "schema_revision_timeout"
            if _database_error_code(exc) == "database_timeout"
            else "schema_revision_unavailable"
        )
        ready = False
    _record_check(
        db,
        run,
        "deployment.schema",
        "passed" if ready else "failed",
        "schema_current" if ready else "schema_not_current" if current is not None else code,
        details={
            "current_revision": current or "unavailable",
            "expected_revision": expected or "unavailable",
        },
    )


def _run_database_probe(db: Session, operation: str) -> str | None:
    """Run application database SQL in an isolated, wall-clock-bounded process."""
    bind = db.get_bind()
    url = bind.url if isinstance(bind, Engine) else bind.engine.url
    if url.get_backend_name() == "sqlite" and (
        not url.database or url.database == ":memory:" or url.query.get("mode") == "memory"
    ):
        return _run_in_memory_database_probe(db, operation)
    try:
        completed = subprocess.run(
            [sys.executable, "-c", _DATABASE_PROBE_SCRIPT],
            input=json.dumps(
                {
                    "url": url.render_as_string(hide_password=False),
                    "operation": operation,
                },
                separators=(",", ":"),
            ),
            capture_output=True,
            text=True,
            timeout=_DIAGNOSTIC_DATABASE_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise _DatabaseProbeTimeout from exc
    except OSError as exc:
        raise _DatabaseProbeUnavailable from exc
    if completed.returncode != 0:
        raise _DatabaseProbeUnavailable
    try:
        result = json.loads(completed.stdout)
    except (TypeError, json.JSONDecodeError) as exc:
        raise _DatabaseProbeUnavailable from exc
    if isinstance(result, dict) and result.get("timeout") is True:
        raise _DatabaseProbeTimeout
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise _DatabaseProbeUnavailable
    revision = result.get("revision")
    if revision is None:
        return None
    return str(revision)


def _run_in_memory_database_probe(db: Session, operation: str) -> str | None:
    """Preserve the caller connection's busy timeout for in-memory test databases."""
    previous_timeout = int(db.execute(text("PRAGMA busy_timeout")).scalar_one())
    db.execute(text(f"PRAGMA busy_timeout = {_DIAGNOSTIC_DATABASE_TIMEOUT_MS}"))
    try:
        if operation == "database":
            db.execute(text("SELECT 1")).scalar_one()
            return None
        revision = db.execute(text("SELECT version_num FROM alembic_version")).scalars().all()
        return str(revision[0]) if len(revision) == 1 else None
    finally:
        db.execute(text(f"PRAGMA busy_timeout = {previous_timeout}"))


def _database_error_code(error: Exception) -> str:
    if isinstance(error, _DatabaseProbeTimeout):
        return "database_timeout"
    if isinstance(error, _DatabaseProbeUnavailable):
        return "database_unavailable"
    original = getattr(error, "orig", error)
    sqlstate = getattr(original, "sqlstate", "") or getattr(original, "pgcode", "")
    if sqlstate == "57014":
        return "database_timeout"
    message = str(original).casefold()
    if any(
        marker in message
        for marker in ("timeout", "timed out", "database is locked", "database is busy")
    ):
        return "database_timeout"
    return "database_unavailable"


def _safe_error_code(error: Exception) -> str:
    if isinstance(error, ConnectionNotConfiguredError):
        return "credentials_not_configured"
    if isinstance(error, ConnectorError):
        value = str(error.code)
        return value if value.replace("_", "").isalnum() else "provider_unavailable"
    if isinstance(error, SecretStorageError):
        return "credential_check_failed"
    return "provider_unavailable"


def _connection_error_code(error: Exception) -> str:
    diagnostic_code = getattr(error, "diagnostic_code", None)
    if diagnostic_code in {"default_dataset_not_configured", "source_not_found"}:
        return diagnostic_code
    return _safe_error_code(error)


def _record_check(
    db: Session,
    run: LiveDiagnosticRun,
    key: str,
    status: str,
    code: str,
    *,
    details: dict[str, str] | None = None,
    exception: Exception | None = None,
) -> None:
    _renew_diagnostic_lease(db, run)
    checks = json.loads(run.checks_json)
    changed = False
    for item in checks:
        if item["key"] == key:
            if item.get("status") in TERMINAL_DIAGNOSTIC_CHECK_STATUSES:
                break
            item.update(status=status, code=code)
            if status in TERMINAL_DIAGNOSTIC_CHECK_STATUSES:
                item["completed_at"] = datetime.now(UTC).isoformat()
            else:
                item.pop("completed_at", None)
            if details:
                item["details"] = details
            if isinstance(exception, ConnectorError):
                # Only typed protocol facts, not provider messages or upstream references.
                item["report_protocol"] = {
                    "http_status": safe_http_status(exception.http_status),
                    "sqlstate": safe_sqlstate(exception.sqlstate),
                }
            else:
                item.pop("report_protocol", None)
            changed = True
            break
    if changed:
        _write_checks_under_lease(db, run, checks)
        if status == "failed" or (status == "blocked" and exception is not None):
            provider, _, stage = key.partition(".")
            log_event(
                log,
                "diagnostic.check.failed",
                outcome="failed",
                reference_id=run.id,
                run_id=run.id,
                user_id=run.user_id,
                provider=provider,
                operation=f"{stage}_check",
                stage=stage,
                error_code=code,
                exception_type=type(exception).__name__
                if exception is not None
                else "not_applicable",
                traceback=(
                    safe_exception_traceback((type(exception), exception, exception.__traceback__))
                    if exception is not None
                    else ""
                ),
                http_status=exception.http_status
                if isinstance(exception, ConnectorError)
                else None,
                sqlstate=exception.sqlstate if isinstance(exception, ConnectorError) else None,
                provider_correlation_id=exception.provider_correlation_id
                if isinstance(exception, ConnectorError)
                else None,
            )


def _start_check(db: Session, run: LiveDiagnosticRun, key: str) -> bool:
    _renew_diagnostic_lease(db, run)
    current = db.get(LiveDiagnosticRun, run.id)
    if current is None:
        raise DiagnosticLeaseLost()
    if current.cancel_requested_at is not None:
        raise DiagnosticCancelled()
    if _active_administrator(db, run.user_id) is None:
        raise DiagnosticAdministratorUnavailable()
    if current.deadline_at is not None and current.deadline_at <= utcnow():
        raise DiagnosticDeadlineExpired()
    checks = json.loads(run.checks_json)
    started = False
    for item in checks:
        if item["key"] == key and item["status"] == "pending":
            item["status"] = "running"
            item["started_at"] = datetime.now(UTC).isoformat()
            started = True
            break
    if started:
        _write_checks_under_lease(db, run, checks)
    return started


def _write_checks_under_lease(
    db: Session, run: LiveDiagnosticRun, checks: list[dict[str, object]]
) -> None:
    worker_token = run.worker_token
    now = utcnow()
    if not worker_token:
        raise DiagnosticLeaseLost()
    serialized = json.dumps(checks, separators=(",", ":"))
    result = execute_dml(
        db,
        update(LiveDiagnosticRun)
        .where(
            LiveDiagnosticRun.id == run.id,
            LiveDiagnosticRun.status == "running",
            LiveDiagnosticRun.worker_token == worker_token,
            LiveDiagnosticRun.lease_expires_at > now,
            LiveDiagnosticRun.checks_json == run.checks_json,
        )
        .values(checks_json=serialized),
    )
    if result.rowcount != 1:
        db.rollback()
        raise DiagnosticLeaseLost()
    db.commit()
    db.refresh(
        run,
        attribute_names=[
            "checks_json",
            "cancel_requested_at",
            "deadline_at",
            "status",
            "worker_token",
            "lease_expires_at",
        ],
    )


def _renew_diagnostic_lease(db: Session, run: LiveDiagnosticRun) -> None:
    worker_token = run.worker_token
    now = utcnow()
    if not worker_token:
        raise DiagnosticLeaseLost()
    result = execute_dml(
        db,
        update(LiveDiagnosticRun)
        .where(
            LiveDiagnosticRun.id == run.id,
            LiveDiagnosticRun.status == "running",
            LiveDiagnosticRun.worker_token == worker_token,
            LiveDiagnosticRun.lease_expires_at > now,
        )
        .values(lease_expires_at=now + timedelta(seconds=RUN_LEASE_SECONDS)),
    )
    if result.rowcount != 1:
        db.rollback()
        raise DiagnosticLeaseLost()
    db.refresh(
        run,
        attribute_names=[
            "checks_json",
            "cancel_requested_at",
            "deadline_at",
            "status",
            "worker_token",
            "lease_expires_at",
        ],
    )


def _record_unexpected_failure(run_id: str, worker_token: str, error: Exception) -> None:
    try:
        with current_session_factory()() as db:
            run = db.get(LiveDiagnosticRun, run_id)
            if (
                run is None
                or run.status != "running"
                or run.worker_token != worker_token
                or run.lease_expires_at is None
                or run.lease_expires_at <= utcnow()
            ):
                return
            if run.suite_version == "route-matrix-v1":
                provision = db.scalar(
                    select(LiveDiagnosticResource).where(
                        LiveDiagnosticResource.run_id == run.id,
                        LiveDiagnosticResource.resource_kind == "foundry_dataset",
                        LiveDiagnosticResource.state.in_(
                            ("creating", "uncertain", "reconciliation_required")
                        ),
                    )
                )
                if provision is not None:
                    from app.services.diagnostic_matrix_execution import _stop_uncertain_provision

                    _stop_uncertain_provision(db, run, provision)
                    log_event(
                        log,
                        "diagnostic.check.failed",
                        outcome="failed",
                        reference_id=run_id,
                        run_id=run_id,
                        user_id=run.user_id,
                        operation="diagnostic_dataset_create",
                        error_code="matrix_provision_uncertain",
                        exception_type=type(error).__name__,
                        traceback=safe_exception_traceback(
                            (type(error), error, error.__traceback__)
                        ),
                    )
                    return
            pending_child = _pending_diagnostic_child(db, run_id, run.checks_json)
            if pending_child is not None:
                # Keep the deployment slot and durable child intent recoverable.
                # The supervisor will find an already-enqueued child by its
                # idempotency token or settle an interrupted dispatch.
                status = "waiting_child" if pending_child.pipeline_run_id else "queued"
                result = execute_dml(
                    db,
                    update(LiveDiagnosticRun)
                    .where(
                        LiveDiagnosticRun.id == run_id,
                        LiveDiagnosticRun.status == "running",
                        LiveDiagnosticRun.worker_token == worker_token,
                        LiveDiagnosticRun.lease_expires_at > utcnow(),
                    )
                    .values(status=status, worker_token=None, lease_expires_at=None),
                )
                if result.rowcount != 1:
                    db.rollback()
                    return
                user_id = run.user_id
                db.commit()
                log_event(
                    log,
                    "pipeline.run.unexpected_failure",
                    outcome="recoverable",
                    reference_id=run_id,
                    run_id=run_id,
                    user_id=user_id,
                    operation="live_diagnostics",
                    exception_type=type(error).__name__,
                    traceback=safe_exception_traceback((type(error), error, error.__traceback__)),
                )
                return
            checks = json.loads(run.checks_json)
            for item in checks:
                if item["status"] == "running":
                    item.update(
                        status="failed",
                        code="diagnostic_worker_failed",
                        completed_at=datetime.now(UTC).isoformat(),
                    )
                elif item["status"] == "pending":
                    item.update(
                        status="skipped",
                        code="diagnostic_not_run",
                        completed_at=datetime.now(UTC).isoformat(),
                    )
            now = utcnow()
            result = execute_dml(
                db,
                update(LiveDiagnosticRun)
                .where(
                    LiveDiagnosticRun.id == run_id,
                    LiveDiagnosticRun.status == "running",
                    LiveDiagnosticRun.worker_token == worker_token,
                    LiveDiagnosticRun.lease_expires_at > now,
                    LiveDiagnosticRun.checks_json == run.checks_json,
                )
                .values(
                    checks_json=json.dumps(checks, separators=(",", ":")),
                    status="completed_with_failures",
                    active_slot=None,
                    worker_token=None,
                    lease_expires_at=None,
                    finished_at=now,
                ),
            )
            if result.rowcount != 1:
                db.rollback()
                return
            user_id = run.user_id
            db.commit()
        log_event(
            log,
            "pipeline.run.unexpected_failure",
            outcome="failed",
            reference_id=run_id,
            run_id=run_id,
            user_id=user_id,
            operation="live_diagnostics",
            exception_type=type(error).__name__,
            traceback=safe_exception_traceback((type(error), error, error.__traceback__)),
        )
    except Exception:
        log.error("Unable to finalize diagnostic run %s after worker failure", run_id)


def _pending_diagnostic_child(
    db: Session, run_id: str, checks_json: str
) -> LiveDiagnosticChild | None:
    """Return a child whose durable result still needs supervisor reconciliation."""
    try:
        checks = json.loads(checks_json)
    except (TypeError, ValueError):
        checks = []
    by_key = {
        item.get("key"): item
        for item in checks
        if isinstance(item, dict) and isinstance(item.get("key"), str)
    }
    children = db.scalars(
        select(LiveDiagnosticChild)
        .where(LiveDiagnosticChild.run_id == run_id)
        .order_by(LiveDiagnosticChild.created_at.asc())
    ).all()
    for child in children:
        check = by_key.get(child.check_key)
        if child.dispatch_state in {"prepared", "dispatching", "linked", "uncertain"}:
            return child
        if child.dispatch_state in {"succeeded", "failed", "cancelled"} and (
            check is None or check.get("status") not in TERMINAL_DIAGNOSTIC_CHECK_STATUSES
        ):
            return child
    return None


def _active_administrator(db: Session, user_id: str) -> User | None:
    user = db.scalar(
        select(User)
        .options(selectinload(User.roles))
        .where(User.id == user_id)
        .execution_options(populate_existing=True)
    )
    if user is None or not user.is_active or "administrator" not in user.role_names:
        return None
    return user


def _diagnostic_catalog_credential_resolver(
    db: Session,
    settings: Settings,
    user: User,
    provider: str,
    run_id: str,
    expected_identity: tuple[str, datetime],
):
    expected_provider = provider.casefold()

    def resolve(*, user_id: str, provider: str, purpose: str) -> dict[str, str]:
        if user_id != user.id or provider.casefold() != expected_provider:
            raise DiagnosticCredentialsStale()
        if _active_administrator(db, user_id) is None:
            raise DiagnosticAdministratorUnavailable()
        try:
            credentials, secret_id, revision = decrypt_user_credentials_for_run_with_revision(
                db,
                settings,
                user=user,
                provider=expected_provider,
                request=RequestMetadata(reference_id=run_id),
                purpose="diagnostic_catalog",
            )
        except ConnectionNotConfiguredError as exc:
            raise DiagnosticCredentialsStale() from exc
        if (secret_id, revision) != expected_identity:
            raise DiagnosticCredentialsStale()
        return credentials

    return resolve


def _diagnostic_compute_state(value: object) -> str:
    state = value.upper() if isinstance(value, str) else "UNKNOWN"
    return state if state in _DATABRICKS_STATE_VALUES else "UNKNOWN"


def _diagnostic_compute_kind(value: object) -> str:
    return (
        value if isinstance(value, str) and value in {"classic_cluster", "warehouse"} else "unknown"
    )


def _saved_diagnostic_compute_state(details: Mapping[str, object]) -> str:
    if "compute_state" in details:
        return _diagnostic_compute_state(details["compute_state"])
    return "RUNNING" if details.get("compute_ready") == "true" else "UNKNOWN"


def _startup_deadline(
    details: Mapping[str, object], settings: Settings, run: LiveDiagnosticRun
) -> datetime:
    previous = details.get("startup_deadline_at")
    if isinstance(previous, str):
        try:
            saved = datetime.fromisoformat(previous)
            if saved.tzinfo is not None:
                saved = saved.astimezone(UTC).replace(tzinfo=None)
        except ValueError:
            saved = utcnow() + timedelta(
                seconds=settings.pipeline_databricks_startup_timeout_seconds
            )
    else:
        saved = utcnow() + timedelta(seconds=settings.pipeline_databricks_startup_timeout_seconds)
    return min(saved, run.deadline_at) if run.deadline_at is not None else saved


def _diagnostic_databricks_io(deadline: datetime):
    stopped = _DIAGNOSTIC_STOP_EVENT.get()
    return databricks_diagnostic_io(
        deadline, clock=utcnow, stopping=stopped.is_set if stopped is not None else lambda: False
    )


def _diagnostic_sql_timeout() -> ConnectorError:
    return ConnectorError(
        TransferErrorCode.CONNECTION_TIMEOUT,
        "Databricks SQL did not become available before the diagnostic deadline.",
        retryable=False,
    )


def _diagnostic_wait(seconds: float) -> None:
    stopped = _DIAGNOSTIC_STOP_EVENT.get()
    if stopped is None:
        time.sleep(seconds)
    elif stopped.wait(seconds):
        raise DiagnosticWorkerStopping()


def _require_diagnostic_wait_authorized(
    db: Session, run: LiveDiagnosticRun, user: User, expected_identity: tuple[str, datetime]
) -> None:
    stopped = _DIAGNOSTIC_STOP_EVENT.get()
    if stopped is not None and stopped.is_set():
        raise DiagnosticWorkerStopping()
    _renew_diagnostic_lease(db, run)
    current = db.get(LiveDiagnosticRun, run.id)
    if current is None:
        raise DiagnosticLeaseLost()
    if current.cancel_requested_at is not None:
        raise DiagnosticCancelled()
    if current.deadline_at is not None and current.deadline_at <= utcnow():
        raise DiagnosticDeadlineExpired()
    if _active_administrator(db, user.id) is None:
        raise DiagnosticAdministratorUnavailable()
    if _credential_identity(db, user.id, "databricks") != expected_identity:
        raise DiagnosticCredentialsStale()
    # Do not hold a SQLite read transaction or a pooled database connection
    # during the provider call or while waiting for the next observation.
    db.commit()


def _request_diagnostic_compute_start(
    db: Session,
    *,
    run: LiveDiagnosticRun,
    user: User,
    settings: Settings,
    expected_identity: tuple[str, datetime],
    observed_state: str = "STOPPED",
    prior_details: Mapping[str, object] | None = None,
    progress: Callable[[dict[str, str]], None] | None = None,
    on_error: Callable[[Exception], None] | None = None,
    additional_authorization: Callable[[], None] | None = None,
) -> str:
    """Submit an authorized start once, then observe it until ready or terminal."""
    if not settings.pipeline_databricks_startup_contract_verified:
        return "sql_operations_disabled"
    if _active_administrator(db, user.id) is None:
        raise DiagnosticAdministratorUnavailable()
    try:
        credentials, secret_id, revision = decrypt_user_credentials_for_run_with_revision(
            db,
            settings,
            user=user,
            provider="databricks",
            request=RequestMetadata(reference_id=run.id),
            purpose="diagnostic_compute_start",
        )
    except ConnectionNotConfiguredError as exc:
        raise DiagnosticCredentialsStale() from exc
    if (secret_id, revision) != expected_identity:
        raise DiagnosticCredentialsStale()

    prior = prior_details or {}
    state = _diagnostic_compute_state(observed_state)
    initial_state = _diagnostic_compute_state(prior.get("initial_compute_state", state))
    kind = _diagnostic_compute_kind(credentials.get("compute_kind"))
    outcome = prior.get("startup_outcome", "not_requested")
    outcome = (
        outcome
        if isinstance(outcome, str) and outcome in _DATABRICKS_START_OUTCOMES
        else "not_requested"
    )
    if state in _DATABRICKS_READY_STATES:
        return "compute_ready"
    if state in _DATABRICKS_FAILED_STATES:
        return "compute_start_failed"
    if state in _DATABRICKS_STOPPED_STATES and credentials.get("startup_policy") != "allow_start":
        return "compute_start_not_authorized"
    if state not in _DATABRICKS_STOPPED_STATES | _DATABRICKS_STARTING_STATES:
        return "compute_not_ready"
    deadline_at = _startup_deadline(prior, settings, run)
    deadline = time.monotonic() + max(0.0, (deadline_at - utcnow()).total_seconds())
    if deadline_at <= utcnow():
        return "compute_start_timeout"

    last_progress: dict[str, str] = {}

    def publish(current_state: str, error_code: str = "") -> None:
        nonlocal last_progress
        facts = {
            "compute_kind": kind,
            "initial_compute_state": initial_state,
            "last_compute_state": current_state,
            "startup_outcome": outcome,
            "startup_deadline_at": deadline_at.isoformat(),
        }
        if error_code:
            facts["last_poll_error_code"] = error_code
        if progress is not None and facts != last_progress:
            progress(facts)
        last_progress = facts

    _require_diagnostic_wait_authorized(db, run, user, expected_identity)
    publish(_diagnostic_compute_state(prior.get("last_compute_state", state)))
    # If recovery follows a confirmed or ambiguous submission, observe it
    # without issuing another provider start. The compute attempt service also
    # fences a concurrent/crash-window submission for the same compute identity.
    if outcome == "not_requested":
        if state in _DATABRICKS_STARTING_STATES:
            # This is a read-only observation of a start already in progress,
            # whether initiated by the app or by an external administrator.
            outcome = "waiting_for_existing_start"
        else:
            from app.services.databricks_compute import request_compute_start

            def authorize_start() -> None:
                _require_diagnostic_compute_start_authorized(
                    db,
                    run_id=run.id,
                    worker_token=run.worker_token or "",
                    user_id=user.id,
                    expected_identity=expected_identity,
                )
                if additional_authorization is not None:
                    additional_authorization()

            try:
                with _diagnostic_databricks_io(deadline_at):
                    result = request_compute_start(
                        db,
                        settings=settings,
                        user=user,
                        credentials=credentials,
                        connector_resolver=connection_tester_for,
                        observed_state=state,
                        require_opt_in=True,
                        on_uncertain=on_error,
                        before_start=authorize_start,
                    )
            except ConnectorError as exc:
                _require_diagnostic_wait_authorized(db, run, user, expected_identity)
                if on_error is not None:
                    on_error(exc)
                if exc.code in _DATABRICKS_TERMINAL_OBSERVATION_ERRORS:
                    return _safe_error_code(exc)
                # A transient or ambiguous start response must be observed,
                # not treated as proof that the cluster will never start.
                if not exc.retryable and exc.code != TransferErrorCode.COMPUTE_NOT_READY:
                    return _safe_error_code(exc)
                outcome = "start_uncertain"
            except (ValueError, LookupError) as exc:
                if on_error is not None:
                    on_error(exc)
                return _safe_error_code(exc)
            else:
                returned = result.get("outcome", "start_uncertain")
                outcome = returned if returned in _DATABRICKS_START_OUTCOMES else "start_uncertain"
        _require_diagnostic_wait_authorized(db, run, user, expected_identity)
        publish(state)

    connector = _diagnostic_connection_tester_for("databricks")
    status_reader = getattr(connector, "compute_status", None)
    if not callable(status_reader):
        return "internal_error"
    poll_seconds = max(1, settings.pipeline_databricks_startup_poll_seconds)
    while time.monotonic() < deadline and utcnow() < deadline_at:
        _require_diagnostic_wait_authorized(db, run, user, expected_identity)
        try:
            with _diagnostic_databricks_io(deadline_at):
                status = status_reader(credentials)
        except ConnectorError as exc:
            _require_diagnostic_wait_authorized(db, run, user, expected_identity)
            if on_error is not None:
                on_error(exc)
            if exc.code in _DATABRICKS_TERMINAL_OBSERVATION_ERRORS:
                return _safe_error_code(exc)
            publish(state, _safe_error_code(exc))
            if utcnow() >= deadline_at:
                break
        else:
            _require_diagnostic_wait_authorized(db, run, user, expected_identity)
            state = _diagnostic_compute_state(
                status.get("state") if isinstance(status, Mapping) else None
            )
            publish(state)
            if utcnow() >= deadline_at:
                break
            if state in _DATABRICKS_READY_STATES:
                return "compute_ready"
            if state in _DATABRICKS_FAILED_STATES:
                return "compute_start_failed"
        _diagnostic_wait(min(poll_seconds, max(0, deadline - time.monotonic())))
    return "compute_start_uncertain" if outcome == "start_uncertain" else "compute_start_timeout"


def _probe_diagnostic_catalog(
    db: Session,
    *,
    run: LiveDiagnosticRun,
    user: User,
    provider: str,
    settings: Settings,
    expected_identity: tuple[str, datetime],
) -> None:
    """Read catalog data; retry a warming Databricks SQL endpoint after startup."""
    compute = _diagnostic_check(run, "databricks.compute")
    details = compute.get("details")
    waiting_for_sql = provider == "databricks"
    started_compute = waiting_for_sql and compute.get("code") == "compute_ready_after_start"
    deadline = (
        _startup_deadline(details if isinstance(details, dict) else {}, settings, run)
        if waiting_for_sql
        else None
    )
    last_error: ConnectorError | None = None
    while True:
        if waiting_for_sql:
            _require_diagnostic_wait_authorized(db, run, user, expected_identity)
        if deadline is not None and utcnow() >= deadline:
            raise last_error or _diagnostic_sql_timeout()
        catalog_user = _active_administrator(db, run.user_id)
        if catalog_user is None:
            raise DiagnosticAdministratorUnavailable()
        catalog = UserCatalog(
            db,
            settings,
            catalog_user,
            credential_resolver=_diagnostic_catalog_credential_resolver(
                db, settings, catalog_user, provider, run.id, expected_identity
            ),
            cache_enabled=False,
            allow_compute_start=False,
            require_administrator=True,
            expected_credential_identity=expected_identity,
        )
        try:
            with _diagnostic_databricks_io(deadline) if deadline is not None else nullcontext():
                namespaces = catalog.list_namespaces(provider)
            if deadline is not None:
                _require_diagnostic_wait_authorized(db, run, user, expected_identity)
                if utcnow() >= deadline:
                    raise _diagnostic_sql_timeout()
            if _active_administrator(db, run.user_id) is None:
                raise DiagnosticAdministratorUnavailable()
            if _credential_identity(db, user.id, provider) != expected_identity:
                raise DiagnosticCredentialsStale()
            if namespaces:
                with _diagnostic_databricks_io(deadline) if deadline is not None else nullcontext():
                    catalog.list_objects(provider, namespaces[0].name, diagnostic_probe=True)
                if deadline is not None:
                    _require_diagnostic_wait_authorized(db, run, user, expected_identity)
                    if utcnow() >= deadline:
                        raise _diagnostic_sql_timeout()
                if _active_administrator(db, run.user_id) is None:
                    raise DiagnosticAdministratorUnavailable()
                if _credential_identity(db, user.id, provider) != expected_identity:
                    raise DiagnosticCredentialsStale()
            db.commit()
            return
        except ConnectorError as exc:
            db.rollback()
            last_error = exc
            if deadline is not None:
                _require_diagnostic_wait_authorized(db, run, user, expected_identity)
            if (
                deadline is None
                or utcnow() >= deadline
                or not (
                    exc.retryable
                    or (started_compute and exc.code == TransferErrorCode.COMPUTE_NOT_READY)
                )
            ):
                raise
            _record_check(db, run, "databricks.catalog", "running", "compute_sql_starting")
            _diagnostic_wait(
                min(
                    settings.pipeline_databricks_startup_poll_seconds,
                    max(0.0, (deadline - utcnow()).total_seconds()),
                )
            )


def _require_diagnostic_compute_start_authorized(
    db: Session,
    *,
    run_id: str,
    worker_token: str,
    user_id: str,
    expected_identity: tuple[str, datetime],
) -> None:
    now = utcnow()
    run = db.scalar(
        select(LiveDiagnosticRun)
        .where(
            LiveDiagnosticRun.id == run_id,
            LiveDiagnosticRun.user_id == user_id,
            LiveDiagnosticRun.status == "running",
            LiveDiagnosticRun.worker_token == worker_token,
            LiveDiagnosticRun.lease_expires_at > now,
            LiveDiagnosticRun.cancel_requested_at.is_(None),
            LiveDiagnosticRun.deadline_at > now,
        )
        .with_for_update()
    )
    if run is None:
        raise DiagnosticLeaseLost()
    if _active_administrator(db, user_id) is None:
        raise DiagnosticAdministratorUnavailable()
    if _credential_identity(db, user_id, "databricks") != expected_identity:
        raise DiagnosticCredentialsStale()


def _credential_identity(db: Session, user_id: str, provider: str) -> tuple[str, datetime] | None:
    row = db.execute(
        select(UserSecret.id, UserSecret.updated_at).where(
            UserSecret.user_id == user_id,
            UserSecret.provider == provider,
        )
    ).one_or_none()
    return (row.id, row.updated_at) if row is not None else None


def _block_pending_checks(db: Session, run: LiveDiagnosticRun, code: str) -> None:
    _renew_diagnostic_lease(db, run)
    checks = json.loads(run.checks_json)
    changed = False
    for item in checks:
        if item["status"] == "pending":
            item.update(
                status="blocked",
                code=code,
                completed_at=datetime.now(UTC).isoformat(),
            )
            changed = True
    if changed:
        _write_checks_under_lease(db, run, checks)


def _finish_run(db: Session, run: LiveDiagnosticRun, status: str) -> None:
    pending_child = _pending_diagnostic_child(db, run.id, run.checks_json)
    if pending_child is not None:
        _renew_diagnostic_lease(db, run)
        now = utcnow()
        result = execute_dml(
            db,
            update(LiveDiagnosticRun)
            .where(
                LiveDiagnosticRun.id == run.id,
                LiveDiagnosticRun.status == "running",
                LiveDiagnosticRun.worker_token == run.worker_token,
                LiveDiagnosticRun.lease_expires_at > now,
                LiveDiagnosticRun.checks_json == run.checks_json,
            )
            .values(
                status="waiting_child" if pending_child.pipeline_run_id else "queued",
                worker_token=None,
                lease_expires_at=None,
            ),
        )
        if result.rowcount != 1:
            db.rollback()
            raise DiagnosticLeaseLost()
        db.commit()
        return
    _renew_diagnostic_lease(db, run)
    now = utcnow()
    previous_checks_json = run.checks_json
    checks = json.loads(run.checks_json)
    for item in checks:
        if item.get("status") in {"pending", "running"}:
            item.update(
                status="skipped",
                code="diagnostic_not_run",
                completed_at=datetime.now(UTC).isoformat(),
            )
    run.checks_json = json.dumps(checks, separators=(",", ":"))
    if run.cancel_requested_at is not None:
        for item in checks:
            if item.get("status") in {"pending", "running"}:
                item.update(
                    status="skipped",
                    code="diagnostic_cancelled",
                    completed_at=datetime.now(UTC).isoformat(),
                )
        run.checks_json = json.dumps(checks, separators=(",", ":"))
        status = "cancelled"
    result = execute_dml(
        db,
        update(LiveDiagnosticRun)
        .where(
            LiveDiagnosticRun.id == run.id,
            LiveDiagnosticRun.status == "running",
            LiveDiagnosticRun.worker_token == run.worker_token,
            LiveDiagnosticRun.lease_expires_at > now,
            LiveDiagnosticRun.checks_json == previous_checks_json,
        )
        .values(
            checks_json=run.checks_json,
            status=status,
            active_slot=None,
            finished_at=now,
            worker_token=None,
            lease_expires_at=None,
        ),
    )
    if result.rowcount != 1:
        db.rollback()
        raise DiagnosticLeaseLost()
    db.commit()


class DiagnosticCancelled(RuntimeError):
    """The administrator requested cancellation of the diagnostic suite."""


class DiagnosticDeadlineExpired(RuntimeError):
    """The diagnostic suite exceeded its persisted deadline."""
