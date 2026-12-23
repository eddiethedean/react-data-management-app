"""Durable pipeline run state machine, leases, cancellation, and events."""

from __future__ import annotations

import json
import logging
import re
import shutil
import stat
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi import Request
from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import Session

from app.config import Settings
from app.connectors.errors import TransferErrorCode
from app.connectors.locators import (
    DefinitionSnapshot,
    PostgresAppendPolicy,
    PostgresReplacePolicy,
    parse_locator,
)
from app.connectors.redaction import redact_mapping, redact_text
from app.connectors.registry import route_allowed, writer_enabled
from app.db_compat import execute_dml, insert_for, scalar_returning
from app.domain.feedback import DataImpact
from app.logging_config import log_event
from app.models import (
    DatabricksComputeAttempt,
    DatabricksPublication,
    LiveDiagnosticChild,
    PipelineDefinition,
    PipelineRun,
    PipelineRunEvent,
    PipelineRunStatus,
    User,
    new_id,
    utcnow,
)
from app.services.audit import record_event
from app.services.diagnostic_reports import safe_http_status, safe_sqlstate
from app.services.pipeline_state import (
    ACTIVE_STATUSES,
    ALLOWED_TRANSITIONS,
    STAGE_FOR_STATUS,
    TERMINAL_STATUSES,
    WORKER_OWNED_STATUSES,
    ActiveRunError,
    PipelineRunStateMachine,
    RunConflictError,
)
from app.services.pipelines import pipelines_with_active_runs
from app.services.submission_admission import require_new_submission

_STATE_MACHINE = PipelineRunStateMachine()
_FOUNDRY_SPOOL_NAME = re.compile(
    r"(?P<run_id>[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})"
    r"(?P<suffix>\.snappy\.parquet|\.chunks)"
)
log = logging.getLogger(__name__)

__all__ = [
    "ACTIVE_STATUSES",
    "ALLOWED_TRANSITIONS",
    "STAGE_FOR_STATUS",
    "TERMINAL_STATUSES",
    "WORKER_OWNED_STATUSES",
    "ActiveRunError",
    "RunConflictError",
    "enqueue_run",
    "janitor",
    "request_cancel",
    "record_guardrail_review",
    "block_run",
    "block_compute_readiness",
    "defer_run_for_databricks_compute",
    "record_reconciliation_review",
    "snapshot_from_definition",
]


@dataclass(frozen=True)
class EnqueuedRun:
    run: PipelineRun
    created: bool


def _require_browser_submission_binding(
    run: PipelineRun, *, pipeline_id: str | None, retry_of: str | None
) -> None:
    if (
        run.is_diagnostic
        or run.pipeline_definition_id is None
        or (pipeline_id is not None and run.pipeline_definition_id != pipeline_id)
    ):
        raise RunConflictError("That submission key belongs to a different pipeline or operation.")
    # Older legacy starts have no binding. Only a recorded explicit retry may
    # replay as a retry, because a normal start can also have a parent run.
    facts = json.loads(run.definition_snapshot_json)
    binding = facts.get("_browser_submission")
    original_retry = binding.get("retry_of") if isinstance(binding, dict) else None
    if original_retry != retry_of:
        raise RunConflictError("That submission key belongs to a different pipeline operation.")


def find_browser_submission(
    db: Session,
    *,
    user_id: str,
    key: str,
    pipeline_id: str | None = None,
    retry_of: str | None = None,
) -> PipelineRun | None:
    """Recover the exact browser command before consulting provider readiness."""
    run = db.scalar(
        select(PipelineRun).where(
            PipelineRun.user_id == user_id, PipelineRun.idempotency_token == key
        )
    )
    if run is not None:
        _require_browser_submission_binding(run, pipeline_id=pipeline_id, retry_of=retry_of)
    return run


def _enqueue_replay(
    run: PipelineRun,
    *,
    pipeline_id: str,
    diagnostic_child_id: str | None,
    browser_submission: bool,
    parent_run_id: str | None,
) -> EnqueuedRun:
    if run.pipeline_definition_id != pipeline_id or run.is_diagnostic != (
        diagnostic_child_id is not None
    ):
        raise RunConflictError("That submission key belongs to a different pipeline or operation.")
    if browser_submission:
        _require_browser_submission_binding(run, pipeline_id=pipeline_id, retry_of=parent_run_id)
    return EnqueuedRun(run, created=False)


def enqueue_run(
    db: Session,
    *,
    user: User,
    pipeline: PipelineDefinition,
    snapshot: DefinitionSnapshot,
    attempt: int = 1,
    parent_run_id: str | None = None,
    idempotency_token: str | None = None,
    diagnostic_child_id: str | None = None,
    diagnostic_worker_token: str | None = None,
    diagnostic_settings: Settings | None = None,
    request: Request | None = None,
    route_policy: Callable[[str, str], bool] | None = None,
    writer_policy: Callable[[str], bool] | None = None,
) -> PipelineRun:
    return enqueue_run_result(
        db,
        user=user,
        pipeline=pipeline,
        snapshot=snapshot,
        attempt=attempt,
        parent_run_id=parent_run_id,
        idempotency_token=idempotency_token,
        diagnostic_child_id=diagnostic_child_id,
        diagnostic_worker_token=diagnostic_worker_token,
        diagnostic_settings=diagnostic_settings,
        request=request,
        route_policy=route_policy,
        writer_policy=writer_policy,
    ).run


