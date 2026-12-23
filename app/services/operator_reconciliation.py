"""Find and record reconciliation reviews from the deployment operator CLI."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.connectors.locators import FoundryUploadLocator, PostgresTableLocator, parse_locator
from app.models import (
    LiveDiagnosticChild,
    LiveDiagnosticResource,
    LiveDiagnosticRun,
    PipelineRun,
    PipelineRunStatus,
)
from app.services.audit import record_event
from app.services.diagnostic_scratch import ACTIVE_RESOURCE_STATES
from app.services.live_diagnostics import ACTIVE_DIAGNOSTIC_STATUSES
from app.services.pipeline_runs import mark_reconciliation_reviewed, reconciliation_review_pending

OPERATOR_RECONCILIATION_PROVIDERS = ("postgres", "mss", "mcscop")
_REVIEWABLE_STATUSES = (
    PipelineRunStatus.FAILED.value,
    PipelineRunStatus.CANCELLED.value,
    PipelineRunStatus.FAILED_NEEDS_RECONCILIATION.value,
)


@dataclass(frozen=True)
class _DiagnosticContext:
    suite_id: str | None = None
    suite_status: str | None = None
    check_key: str | None = None


def _diagnostic_context(db: Session, run: PipelineRun) -> _DiagnosticContext | None:
    # The child link survives definition deletion. Use the definition for a
    # dispatch whose child has not yet linked its run.
    linked = db.execute(
        select(LiveDiagnosticRun.id, LiveDiagnosticRun.status, LiveDiagnosticChild.check_key)
        .join(LiveDiagnosticChild, LiveDiagnosticChild.run_id == LiveDiagnosticRun.id)
        .where(LiveDiagnosticChild.pipeline_run_id == run.id)
    ).first()
    if linked is not None:
        return _DiagnosticContext(linked.id, linked.status, linked.check_key)
    if run.pipeline is not None and run.pipeline.diagnostic_suite_id is not None:
        suite_id = run.pipeline.diagnostic_suite_id
        suite_status = db.scalar(
            select(LiveDiagnosticRun.status).where(LiveDiagnosticRun.id == suite_id)
        )
        return _DiagnosticContext(suite_id, suite_status, run.pipeline.diagnostic_check_key)
    # The durable origin remains after the suite and child history are pruned.
    return _DiagnosticContext() if run.is_diagnostic else None


def _diagnostic_details(
    db: Session, diagnostic: _DiagnosticContext | None
) -> dict[str, Any] | None:
    if diagnostic is None:
        return None
    cleanup_holds = []
    if diagnostic.suite_id is not None:
        statement = select(
            LiveDiagnosticResource.id,
            LiveDiagnosticResource.check_key,
            LiveDiagnosticResource.state,
            LiveDiagnosticResource.cleanup_status,
        ).where(
            LiveDiagnosticResource.run_id == diagnostic.suite_id,
            LiveDiagnosticResource.state.in_(ACTIVE_RESOURCE_STATES),
        )
        if diagnostic.check_key is not None:
            statement = statement.where(
                LiveDiagnosticResource.check_key == diagnostic.check_key.removesuffix(".seed")
            )
        cleanup_holds = [
            dict(row)
            for row in db.execute(statement.order_by(LiveDiagnosticResource.id)).mappings()
        ]
    return {
        "suite_id": diagnostic.suite_id,
        "suite_status": diagnostic.suite_status,
        "check_key": diagnostic.check_key,
        "cleanup_holds": cleanup_holds,
    }


def _destination(
    run: PipelineRun,
) -> tuple[str, PostgresTableLocator | FoundryUploadLocator] | None:
    try:
        snapshot = json.loads(run.definition_snapshot_json)
        if not isinstance(snapshot, dict):
            return None
        provider = snapshot.get("destination_provider")
        if provider not in OPERATOR_RECONCILIATION_PROVIDERS:
            return None
        locator = parse_locator(snapshot.get("destination"))
    except (TypeError, ValueError):
        return None
    if provider == "postgres" and isinstance(locator, PostgresTableLocator):
        return provider, locator
    if provider in ("mss", "mcscop") and isinstance(locator, FoundryUploadLocator):
        return provider, locator
    return None


def list_operator_reconciliations(
    db: Session, *, provider: str | None = None, run_id: str | None = None
) -> list[dict[str, Any]]:
    """List outstanding reviews, or look up a reviewed run with cleanup pending."""

    statement = select(PipelineRun).where(
        PipelineRun.status.in_(_REVIEWABLE_STATUSES),
        or_(
            PipelineRun.status == PipelineRunStatus.FAILED_NEEDS_RECONCILIATION.value,
            PipelineRun.pipeline_definition_id.is_not(None),
        ),
    )
    if run_id is None:
        statement = statement.where(PipelineRun.reconciliation_reviewed_at.is_(None))
    else:
        statement = statement.where(PipelineRun.id == run_id)
    matches = []
    for run in db.scalars(
        statement.order_by(PipelineRun.finished_at.desc(), PipelineRun.id).execution_options(
            yield_per=100
        )
    ):
        destination = _destination(run)
        if destination is None:
            continue
        destination_provider, locator = destination
        if provider is not None and provider != destination_provider:
            continue
        review_pending = reconciliation_review_pending(run)
        if run_id is None and not review_pending:
            continue
        diagnostic = _diagnostic_details(db, _diagnostic_context(db, run))
        if not review_pending and (diagnostic is None or not diagnostic["cleanup_holds"]):
            continue
        matches.append(
            {
                "run_id": run.id,
                "owner_id": run.user_id,
                "pipeline_id": run.pipeline_definition_id,
                "provider": destination_provider,
                "destination": locator.model_dump(mode="json", by_alias=True),
                "destination_connection_identity": run.destination_connection_identity,
                "finished_at": (
                    run.finished_at.replace(tzinfo=UTC).isoformat() if run.finished_at else None
                ),
                "status": run.status,
                "source_rows": run.source_rows if run.source_rows_measured else None,
                "loaded_rows": run.loaded_rows if run.loaded_rows_measured else None,
                "error_code": run.error_code,
                "review_pending": review_pending,
                "diagnostic": diagnostic,
            }
        )
    return matches


def record_operator_reconciliation(
    db: Session, *, run_id: str, operator_uid: int, operator_account: str | None
) -> bool:
    """Record an operator's destination inspection and its audit event atomically."""

    run = db.get(PipelineRun, run_id)
    if run is None or (destination := _destination(run)) is None:
        raise LookupError("No PostgreSQL or Foundry run matches that ID.")
    if run.status not in _REVIEWABLE_STATUSES:
        raise ValueError("Only a failed or cancelled run can be reconciled.")
    if not reconciliation_review_pending(run):
        return False
    diagnostic = _diagnostic_context(db, run)
    if diagnostic is not None and diagnostic.suite_status in ACTIVE_DIAGNOSTIC_STATUSES:
        raise ValueError("Wait until the diagnostic suite finishes before recording this review.")
    if not mark_reconciliation_reviewed(db, run):
        return False
    provider, _ = destination
    record_event(
        db,
        "pipeline.run.reconciliation_reviewed",
        target=run.user,
        detail={
            "run_id": run.id,
            "provider": provider,
            "source": "operator_command",
            "destination_checked": True,
            "operator_uid": operator_uid,
            "operator_account": operator_account,
            **(
                {
                    "diagnostic_run": True,
                    "diagnostic_suite_id": diagnostic.suite_id,
                    "diagnostic_check_key": diagnostic.check_key,
                }
                if diagnostic is not None
                else {}
            ),
        },
    )
    db.commit()
    return True
