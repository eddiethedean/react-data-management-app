"""Find and record reconciliation reviews from the deployment operator CLI."""

from __future__ import annotations

import json
from datetime import UTC
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.connectors.locators import FoundryUploadLocator, PostgresTableLocator, parse_locator
from app.models import LiveDiagnosticChild, PipelineDefinition, PipelineRun, PipelineRunStatus
from app.services.audit import record_event
from app.services.pipeline_runs import mark_reconciliation_reviewed, reconciliation_review_pending

OPERATOR_RECONCILIATION_PROVIDERS = ("postgres", "mss", "mcscop")
_REVIEWABLE_STATUSES = (
    PipelineRunStatus.FAILED.value,
    PipelineRunStatus.CANCELLED.value,
    PipelineRunStatus.FAILED_NEEDS_RECONCILIATION.value,
)


def _ordinary_runs():
    return select(PipelineRun).where(
        PipelineRun.is_diagnostic.is_(False),
        ~select(LiveDiagnosticChild.id)
        .where(LiveDiagnosticChild.pipeline_run_id == PipelineRun.id)
        .exists(),
        ~select(PipelineDefinition.id)
        .where(
            PipelineDefinition.id == PipelineRun.pipeline_definition_id,
            PipelineDefinition.diagnostic_suite_id.is_not(None),
        )
        .exists(),
    )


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
    """List outstanding reviews independently of the owner or saved pipeline."""

    statement = _ordinary_runs().where(
        PipelineRun.status.in_(_REVIEWABLE_STATUSES),
        PipelineRun.reconciliation_reviewed_at.is_(None),
        or_(
            PipelineRun.status == PipelineRunStatus.FAILED_NEEDS_RECONCILIATION.value,
            PipelineRun.pipeline_definition_id.is_not(None),
        ),
    )
    if run_id is not None:
        statement = statement.where(PipelineRun.id == run_id)
    matches = []
    for run in db.scalars(
        statement.order_by(PipelineRun.finished_at.desc(), PipelineRun.id).execution_options(
            yield_per=100
        )
    ):
        destination = _destination(run)
        if destination is None or not reconciliation_review_pending(run):
            continue
        destination_provider, locator = destination
        if provider is not None and provider != destination_provider:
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
            }
        )
    return matches


def record_operator_reconciliation(
    db: Session, *, run_id: str, operator_uid: int, operator_account: str | None
) -> bool:
    """Record an operator's destination inspection and its audit event atomically."""

    run = db.scalar(_ordinary_runs().where(PipelineRun.id == run_id))
    if run is None or (destination := _destination(run)) is None:
        raise LookupError("No ordinary PostgreSQL or Foundry run matches that ID.")
    if run.status not in _REVIEWABLE_STATUSES:
        raise ValueError("Only a failed or cancelled run can be reconciled.")
    if not reconciliation_review_pending(run) or not mark_reconciliation_reviewed(db, run):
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
        },
    )
    db.commit()
    return True