def enqueue_run_result(
    db: Session,
    *,
    user: User,
    pipeline: PipelineDefinition,
    snapshot: DefinitionSnapshot,
    attempt: int = 1,
    parent_run_id: str | None = None,
    idempotency_token: str | None = None,
    diagnostic_child_id: str | None = None,
    diagnostic_worker_token: str | None = None,
    diagnostic_settings: Settings | None = None,
    request: Request | None = None,
    route_policy: Callable[[str, str], bool] | None = None,
    writer_policy: Callable[[str], bool] | None = None,
    browser_submission: bool = False,
    allow_concurrent: bool = True,
) -> EnqueuedRun:
    # For diagnostic dispatches, lock suite -> child -> definition. Cancellation
    # locks the suite row too, so enqueue either commits before cancellation (and
    # reconciliation can find/cancel the child) or observes the cancellation.
    from app.models import LiveDiagnosticChild, LiveDiagnosticRun

    diagnostic_suite_id = pipeline.diagnostic_suite_id
    diagnostic_suite = None
    diagnostic_child = None
    if diagnostic_suite_id is not None:
        diagnostic_suite = db.scalar(
            select(LiveDiagnosticRun)
            .where(LiveDiagnosticRun.id == diagnostic_suite_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if diagnostic_child_id is not None:
            diagnostic_child = db.scalar(
                select(LiveDiagnosticChild)
                .where(LiveDiagnosticChild.id == diagnostic_child_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
    # Serialize destination protection with other enqueue paths through the
    # saved pipeline row after acquiring diagnostic admission locks.
    locked_pipeline = db.scalar(
        select(PipelineDefinition)
        .where(PipelineDefinition.id == pipeline.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked_pipeline is None or locked_pipeline.user_id != user.id:
        raise LookupError("That pipeline is no longer available.")
    if locked_pipeline.diagnostic_suite_id is not None:
        if diagnostic_child_id is None:
            raise LookupError("That pipeline is no longer available.")
        if (
            diagnostic_child is None
            or diagnostic_suite is None
            or locked_pipeline.diagnostic_suite_id != diagnostic_suite_id
            or diagnostic_child.user_id != user.id
            or diagnostic_child.run_id != locked_pipeline.diagnostic_suite_id
            or diagnostic_child.pipeline_definition_id != locked_pipeline.id
            or diagnostic_child.idempotency_token != idempotency_token
            or diagnostic_child.dispatch_state not in {"prepared", "dispatching"}
            or diagnostic_suite.status != "running"
            or diagnostic_suite.active_slot != "deployment"
            or diagnostic_suite.worker_token != diagnostic_worker_token
            or diagnostic_suite.worker_token is None
            or diagnostic_suite.lease_expires_at is None
            or diagnostic_suite.lease_expires_at <= utcnow()
            or diagnostic_suite.cancel_requested_at is not None
            or (
                diagnostic_suite.deadline_at is not None
                and diagnostic_suite.deadline_at <= utcnow()
            )
        ):
            raise LookupError("That diagnostic pipeline is no longer available.")
    elif diagnostic_child_id is not None:
        raise LookupError("That pipeline is no longer available.")
    if (
        diagnostic_child is not None
        and diagnostic_suite is not None
        and diagnostic_suite.suite_version == "route-matrix-v1"
    ):
        from app.config import get_settings
        from app.services.diagnostic_matrix import preview_for_phase, validate_phase

        settings = diagnostic_settings or get_settings()
        preview = preview_for_phase(db, diagnostic_suite, diagnostic_child.check_key, settings)
        if preview.id != diagnostic_child.preview_id:
            raise ValueError("The matrix dispatch preview changed.")
        validate_phase(
            db,
            run=diagnostic_suite,
            check=diagnostic_child.check_key,
            preview=preview,
            definition=locked_pipeline,
            settings=settings,
            snapshot=snapshot,
        )
    elif diagnostic_child is not None and diagnostic_child.preview_id is not None:
        from app.config import get_settings
        from app.services.diagnostic_scratch import (
            require_current_preview,
            require_preview_matches_pipeline,
            scratch_approvals,
        )

        settings = diagnostic_settings or get_settings()
        preview = require_current_preview(
            db,
            preview_id=diagnostic_child.preview_id,
            user_id=user.id,
            settings=settings,
            allow_expired_linked_run=True,
        )
        if (
            diagnostic_suite is None
            or diagnostic_suite.approval_digest != preview.approval_digest
            or diagnostic_suite.credential_bindings_json != preview.bindings_json
            or preview.accepted_suite_id != diagnostic_suite.id
        ):
            raise LookupError("That diagnostic preview binding is no longer available.")
        approval = next(
            (
                item
                for item in scratch_approvals(settings)
                if item.approval_id == preview.approval_id
            ),
            None,
        )
        if approval is None:
            raise LookupError("That diagnostic preview approval is no longer available.")
        require_preview_matches_pipeline(
            preview,
            approval=approval,
            user_id=user.id,
            source_provider=snapshot.source_provider,
            source_locator=snapshot.source.model_dump(mode="json", by_alias=True),
            destination_provider=snapshot.destination_provider,
            destination_locator=snapshot.destination.model_dump(mode="json", by_alias=True),
            write_mode=locked_pipeline.write_mode,
            destination_create=locked_pipeline.destination_create,
        )
    elif (
        diagnostic_child is not None
        and diagnostic_suite is not None
        and (diagnostic_suite.approval_digest is not None)
    ):
        raise LookupError("That diagnostic suite requires its accepted preview binding.")
    if idempotency_token:
        existing = db.scalar(
            select(PipelineRun).where(
                PipelineRun.user_id == user.id,
                PipelineRun.idempotency_token == idempotency_token,
            )
        )
        if existing is not None:
            return _enqueue_replay(
                existing,
                pipeline_id=locked_pipeline.id,
                diagnostic_child_id=diagnostic_child_id,
                browser_submission=browser_submission,
                parent_run_id=parent_run_id,
            )
    if diagnostic_child is None:
        require_new_submission(db)
    # The pipeline row lock (PostgreSQL) and the writer reservation taken just above
    # (SQLite) make a second submission wait here until the first one commits.
    if not allow_concurrent and pipelines_with_active_runs(db, [locked_pipeline.id]):
        raise ActiveRunError()
    from app.services.live_diagnostics import (
        diagnostic_resource_identity,
        diagnostic_target_identity,
        require_diagnostic_target_available,
    )

    require_diagnostic_target_available(
        db,
        user_id=user.id,
        provider=locked_pipeline.destination_provider.casefold(),
        resource_identity=diagnostic_resource_identity(
            db, user_id=user.id, pipeline=locked_pipeline
        ),
        legacy_resource_identity=diagnostic_target_identity(locked_pipeline),
        exclude_run_id=diagnostic_suite_id,
        exclude_preview_id=(diagnostic_child.preview_id if diagnostic_child else None),
        destination_locator=snapshot.destination,
    )
    from app.services.destination_identity import destination_connection_identity

    current_connection_identity = destination_connection_identity(
        db,
        user_id=user.id,
        provider=locked_pipeline.destination_provider,
    )
    require_destination_reconciled(
        db,
        user_id=user.id,
        provider=locked_pipeline.destination_provider,
        destination=json.loads(locked_pipeline.destination_locator_json or "{}"),
        connection_identity=current_connection_identity,
    )
    safety_candidates = list(
        db.scalars(
            select(PipelineRun)
            .where(
                PipelineRun.user_id == user.id,
                PipelineRun.pipeline_definition_id == pipeline.id,
                PipelineRun.status.in_(
                    (
                        PipelineRunStatus.FAILED.value,
                        PipelineRunStatus.FAILED_NEEDS_RECONCILIATION.value,
                        PipelineRunStatus.CANCELLED.value,
                    )
                ),
            )
            .order_by(PipelineRun.created_at.desc())
        ).all()
    )
    unresolved = [
        candidate
        for candidate in safety_candidates
        if _run_requires_reconciliation_review(candidate)
        and not _reconciliation_reviewed(candidate)
    ]
    if unresolved:
        raise ValueError(
            "The previous transfer has uncertain destination state. Record reconciliation review "
            f"for run {unresolved[0].id} before retrying."
        )
    latest_pipeline_run = db.scalar(
        select(PipelineRun)
        .where(
            PipelineRun.user_id == user.id,
            PipelineRun.pipeline_definition_id == pipeline.id,
        )
        .order_by(PipelineRun.created_at.desc(), PipelineRun.id.desc())
        .limit(1)
    )
    reviewed_parent = next(
        (
            candidate
            for candidate in safety_candidates
            if _run_requires_reconciliation_review(candidate)
            and _reconciliation_reviewed(candidate)
            and latest_pipeline_run is not None
            and candidate.id == latest_pipeline_run.id
        ),
        None,
    )
    if pipeline.legacy_unsupported:
        raise ValueError("That saved pipeline uses an unsupported provider and cannot be run.")
    is_route_allowed = route_policy or route_allowed
    is_writer_enabled = writer_policy or writer_enabled
    if not is_route_allowed(snapshot.source_provider, snapshot.destination_provider):
        raise ValueError("That saved pipeline uses an unsupported transfer route.")
    if not is_writer_enabled(snapshot.destination_provider):
        raise ValueError("That saved pipeline's destination writer is not enabled.")
    if diagnostic_child is None:
        snapshot = snapshot.model_copy(update={"pipeline_id": locked_pipeline.id})
    snapshot_json = snapshot.model_dump_json()
    if browser_submission and idempotency_token:
        facts = json.loads(snapshot_json)
        facts["_browser_submission"] = {"retry_of": parent_run_id}
        snapshot_json = json.dumps(facts, separators=(",", ":"))
    run = PipelineRun(
        id=new_id(),
        pipeline_definition_id=pipeline.id,
        user_id=user.id,
        definition_snapshot_json=snapshot_json,
        is_diagnostic=diagnostic_child is not None,
        destination_connection_identity=current_connection_identity,
        status=PipelineRunStatus.QUEUED.value,
        stage=STAGE_FOR_STATUS[PipelineRunStatus.QUEUED.value],
        attempt=max(attempt, (reviewed_parent.attempt + 1) if reviewed_parent else attempt),
        parent_run_id=parent_run_id or (reviewed_parent.id if reviewed_parent else None),
        idempotency_token=idempotency_token,
    )
    if idempotency_token:
        values = {
            "id": run.id,
            "pipeline_definition_id": run.pipeline_definition_id,
            "user_id": run.user_id,
            "definition_snapshot_json": run.definition_snapshot_json,
            "is_diagnostic": run.is_diagnostic,
            "destination_connection_identity": run.destination_connection_identity,
            "status": run.status,
            "stage": run.stage,
            "attempt": run.attempt,
            "parent_run_id": run.parent_run_id,
            "idempotency_token": run.idempotency_token,
            "reconciliation_required": False,
        }
        statement = (
            insert_for(db, PipelineRun)
            .values(**values)
            .on_conflict_do_nothing(
                index_elements=[PipelineRun.user_id, PipelineRun.idempotency_token]
            )
        )
        inserted_id = scalar_returning(
            db,
            statement,
            PipelineRun.id,
            fallback=lambda: db.scalar(
                select(PipelineRun.id).where(
                    PipelineRun.user_id == user.id,
                    PipelineRun.idempotency_token == idempotency_token,
                )
            ),
        )
        if inserted_id is None:
            existing = db.scalar(
                select(PipelineRun).where(
                    PipelineRun.user_id == user.id,
                    PipelineRun.idempotency_token == idempotency_token,
                )
            )
            if existing is None:
                raise RunConflictError("The idempotent pipeline run could not be resolved.")
            return _enqueue_replay(
                existing,
                pipeline_id=locked_pipeline.id,
                diagnostic_child_id=diagnostic_child_id,
                browser_submission=browser_submission,
                parent_run_id=parent_run_id,
            )
        run = db.get(PipelineRun, inserted_id)
        if run is None:
            raise RunConflictError("The queued pipeline run could not be loaded.")
    else:
        db.add(run)
        db.flush()
    append_event(db, run, "Run queued.", stage="queued")
    record_event(
        db,
        "pipeline.run_queued",
        request=request,
        actor=user,
        target=user,
        detail={"run_id": run.id, "pipeline_id": pipeline.id},
    )
    log_event(
        log,
        "pipeline.run.queued",
        outcome="success",
        reference_id=run.id,
        run_id=run.id,
        pipeline_id=pipeline.id,
        user_id=user.id,
        attempt=run.attempt,
        operation="enqueue",
        stage=run.stage,
        provider=_run_provider_summary(run),
    )
    db.commit()
    db.refresh(run)
    return EnqueuedRun(run, created=True)


def require_destination_reconciled(
    db: Session,
    *,
    user_id: str,
    provider: str,
    destination: object,
    connection_identity: str | None,
) -> None:
    """Reject a target with an unresolved pipeline outcome on this endpoint."""
    from app.services.live_diagnostics import diagnostic_target_identity_for

    target_identity = diagnostic_target_identity_for(provider, destination)
    uncertain_run_filters = [
        PipelineRun.status == PipelineRunStatus.FAILED_NEEDS_RECONCILIATION.value
    ]
    if provider.casefold() != "databricks" and connection_identity is None:
        uncertain_run_filters.append(PipelineRun.user_id == user_id)
    elif provider.casefold() != "databricks":
        uncertain_run_filters.append(
            or_(
                PipelineRun.destination_connection_identity == connection_identity,
                and_(
                    PipelineRun.user_id == user_id,
                    PipelineRun.destination_connection_identity.is_(None),
                ),
            )
        )
    uncertain_runs = db.scalars(
        select(PipelineRun)
        .where(*uncertain_run_filters)
        .order_by(
            (PipelineRun.user_id == user_id).desc(),
            PipelineRun.finished_at.desc(),
            PipelineRun.id,
        )
    )
    for uncertain_run in uncertain_runs:
        if _reconciliation_reviewed(uncertain_run):
            continue
        try:
            snapshot_json = json.loads(uncertain_run.definition_snapshot_json or "{}")
            if not isinstance(snapshot_json, dict):
                continue
            uncertain_provider = str(snapshot_json.get("destination_provider") or "")
            uncertain_identity = diagnostic_target_identity_for(
                uncertain_provider, snapshot_json.get("destination")
            )
        except (TypeError, ValueError):
            continue
        if uncertain_provider.casefold() == "databricks":
            connection_matches = True
        elif uncertain_run.destination_connection_identity is None or connection_identity is None:
            connection_matches = uncertain_run.user_id == user_id
        else:
            connection_matches = (
                uncertain_run.destination_connection_identity == connection_identity
            )
        if (
            uncertain_provider.casefold() == provider.casefold()
            and uncertain_identity == target_identity
            and connection_matches
        ):
            message = "The destination has an unresolved transfer outcome."
            if uncertain_run.user_id == user_id:
                message += (
                    f" Record reconciliation review for run {uncertain_run.id} before retrying."
                )
            else:
                message += " Ask a deployment operator to locate and review the blocking run."
            raise ValueError(message)


def _run_provider_summary(run: PipelineRun) -> str:
    """Return safe source/destination provider context for diagnostic events."""

    try:
        snapshot = json.loads(getattr(run, "definition_snapshot_json", "") or "{}")
    except (TypeError, ValueError):
        return ""
    if not isinstance(snapshot, dict):
        return ""
    source = str(snapshot.get("source_provider") or "")
    destination = str(snapshot.get("destination_provider") or "")
    if source and destination:
        return f"{source}->{destination}"
    return destination or source


def _run_duration_ms(run: PipelineRun) -> int | None:
    started_at = getattr(run, "started_at", None)
    finished_at = getattr(run, "finished_at", None)
    if started_at is None or finished_at is None:
        return None
    return max(0, int((finished_at - started_at).total_seconds() * 1000))


def _run_diagnostic_detail(
    run: PipelineRun,
    *,
    stage: str | None = None,
    provider_correlation_id: str = "",
    http_status: int | None = None,
    sqlstate: str = "",
    exception_type: str = "",
) -> dict[str, object]:
    """Build a useful run summary without copying locators, schemas, or payload data."""
    try:
        snapshot = json.loads(getattr(run, "definition_snapshot_json", "") or "{}")
    except (TypeError, ValueError):
        snapshot = {}
    if not isinstance(snapshot, dict):
        snapshot = {}

    try:
        verification = json.loads(getattr(run, "verification_json", "") or "{}")
    except (TypeError, ValueError):
        verification = {}
    if not isinstance(verification, dict):
        verification = {}

    detail: dict[str, object] = {
        "user_id": run.user_id,
        "run_id": run.id,
        "pipeline_id": run.pipeline_definition_id or "",
        "run_status": run.status,
        "stage": stage or run.stage,
        "attempt": int(run.attempt or 1),
        "queued_at": run.queued_at.isoformat() if run.queued_at else None,
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "duration_ms": _run_duration_ms(run),
        "source_provider": str(snapshot.get("source_provider") or ""),
        "destination_provider": str(snapshot.get("destination_provider") or ""),
        "source_rows": int(run.source_rows or 0),
        "source_bytes": int(run.source_bytes or 0),
        "loaded_rows": int(run.loaded_rows or 0),
        "loaded_bytes": int(run.loaded_bytes or 0),
        "data_impact": run.data_impact or "",
        "last_safe_stage": run.last_safe_stage or "",
        "retryable": bool(run.retryable),
        "reconciliation_required": bool(run.reconciliation_required),
    }
    for key in ("destination_rows_before", "destination_rows_after", "destination_row_delta"):
        value = verification.get(key)
        detail[key] = value if isinstance(value, int) and not isinstance(value, bool) else None
    verification_level = verification.get("verification_level")
    if isinstance(verification_level, str):
        detail["verification_level"] = verification_level[:64]

    if provider_correlation_id and re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", provider_correlation_id):
        detail["provider_correlation_id"] = provider_correlation_id
    if isinstance(http_status, int) and not isinstance(http_status, bool):
        detail["http_status"] = http_status
    if sqlstate and re.fullmatch(r"[0-9A-Z]{5}", sqlstate.upper()):
        detail["sqlstate"] = sqlstate.upper()
    if exception_type and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]{0,127}", exception_type):
        detail["exception_type"] = exception_type

    if run.error_code:
        detail["error_code"] = run.error_code
    if run.error_summary:
        detail["error_summary"] = redact_text(run.error_summary)
    return redact_mapping(detail)


def _cancel_before_destination_work(
    db: Session,
    run: PipelineRun,
    *,
    last_safe_stage: str,
    message: str,
) -> None:
    """Persist a cancellation known to have occurred before destination writes."""
    resolved_impact = DataImpact.UNCHANGED
    run.last_safe_stage = last_safe_stage
    run.data_impact = resolved_impact.value
    run.reconciliation_required = False
    run.reconciliation_reviewed_at = None
    run.error_code = TransferErrorCode.CANCELLED_BY_USER.value
    run.error_summary = message
    run.retryable = False
    _set_status(run, PipelineRunStatus.CANCELLED.value, lease_token=run.lease_token)
    append_event(db, run, message, stage="cancelled")
    run.verification_json = json.dumps(
        _failure_facts(
            run,
            TransferErrorCode.CANCELLED_BY_USER.value,
            resolved_impact,
            reconciliation_required=False,
            last_safe_stage=last_safe_stage,
        ),
        separators=(",", ":"),
    )
    log_event(
        log,
        "pipeline.run.cancelled",
        outcome="cancelled",
        reference_id=run.id,
        run_id=run.id,
        pipeline_id=run.pipeline_definition_id or "unavailable",
        user_id=run.user_id,
        attempt=run.attempt,
        operation="transfer",
        stage="cancelled",
        provider=_run_provider_summary(run),
        duration_ms=_run_duration_ms(run),
        data_impact=resolved_impact.value,
        cause=run.error_summary,
    )


def request_cancel(db: Session, *, user: User, run_id: str) -> PipelineRun:
    run = owned_run(db, user=user, run_id=run_id)
    # Serialize with the claim before deciding whether the worker must cancel.
    updated = execute_dml(
        db,
        update(PipelineRun)
        .where(PipelineRun.id == run_id, PipelineRun.status.in_(ACTIVE_STATUSES))
        .values(cancel_requested_at=utcnow())
        .execution_options(synchronize_session=False),
    )
    db.refresh(run)
    if not updated.rowcount:
        return run
    if run.status == PipelineRunStatus.QUEUED.value:
        _cancel_before_destination_work(
            db,
            run,
            last_safe_stage=run.stage,
            message="Run cancelled before a worker claimed it.",
        )
    else:
        append_event(db, run, "Cancellation requested.", stage=run.stage)
    db.commit()
    db.refresh(run)
    return run


def record_reconciliation_review(db: Session, *, user: User, run_id: str) -> PipelineRun:
    """Record that an operator reviewed an uncertain destination before retrying."""

    run = owned_run(db, user=user, run_id=run_id)
    if not _run_requires_reconciliation_review(run):
        raise ValueError("This pipeline run does not require reconciliation review.")
    mark_reconciliation_reviewed(db, run)
    db.commit()
    db.refresh(run)
    return run


def reconciliation_review_pending(run: PipelineRun) -> bool:
    return _run_requires_reconciliation_review(run) and not _reconciliation_reviewed(run)


def mark_reconciliation_reviewed(db: Session, run: PipelineRun) -> bool:
    """Record the first review in the caller's transaction."""

    if _reconciliation_reviewed(run):
        return False

    try:
        verification = json.loads(run.verification_json or "{}")
    except (TypeError, ValueError):
        verification = {}
    if not isinstance(verification, dict):
        verification = {}
    reviewed_at = utcnow()
    verification["reconciliation_reviewed_at"] = reviewed_at.isoformat()
    updated = execute_dml(
        db,
        update(PipelineRun)
        .where(
            PipelineRun.id == run.id,
            PipelineRun.status == run.status,
            PipelineRun.reconciliation_reviewed_at.is_(None),
        )
        .values(
            reconciliation_reviewed_at=reviewed_at,
            verification_json=json.dumps(redact_mapping(verification), separators=(",", ":")),
        )
        .execution_options(synchronize_session=False),
    )
    if not updated.rowcount:
        return False
    db.expire(run, ["reconciliation_reviewed_at", "verification_json"])
    append_event(db, run, "Operator recorded reconciliation review.", stage="reconcile")
    return True


def owned_run(db: Session, *, user: User, run_id: str) -> PipelineRun:
    run = db.get(PipelineRun, run_id)
    if run is None or run.user_id != user.id:
        raise LookupError("That pipeline run is no longer available.")
    diagnostic_definition = (
        run.pipeline is not None and run.pipeline.diagnostic_suite_id is not None
    )
    orphaned_diagnostic_child = (
        run.pipeline is None
        and db.scalar(
            select(LiveDiagnosticChild.id)
            .where(LiveDiagnosticChild.pipeline_run_id == run.id)
            .limit(1)
        )
        is not None
    )
    if run.is_diagnostic or diagnostic_definition or orphaned_diagnostic_child:
        current_owner = db.scalar(
            select(User).where(User.id == run.user_id).execution_options(populate_existing=True)
        )
        if current_owner is not None:
            db.expire(current_owner, ["roles"])
        if (
            current_owner is None
            or not current_owner.is_active
            or "administrator" not in current_owner.role_names
        ):
            raise LookupError("That pipeline run is no longer available.")
    return run


def latest_run_map(db: Session, *, user: User, pipeline_ids: list[str]) -> dict[str, PipelineRun]:
    if not pipeline_ids:
        return {}
    runs = list(
        db.scalars(
            select(PipelineRun)
            .where(
                PipelineRun.user_id == user.id,
                PipelineRun.pipeline_definition_id.in_(pipeline_ids),
            )
            .order_by(PipelineRun.created_at.desc())
        ).all()
    )
    latest: dict[str, PipelineRun] = {}
    for run in runs:
        if run.pipeline_definition_id and run.pipeline_definition_id not in latest:
            latest[run.pipeline_definition_id] = run
    return latest


def events_after(
    db: Session,
    *,
    run: PipelineRun,
    after_sequence: int = 0,
    limit: int | None = 200,
    latest: bool = False,
) -> list[PipelineRunEvent]:
    statement = (
        select(PipelineRunEvent)
        .where(
            PipelineRunEvent.run_id == run.id,
            PipelineRunEvent.sequence > after_sequence,
        )
        .order_by(PipelineRunEvent.sequence.desc() if latest else PipelineRunEvent.sequence.asc())
    )
    if limit is not None:
        statement = statement.limit(max(1, limit))
    events = list(db.scalars(statement).all())
    if latest:
        events.reverse()
    return events


def append_event(
    db: Session,
    run: PipelineRun,
    message: str,
    *,
    stage: str | None = None,
    level: str = "info",
    detail: dict | None = None,
) -> PipelineRunEvent:
    statement = (
        update(PipelineRun)
        .where(PipelineRun.id == run.id)
        .values(next_event_sequence=PipelineRun.next_event_sequence + 1)
        .execution_options(synchronize_session=False)
    )
    sequence = scalar_returning(
        db,
        statement,
        PipelineRun.next_event_sequence,
        fallback=lambda: db.scalar(
            select(PipelineRun.next_event_sequence).where(PipelineRun.id == run.id)
        ),
    )
    if sequence is None:
        raise RunConflictError("The pipeline run no longer exists.")
    run.next_event_sequence = int(sequence)
    event = PipelineRunEvent(
        run_id=run.id,
        sequence=int(sequence),
        level=level,
        stage=stage or run.stage,
        message=redact_text(message)[:500],
        detail_json=json.dumps(redact_mapping(detail), separators=(",", ":")) if detail else "",
    )
    db.add(event)
    return event


def claim_run(
    db: Session,
    *,
    worker_id: str,
    lease_seconds: int,
    run_id: str | None = None,
) -> tuple[PipelineRun, str] | None:
    now = utcnow()
    conditions = [
        or_(
            and_(
                PipelineRun.status == PipelineRunStatus.QUEUED.value,
                or_(
                    PipelineRun.next_attempt_at.is_(None),
                    PipelineRun.next_attempt_at <= now,
                ),
            ),
            and_(
                PipelineRun.status.in_(WORKER_OWNED_STATUSES),
                PipelineRun.lease_expires_at.is_not(None),
                PipelineRun.lease_expires_at <= now,
            ),
        )
    ]
    if run_id:
        conditions.append(PipelineRun.id == run_id)
    statement = (
        select(PipelineRun)
        .join(User, User.id == PipelineRun.user_id)
        .where(*conditions)
        .where(User.status == "active")
        .order_by(PipelineRun.queued_at, PipelineRun.id)
        .limit(1)
    )
    postgres = db.get_bind().dialect.name == "postgresql"
    if postgres:
        statement = statement.with_for_update(skip_locked=True)
    run = db.scalar(statement.execution_options(populate_existing=True))
    if run is None:
        return None
    if not postgres:
        # SQLite has no SELECT FOR UPDATE. Lock the write transaction only
        # if the selected run is still eligible, then use its current state.
        locked = execute_dml(
            db,
            update(PipelineRun)
            .where(
                PipelineRun.id == run.id,
                *conditions,
                PipelineRun.user_id.in_(select(User.id).where(User.status == "active")),
            )
            .values(updated_at=now)
            .execution_options(synchronize_session=False),
        )
        if not locked.rowcount:
            db.rollback()
            return None
        db.refresh(run)
    cancellation_stage = run.stage
    if run.status in WORKER_OWNED_STATUSES and run.lease_expires_at is not None:
        if cancellation_stage in {"transfer", "verify"}:
            fail_run(
                db,
                run,
                code=TransferErrorCode.WORKER_LOST,
                summary="The worker lost the lease after destination writes began.",
                retryable=False,
                needs_reconciliation=True,
                # claim_run holds the current database row lock; the expired
                # worker must not be treated as an authorized lease holder.
                lease_token=None,
            )
            return None
        run.status = PipelineRunStatus.QUEUED.value
        run.stage = STAGE_FOR_STATUS[PipelineRunStatus.QUEUED.value]
        run.worker_id = None
        run.lease_token = None
        run.lease_expires_at = None
        append_event(db, run, "Stale worker lease recovered; run requeued.", stage="queued")
    if run.cancel_requested_at is not None:
        _cancel_before_destination_work(
            db,
            run,
            last_safe_stage=cancellation_stage,
            message="Run cancelled before destination writes began.",
        )
        db.commit()
        return None
    lease_token = new_id()
    run.worker_id = worker_id
    run.lease_token = lease_token
    run.lease_expires_at = now + timedelta(seconds=lease_seconds)
    run.heartbeat_at = now
    run.next_attempt_at = None
    if run.started_at is None:
        run.started_at = now
    _transition(run, PipelineRunStatus.VALIDATING.value, lease_token=lease_token)
    append_event(db, run, "Worker claimed the run.", stage="authenticate")
    db.commit()
    db.refresh(run)
    return run, lease_token


def defer_run_for_databricks_compute(
    db: Session,
    run: PipelineRun,
    *,
    lease_token: str,
    settings: Settings,
) -> bool:
    """Requeue a pre-write opted-in run until its durable compute attempt resolves."""

    _refresh_and_require_lease(db, run, lease_token)
    now = utcnow()
    deadline = run.databricks_compute_start_deadline_at
    if run.cancel_requested_at is not None:
        _cancel_before_destination_work(
            db,
            run,
            last_safe_stage=run.stage,
            message="Run cancelled while waiting for Databricks compute readiness.",
        )
        db.commit()
        return True
    if run.stage != "authenticate" or deadline is None or now >= deadline:
        return False
    if run.databricks_compute_attempt_id:
        attempt = db.get(DatabricksComputeAttempt, run.databricks_compute_attempt_id)
        if attempt is None or attempt.status not in {"starting", "ready"}:
            return False
        deadline = min(deadline, attempt.deadline_at)
        run.databricks_compute_start_deadline_at = deadline
        if now >= deadline:
            return False

    run.status = PipelineRunStatus.QUEUED.value
    run.stage = "waiting_for_compute"
    run.worker_id = None
    run.lease_token = None
    run.lease_expires_at = None
    run.heartbeat_at = None
    run.next_attempt_at = min(
        now + timedelta(seconds=settings.pipeline_databricks_startup_poll_seconds), deadline
    )
    append_event(
        db,
        run,
        "Waiting for the authorized Databricks compute startup to become SQL ready.",
        stage="compute_startup",
    )
    db.commit()
    return True


def block_compute_readiness(
    db: Session,
    run: PipelineRun,
    *,
    lease_token: str,
    summary: str,
) -> None:
    """Block a run before extraction when selected Databricks compute is unavailable."""

    _refresh_and_require_lease(db, run, lease_token)
    last_safe_stage = run.stage
    run.error_code = TransferErrorCode.COMPUTE_NOT_READY.value
    run.error_summary = redact_text(summary)[:500]
    run.retryable = False
    run.last_safe_stage = last_safe_stage
    run.data_impact = DataImpact.UNCHANGED.value
    run.reconciliation_required = False
    run.reconciliation_reviewed_at = None
    _set_status(run, PipelineRunStatus.BLOCKED.value, lease_token=lease_token)
    run.verification_json = json.dumps(
        _failure_facts(
            run,
            TransferErrorCode.COMPUTE_NOT_READY.value,
            DataImpact.UNCHANGED,
            reconciliation_required=False,
            last_safe_stage=last_safe_stage,
        ),
        separators=(",", ":"),
    )
    append_event(db, run, run.error_summary or summary, stage="compute_startup", level="warning")
    db.commit()


def heartbeat(db: Session, run: PipelineRun, *, lease_token: str, lease_seconds: int) -> None:
    _refresh_and_require_lease(db, run, lease_token)
    now = utcnow()
    run.heartbeat_at = now
    run.lease_expires_at = now + timedelta(seconds=lease_seconds)
    db.commit()


def renew_lease(db: Session, *, run_id: str, lease_token: str, lease_seconds: int) -> bool:
    """Renew a lease from a dedicated heartbeat session using a database CAS."""

    now = utcnow()
    result = db.execute(
        update(PipelineRun)
        .where(
            PipelineRun.id == run_id,
            PipelineRun.lease_token == lease_token,
            PipelineRun.status.in_(WORKER_OWNED_STATUSES),
            PipelineRun.lease_expires_at > now,
        )
        .values(
            heartbeat_at=now,
            lease_expires_at=now + timedelta(seconds=lease_seconds),
            updated_at=now,
        )
    )
    renewed = bool(getattr(result, "rowcount", 0))
    db.commit()
    return renewed


def transition(
    db: Session,
    run: PipelineRun,
    status: str,
    *,
    lease_token: str,
    message: str | None = None,
) -> None:
    _refresh_and_require_lease(db, run, lease_token)
    _transition(run, status, lease_token=lease_token)
    if message:
        append_event(db, run, message, stage=run.stage)
    db.commit()


def add_counters(
    db: Session,
    run: PipelineRun,
    *,
    lease_token: str,
    source_rows: int | None = None,
    source_bytes: int = 0,
    loaded_rows: int | None = None,
    loaded_bytes: int = 0,
) -> None:
    _refresh_and_require_lease(db, run, lease_token)
    if source_rows is not None:
        run.source_rows += source_rows
        run.source_rows_measured = True
    run.source_bytes += source_bytes
    if loaded_rows is not None:
        run.loaded_rows += loaded_rows
        run.loaded_rows_measured = True
    run.loaded_bytes += loaded_bytes
    db.commit()


def record_guardrail_review(
    db: Session,
    run: PipelineRun,
    *,
    lease_token: str,
    guardrail: dict[str, object],
) -> None:
    """Persist a whitelisted, value-free guardrail review for this run."""

    _refresh_and_require_lease(db, run, lease_token)
    safe_document = redact_mapping(guardrail)
    run.guardrail_json = json.dumps(safe_document, separators=(",", ":"))
    findings = safe_document.get("findings", []) if isinstance(safe_document, dict) else []
    finding_count = len(findings) if isinstance(findings, list) else 0
    append_event(
        db,
        run,
        f"Sensitive-data scan completed: {finding_count} {'finding' if finding_count == 1 else 'findings'} recorded.",
        stage="guardrails",
        level="warning" if finding_count else "info",
    )
    db.commit()


def _record_guardrail_terminal_outcome(
    run: PipelineRun,
    *,
    outcome: str,
    destination_outcome: str,
) -> None:
    """Replace an in-progress guardrail review with the run's terminal state."""

    try:
        document = json.loads(run.guardrail_json or "{}")
    except (TypeError, ValueError):
        return
    if not isinstance(document, dict):
        return
    findings = document.get("findings")
    review_outcome = document.get("outcome")
    if review_outcome not in {"pending", "clear"}:
        return
    scanned_rows = document.get("scanned_rows")
    has_selected_action = isinstance(findings, list) and any(
        isinstance(finding, dict) and finding.get("action") not in {None, "", "keep"}
        for finding in findings
    )
    transformed_rows = max(0, int(run.source_rows or 0))
    scanned_rows = max(0, scanned_rows) if isinstance(scanned_rows, int) else 0
    if not has_selected_action:
        execution_outcome = "not_applicable"
    elif transformed_rows == 0:
        execution_outcome = "not_started"
    elif scanned_rows and transformed_rows >= scanned_rows:
        execution_outcome = "completed"
    else:
        execution_outcome = "partial"
    if review_outcome == "pending":
        document["outcome"] = outcome
    document["execution_outcome"] = execution_outcome
    document["destination_outcome"] = destination_outcome
    run.guardrail_json = json.dumps(redact_mapping(document), separators=(",", ":"))


def block_run(
    db: Session,
    run: PipelineRun,
    *,
    lease_token: str,
    summary: str,
    guardrail: dict[str, object],
) -> None:
    """Stop a pre-write run on unresolved sensitivity findings."""

    _refresh_and_require_lease(db, run, lease_token)
    safe_document = redact_mapping(guardrail)
    run.guardrail_json = json.dumps(safe_document, separators=(",", ":"))
    run.error_code = TransferErrorCode.SENSITIVE_DATA_GUARDRAIL_BLOCKED.value
    run.error_summary = redact_text(summary)[:500]
    run.retryable = False
    run.last_safe_stage = "guardrails"
    run.data_impact = DataImpact.UNCHANGED.value
    run.reconciliation_required = False
    run.reconciliation_reviewed_at = None
    _transition(run, PipelineRunStatus.BLOCKED.value, lease_token=lease_token)
    run.verification_json = json.dumps(
        _failure_facts(
            run,
            TransferErrorCode.SENSITIVE_DATA_GUARDRAIL_BLOCKED.value,
            DataImpact.UNCHANGED,
            reconciliation_required=False,
            last_safe_stage="guardrails",
        ),
        separators=(",", ":"),
    )
    append_event(
        db,
        run,
        run.error_summary or summary,
        stage="guardrails",
        level="warning",
    )
    run_detail = _run_diagnostic_detail(run, stage="guardrails")
    record_event(
        db,
        "pipeline.run.blocked",
        target=db.get(User, run.user_id),
        outcome="blocked",
        detail=run_detail,
    )
    findings = safe_document.get("findings", []) if isinstance(safe_document, dict) else []
    finding_count = len(findings) if isinstance(findings, list) else 0
    log_event(
        log,
        "pipeline.run.blocked",
        outcome="blocked",
        level=logging.WARNING,
        reference_id=run.id,
        error_code=run.error_code,
        run_id=run.id,
        pipeline_id=run.pipeline_definition_id or "",
        user_id=run.user_id,
        attempt=run.attempt,
        operation="transfer",
        stage="guardrails",
        data_impact=run.data_impact,
        run_status=run.status,
        finding_count=finding_count,
        source_provider=run_detail["source_provider"],
        destination_provider=run_detail["destination_provider"],
    )
    db.commit()


def complete_run(
    db: Session,
    run: PipelineRun,
    *,
    lease_token: str,
    source_manifest: dict | None = None,
    destination_manifest: dict | None = None,
    verification: dict | None = None,
    guardrail: dict | None = None,
    completion_impact: DataImpact | None = None,
) -> None:
    _refresh_and_require_lease(db, run, lease_token)
    run.source_manifest_json = json.dumps(
        redact_mapping(source_manifest or {}), separators=(",", ":")
    )
    run.destination_manifest_json = json.dumps(
        redact_mapping(destination_manifest or {}), separators=(",", ":")
    )
    run.verification_json = json.dumps(redact_mapping(verification or {}), separators=(",", ":"))
    if guardrail is not None:
        run.guardrail_json = json.dumps(redact_mapping(guardrail), separators=(",", ":"))
    committed_rows = (destination_manifest or {}).get("rows")
    if type(committed_rows) is int:
        run.loaded_rows = committed_rows
    run.source_rows_measured = True
    run.loaded_rows_measured = True
    run.last_safe_stage = run.stage
    verification_level = str((verification or {}).get("verification_level", "")).casefold()
    if completion_impact is None:
        completion_impact = (
            DataImpact.VERIFIED if verification_level == "exact" else DataImpact.CHANGED
        )
    run.data_impact = completion_impact.value
    run.reconciliation_required = False
    run.reconciliation_reviewed_at = None
    _set_status(run, PipelineRunStatus.SUCCEEDED.value, lease_token=lease_token)
    append_event(db, run, "Transfer succeeded.", stage="verify")
    run_detail = _run_diagnostic_detail(run)
    record_event(
        db,
        "pipeline.run.completed",
        target=db.get(User, run.user_id),
        outcome="success",
        detail=run_detail,
    )
    log_event(
        log,
        "pipeline.run.completed",
        outcome="success",
        reference_id=run.id,
        run_id=run.id,
        pipeline_id=run.pipeline_definition_id or "unavailable",
        user_id=run.user_id,
        attempt=run.attempt,
        operation="transfer",
        stage=run.stage,
        provider=_run_provider_summary(run),
        duration_ms=_run_duration_ms(run),
        data_impact=completion_impact.value,
        run_status=run.status,
        queued_at=run_detail["queued_at"],
        started_at=run_detail["started_at"],
        finished_at=run_detail["finished_at"],
        source_provider=run_detail["source_provider"],
        destination_provider=run_detail["destination_provider"],
        source_rows=run.source_rows,
        source_bytes=run.source_bytes,
        loaded_rows=run.loaded_rows,
        loaded_bytes=run.loaded_bytes,
        destination_rows_before=run_detail["destination_rows_before"],
        destination_rows_after=run_detail["destination_rows_after"],
        destination_row_delta=run_detail["destination_row_delta"],
        verification_level=run_detail.get("verification_level", ""),
        last_safe_stage=run.last_safe_stage or "",
        reconciliation_required=run.reconciliation_required,
    )
    db.commit()


def fail_run(
    db: Session,
    run: PipelineRun,
    *,
    code: TransferErrorCode | str,
    summary: str,
    retryable: bool = False,
    needs_reconciliation: bool = False,
    data_impact: DataImpact | None = None,
    lease_token: str | None = None,
    provider_correlation_id: str = "",
    http_status: int | None = None,
    sqlstate: str = "",
    exception_type: str = "",
    verification_facts: dict | None = None,
) -> None:
    if lease_token:
        _refresh_and_require_lease(db, run, lease_token)
    code_value = str(code)
    failure_stage = run.stage
    if code_value == TransferErrorCode.PUBLISH_UNCERTAIN.value:
        data_impact = DataImpact.UNCERTAIN
    effective_needs_reconciliation = data_impact != DataImpact.ROLLED_BACK and (
        needs_reconciliation or _failure_requires_reconciliation(run, code_value)
    )
    resolved_impact = data_impact or _failure_data_impact(
        run, code_value, needs_reconciliation=effective_needs_reconciliation
    )
    _record_guardrail_terminal_outcome(
        run,
        outcome=("reconciliation_required" if effective_needs_reconciliation else "failed"),
        destination_outcome=(
            "reconciliation_required"
            if effective_needs_reconciliation
            else "rolled_back"
            if resolved_impact == DataImpact.ROLLED_BACK
            else "unchanged"
            if resolved_impact == DataImpact.UNCHANGED
            else "uncertain"
        ),
    )
    run.error_code = code_value
    run.error_summary = redact_text(summary)[:500]
    run.retryable = retryable and not effective_needs_reconciliation
    status = (
        PipelineRunStatus.FAILED_NEEDS_RECONCILIATION.value
        if effective_needs_reconciliation
        else PipelineRunStatus.FAILED.value
    )
    run.last_safe_stage = failure_stage
    run.data_impact = str(resolved_impact)
    run.reconciliation_required = effective_needs_reconciliation
    run.reconciliation_reviewed_at = None
    _set_status(run, status, lease_token=lease_token)
    failure_facts = _failure_facts(
        run,
        code_value,
        resolved_impact,
        reconciliation_required=effective_needs_reconciliation,
        last_safe_stage=failure_stage,
    )
    if verification_facts:
        failure_facts.update(redact_mapping(verification_facts))
    # Record typed protocol facts at the failure boundary, not from arbitrary
    # verification mappings or retrospective parsing of provider error messages.
    failure_facts["report_protocol"] = {
        "http_status": safe_http_status(http_status),
        "sqlstate": safe_sqlstate(sqlstate),
    }
    run.verification_json = json.dumps(failure_facts, separators=(",", ":"))
    append_event(
        db, run, run.error_summary or "The transfer failed.", stage=failure_stage, level="error"
    )
    run_detail = _run_diagnostic_detail(
        run,
        stage=failure_stage,
        provider_correlation_id=provider_correlation_id,
        http_status=http_status,
        sqlstate=sqlstate,
        exception_type=exception_type,
    )
    record_event(
        db,
        "pipeline.run.failed",
        target=db.get(User, run.user_id),
        outcome="failure",
        detail=run_detail,
    )
    log_event(
        log,
        "pipeline.run.failed",
        outcome="uncertain" if resolved_impact == DataImpact.UNCERTAIN else "failed",
        reference_id=run.id,
        error_code=code_value,
        run_id=run.id,
        pipeline_id=run.pipeline_definition_id or "",
        user_id=run.user_id,
        attempt=run.attempt,
        operation="transfer",
        stage=failure_stage,
        provider=_run_provider_summary(run),
        duration_ms=_run_duration_ms(run),
        retryable=run.retryable,
        data_impact=str(resolved_impact),
        cause=run.error_summary or "",
        run_status=run.status,
        queued_at=run_detail["queued_at"],
        started_at=run_detail["started_at"],
        finished_at=run_detail["finished_at"],
        source_provider=run_detail["source_provider"],
        destination_provider=run_detail["destination_provider"],
        source_rows=run.source_rows,
        source_bytes=run.source_bytes,
        loaded_rows=run.loaded_rows,
        loaded_bytes=run.loaded_bytes,
        destination_rows_before=run_detail["destination_rows_before"],
        destination_rows_after=run_detail["destination_rows_after"],
        destination_row_delta=run_detail["destination_row_delta"],
        verification_level=run_detail.get("verification_level", ""),
        last_safe_stage=run.last_safe_stage or "",
        reconciliation_required=run.reconciliation_required,
        provider_correlation_id=run_detail.get("provider_correlation_id", ""),
        http_status=run_detail.get("http_status"),
        sqlstate=run_detail.get("sqlstate", ""),
        exception_type=run_detail.get("exception_type", ""),
    )
    db.commit()


def cancel_claimed_run(
    db: Session,
    run: PipelineRun,
    *,
    lease_token: str,
    data_impact: DataImpact | None = None,
) -> None:
    _refresh_and_require_lease(db, run, lease_token)
    resolved_impact = data_impact or (
        DataImpact.UNCERTAIN if run.loaded_rows else DataImpact.UNCHANGED
    )
    failure_stage = run.stage
    reconciliation_required = resolved_impact == DataImpact.UNCERTAIN
    _record_guardrail_terminal_outcome(
        run,
        outcome="reconciliation_required" if reconciliation_required else "cancelled",
        destination_outcome=(
            "reconciliation_required"
            if reconciliation_required
            else "rolled_back"
            if resolved_impact == DataImpact.ROLLED_BACK
            else "unchanged"
        ),
    )
    terminal_status = (
        PipelineRunStatus.FAILED_NEEDS_RECONCILIATION.value
        if reconciliation_required
        else PipelineRunStatus.CANCELLED.value
    )
    run.last_safe_stage = failure_stage
    run.data_impact = str(resolved_impact)
    run.reconciliation_required = reconciliation_required
    run.reconciliation_reviewed_at = None
    run.error_code = TransferErrorCode.CANCELLED_BY_USER.value
    run.error_summary = "The transfer was cancelled."
    _set_status(run, terminal_status, lease_token=lease_token)
    run.verification_json = json.dumps(
        _failure_facts(
            run,
            TransferErrorCode.CANCELLED_BY_USER.value,
            resolved_impact,
            reconciliation_required=reconciliation_required,
            last_safe_stage=failure_stage,
        ),
        separators=(",", ":"),
    )
    append_event(
        db,
        run,
        "Run cancelled; inspect the destination before retrying."
        if reconciliation_required
        else "Run cancelled.",
        stage="reconcile" if reconciliation_required else "cancelled",
        level="error" if reconciliation_required else "info",
    )
    log_event(
        log,
        "pipeline.run.cancelled",
        outcome="uncertain" if reconciliation_required else "cancelled",
        reference_id=run.id,
        run_id=run.id,
        pipeline_id=run.pipeline_definition_id or "",
        user_id=run.user_id,
        attempt=run.attempt,
        operation="transfer",
        stage="reconcile" if reconciliation_required else "cancelled",
        provider=_run_provider_summary(run),
        duration_ms=_run_duration_ms(run),
        data_impact=str(resolved_impact),
        cause=run.error_summary or "",
    )
    db.commit()


_RECONCILIATION_CODES = frozenset(
    {
        TransferErrorCode.PARTIAL_WRITE.value,
        TransferErrorCode.PUBLISH_UNCERTAIN.value,
        TransferErrorCode.VERIFICATION_FAILED.value,
        TransferErrorCode.WORKER_LOST.value,
    }
)


def _failure_requires_reconciliation(run: PipelineRun, code: str) -> bool:
    if code in _RECONCILIATION_CODES:
        return True
    if code == TransferErrorCode.RUN_TIMEOUT.value:
        return bool(run.loaded_rows or run.stage in {"transfer", "verify"})
    if code == TransferErrorCode.INTERNAL_ERROR.value:
        return bool(run.loaded_rows or run.stage in {"transfer", "verify"})
    # A future connector or deployment may introduce a code this version does
    # not understand. Once the run has reached destination work, the absence
    # of a mapping is itself uncertainty and must not become a safe retry.
    try:
        TransferErrorCode(code)
    except ValueError:
        return bool(run.loaded_rows or run.stage in {"loading", "transfer", "verifying", "verify"})
    return False


def _failure_data_impact(run: PipelineRun, code: str, *, needs_reconciliation: bool) -> DataImpact:
    if needs_reconciliation:
        return DataImpact.UNCERTAIN
    if code == TransferErrorCode.CANCELLED_BY_USER.value:
        return DataImpact.UNCERTAIN if run.loaded_rows else DataImpact.UNCHANGED
    if code in {
        TransferErrorCode.DESTINATION_CONFLICT.value,
        TransferErrorCode.SCHEMA_DRIFT.value,
    }:
        return DataImpact.UNCHANGED
    return DataImpact.UNCHANGED


def _failure_facts(
    run: PipelineRun,
    code: str,
    data_impact: DataImpact,
    *,
    reconciliation_required: bool,
    last_safe_stage: str | None = None,
) -> dict[str, object]:
    try:
        existing = json.loads(run.verification_json or "{}")
    except (TypeError, ValueError):
        existing = {}
    facts = dict(existing) if isinstance(existing, dict) else {}
    facts.update(
        {
            "failure_code": code,
            "data_impact": str(data_impact),
            "reconciliation_required": reconciliation_required,
            "last_safe_stage": last_safe_stage or run.last_safe_stage or run.stage,
            "loaded_rows": int(run.loaded_rows or 0),
        }
    )
    return redact_mapping(facts)


def _run_requires_reconciliation_review(run: PipelineRun) -> bool:
    if run.status == PipelineRunStatus.FAILED_NEEDS_RECONCILIATION.value:
        return True
    if run.reconciliation_required:
        return True
    try:
        facts = json.loads(run.verification_json or "{}")
    except (TypeError, ValueError):
        return run.status in {
            PipelineRunStatus.FAILED.value,
            PipelineRunStatus.CANCELLED.value,
        }
    if not isinstance(facts, dict):
        return run.status in {
            PipelineRunStatus.FAILED.value,
            PipelineRunStatus.CANCELLED.value,
        }
    if str(getattr(run, "data_impact", "") or "").casefold() == DataImpact.UNCERTAIN.value:
        return True
    if str(facts.get("data_impact") or "").casefold() == DataImpact.UNCERTAIN.value:
        return True
    if facts.get("reconciliation_required"):
        return True
    if run.status in {PipelineRunStatus.FAILED.value, PipelineRunStatus.CANCELLED.value}:
        known_safety_keys = {"data_impact", "reconciliation_required", "last_safe_stage"}
        if not known_safety_keys.intersection(facts):
            return True
    return False


def _reconciliation_reviewed(run: PipelineRun) -> bool:
    if run.reconciliation_reviewed_at is not None:
        return True
    try:
        facts = json.loads(run.verification_json or "{}")
    except (TypeError, ValueError):
        facts = {}
    return bool(isinstance(facts, dict) and facts.get("reconciliation_reviewed_at"))


def snapshot_from_definition(pipeline: PipelineDefinition) -> DefinitionSnapshot:
    snapshot = DefinitionSnapshot.model_validate_json(
        json.dumps(
            {
                "version": pipeline.definition_version,
                "name": pipeline.name,
                "source_provider": pipeline.source_provider,
                "destination_provider": pipeline.destination_provider,
                "source": json.loads(pipeline.source_locator_json),
                "destination": json.loads(pipeline.destination_locator_json),
                "write_policy": json.loads(pipeline.write_policy_json),
                "source_upload_id": pipeline.source_upload_id,
                "guardrail_actions": json.loads(
                    getattr(pipeline, "guardrail_actions_json", "[]") or "[]"
                ),
            }
        )
    )
    policy = snapshot.write_policy
    if pipeline.diagnostic_suite_id is None and isinstance(
        policy, (PostgresAppendPolicy, PostgresReplacePolicy)
    ):
        snapshot.write_policy = policy.model_copy(
            update={"allow_create": pipeline.destination_create}
        )
    return snapshot


def bind_legacy_postgres_creation(
    snapshot: DefinitionSnapshot, pipeline: PipelineDefinition | None, *, queued_at: datetime
) -> None:
    """Recover creation intent for a queued snapshot written before it was recorded."""
    policy = snapshot.write_policy
    if not isinstance(policy, (PostgresAppendPolicy, PostgresReplacePolicy)):
        return
    if policy.allow_create is not None:
        return
    if isinstance(policy, PostgresReplacePolicy):
        allow_create = policy.schema_policy == "recreate"
    else:
        allow_create = bool(
            pipeline is not None
            and pipeline.destination_create
            and pipeline.updated_at <= queued_at
            and pipeline.destination_provider == "postgres"
            and pipeline.write_mode == "append"
            and parse_locator(json.loads(pipeline.destination_locator_json)) == snapshot.destination
        )
    snapshot.write_policy = policy.model_copy(update={"allow_create": allow_create})


def _require_lease(run: PipelineRun, lease_token: str) -> None:
    _STATE_MACHINE.require_lease(run, lease_token)


def _refresh_and_require_lease(db: Session, run: PipelineRun, lease_token: str) -> None:
    """Validate ownership against current database state, not the identity map."""

    db.refresh(run)
    _require_lease(run, lease_token)
    if run.lease_expires_at is not None and run.lease_expires_at <= utcnow():
        raise RunConflictError("This worker's run lease has expired.")


def _transition(run: PipelineRun, status: str, *, lease_token: str | None) -> None:
    _STATE_MACHINE.transition(run, status, lease_token=lease_token)


def _set_status(run: PipelineRun, status: str, *, lease_token: str | None) -> None:
    _STATE_MACHINE.set_status(run, status, lease_token=lease_token)


def janitor(db: Session, settings) -> dict[str, int]:
    """Purge expired run events, terminal runs, catalog cache, and spool files."""
    now = utcnow()
    event_cutoff = now - timedelta(days=settings.pipeline_event_retention_days)
    run_cutoff = now - timedelta(days=settings.pipeline_run_retention_days)
    events_deleted = 0
    protected_publication_run_ids = set(
        db.scalars(
            select(DatabricksPublication.run_id).where(
                or_(
                    DatabricksPublication.state.not_in(("complete", "unchanged", "released")),
                    DatabricksPublication.active_target_key.is_not(None),
                )
            )
        ).all()
    )
    from app.models import LiveDiagnosticChild

    protected_diagnostic_run_ids = {
        run_id
        for run_id in db.scalars(
            select(LiveDiagnosticChild.pipeline_run_id).where(
                LiveDiagnosticChild.pipeline_run_id.is_not(None)
            )
        ).all()
        if run_id is not None
    }
    protected_event_run_ids = {
        run.id
        for run in db.scalars(
            select(PipelineRun).where(PipelineRun.status.in_(TERMINAL_STATUSES))
        ).all()
        if _run_requires_reconciliation_review(run) and not _reconciliation_reviewed(run)
    }
    protected_event_run_ids.update(protected_publication_run_ids)
    protected_event_run_ids.update(protected_diagnostic_run_ids)
    for event in db.scalars(
        select(PipelineRunEvent).where(PipelineRunEvent.occurred_at < event_cutoff)
    ).all():
        if event.run_id in protected_event_run_ids:
            continue
        db.delete(event)
        events_deleted += 1
    runs_deleted = 0
    for run in db.scalars(
        select(PipelineRun).where(
            PipelineRun.status.in_(TERMINAL_STATUSES),
            PipelineRun.finished_at.is_not(None),
            PipelineRun.finished_at < run_cutoff,
        )
    ).all():
        # Keep diagnostic child evidence for the suite support window. Diagnostic
        # retention deletes the owning child link after its obligations resolve.
        if run.id in protected_diagnostic_run_ids:
            continue
        # Deleting a run cascades to its publication record. Keep both while
        # provider reconciliation or staging cleanup still has work to do.
        if run.id in protected_publication_run_ids:
            continue
        if _run_requires_reconciliation_review(run) and not _reconciliation_reviewed(run):
            continue
        db.delete(run)
        runs_deleted += 1
    from app.models import PipelineCatalogCache

    cache_deleted = 0
    for row in db.scalars(
        select(PipelineCatalogCache).where(PipelineCatalogCache.expires_at < now)
    ).all():
        db.delete(row)
        cache_deleted += 1
    db.commit()
    spool_deleted = 0
    spool_root = Path(settings.pipeline_spool_root) if settings.pipeline_spool_root else None
    if spool_root and spool_root.is_dir():
        spool_cutoff = event_cutoff.replace(tzinfo=UTC).timestamp()
        for path in spool_root.iterdir():
            match = _FOUNDRY_SPOOL_NAME.fullmatch(path.name)
            if match is None:
                continue
            try:
                entry = path.lstat()
            except FileNotFoundError:
                continue
            except OSError as exc:
                log.warning(
                    "Could not inspect spool artifact %s (%s)", path.name, type(exc).__name__
                )
                continue
            is_chunk_directory = match["suffix"] == ".chunks"
            expected_type = stat.S_ISDIR if is_chunk_directory else stat.S_ISREG
            if not expected_type(entry.st_mode) or entry.st_mtime >= spool_cutoff:
                continue
            active = db.scalar(
                select(PipelineRun.id).where(
                    PipelineRun.id == match["run_id"],
                    PipelineRun.status.in_(ACTIVE_STATUSES),
                )
            )
            if active is not None:
                continue
            try:
                if is_chunk_directory:
                    shutil.rmtree(path)
                else:
                    path.unlink()
            except FileNotFoundError:
                continue
            except OSError as exc:
                log.warning(
                    "Could not remove spool artifact %s (%s)", path.name, type(exc).__name__
                )
                continue
            spool_deleted += 1
    return {
        "events": events_deleted,
        "runs": runs_deleted,
        "catalog_cache": cache_deleted,
        "spool_files": spool_deleted,
    }
