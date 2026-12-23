"""Settle a terminal smoke child without replaying its already published write."""

from __future__ import annotations

import json
from collections.abc import Callable

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.application.ports import RequestMetadata
from app.config import Settings
from app.connectors.errors import ConnectorError
from app.connectors.registry import destination_writer_for
from app.db_compat import execute_dml
from app.domain.locators import PostgresTableLocator, parse_snapshot
from app.models import (
    LiveDiagnosticChild,
    LiveDiagnosticResource,
    LiveDiagnosticRun,
    PipelineDefinition,
    PipelineRun,
    User,
    utcnow,
)
from app.services.diagnostic_guards import DiagnosticCleanupUnavailable, SmokeSettlementLeaseLost
from app.services.diagnostic_reports import safe_http_status, safe_sqlstate
from app.services.diagnostic_scratch import (
    cleanup_tracked_resource,
    require_current_preview,
    validate_preview_credentials,
)
from app.services.diagnostic_smoke_fixture import (
    CHECK,
    EXPECTED,
    READBACK_REASONS,
    SUITE,
    definition_id,
    manifest_matches,
    readback_state,
)
from app.services.secrets import decrypt_user_credentials_for_run_with_revision


def _facts(run: PipelineRun) -> dict:
    try:
        facts = json.loads(run.verification_json or "{}")
        return facts if isinstance(facts, dict) else {}
    except (TypeError, ValueError):
        return {}


def _persist_facts(
    db: Session, run: PipelineRun, update: dict, guard: Callable[[bool], None]
) -> dict:
    guard(True)
    db.refresh(run)
    facts = _facts(run)
    facts.update(update)
    facts["diagnostic_expected_rows"] = len(EXPECTED)
    facts["diagnostic_readback_verified"] = facts.get("diagnostic_readback_state") == "verified"
    if facts.get("diagnostic_readback_state") == "verified" and readback_state(facts) != "verified":
        facts["diagnostic_readback_state"] = "incomplete"
        facts["diagnostic_readback_verified"] = False
        facts["diagnostic_readback_reason"] = "readback_evidence_inconsistent"
    run.verification_json = json.dumps(facts, separators=(",", ":"))
    db.commit()
    return facts


def settle_smoke(
    db: Session,
    suite: LiveDiagnosticRun,
    child: LiveDiagnosticChild,
    run: PipelineRun,
    settings: Settings,
    *,
    settlement_token: str,
) -> tuple[str, str, str, dict[str, str]]:
    """Read and cleanup only the published preview target, using durable phase evidence."""
    suite_id = suite.id

    def guard(lock: bool) -> None:
        conditions = (
            LiveDiagnosticRun.id == suite_id,
            LiveDiagnosticRun.status == "waiting_child",
            LiveDiagnosticRun.active_slot == "deployment",
            LiveDiagnosticRun.worker_token == settlement_token,
            LiveDiagnosticRun.lease_expires_at > utcnow(),
        )
        if lock:
            # A conditional UPDATE takes a write/row lock on both SQLite and
            # PostgreSQL, fencing the subsequent phase writes in this transaction.
            result = execute_dml(
                db,
                update(LiveDiagnosticRun).where(*conditions).values(worker_token=settlement_token),
            )
            valid = result.rowcount == 1
        else:
            valid = db.scalar(select(LiveDiagnosticRun.id).where(*conditions)) is not None
        if not valid:
            raise SmokeSettlementLeaseLost("The diagnostic settlement lease was lost.")

    guard(False)
    resource = db.scalar(
        select(LiveDiagnosticResource)
        .where(
            LiveDiagnosticResource.run_id == suite.id,
            LiveDiagnosticResource.check_key == child.check_key,
            LiveDiagnosticResource.preview_id == child.preview_id,
        )
        .with_for_update()
    )
    definition = (
        db.get(PipelineDefinition, child.pipeline_definition_id)
        if child.pipeline_definition_id
        else None
    )
    if (
        suite.suite_version != SUITE
        or child.check_key != CHECK
        or child.user_id != suite.user_id
        or child.run_id != suite.id
        or run.user_id != suite.user_id
        or run.idempotency_token != child.idempotency_token
        or run.pipeline_definition_id != child.pipeline_definition_id
        or child.pipeline_run_id not in {None, run.id}
        or definition is None
        or definition.id != definition_id(suite.id)
        or definition.diagnostic_suite_id != suite.id
        or definition.diagnostic_check_key != CHECK
        or definition.user_id != suite.user_id
    ):
        if resource is not None:
            guard(True)
            resource.state = "reconciliation_required"
            resource.cleanup_status = "needs_reconciliation"
            db.commit()
        return (
            "uncertain",
            "failed",
            "transfer_reconciliation_required",
            {"verification": "unverified"},
        )
    details = {
        "pipeline_run_id": run.id,
        "pipeline_status": run.status,
        "destination_impact": run.data_impact or "unknown",
        "verification": "unverified",
    }
    if run.status != "succeeded":
        if resource is not None and resource.state in {"planned", "creating"}:
            guard(True)
            uncertain = run.reconciliation_required or run.data_impact not in {
                "unchanged",
                "rolled_back",
                "not_applicable",
                None,
            }
            resource.state = "uncertain" if uncertain else "failed"
            resource.cleanup_status = "needs_reconciliation" if uncertain else "not_started"
            db.commit()
        _persist_facts(db, run, {"diagnostic_readback_state": "not_attempted"}, guard)
        if run.status == "cancelled":
            return "cancelled", "skipped", "transfer_cancelled", details
        if run.reconciliation_required or (resource is not None and resource.state == "uncertain"):
            return "uncertain", "failed", "transfer_reconciliation_required", details
        return (
            "failed",
            "blocked" if run.status == "blocked" else "failed",
            "transfer_blocked" if run.status == "blocked" else "transfer_failed",
            details,
        )

    facts = _facts(run)
    state = readback_state(facts)
    if facts.get("diagnostic_readback_state") == "verified" and state != "verified":
        facts = _persist_facts(
            db,
            run,
            {
                "diagnostic_readback_state": "incomplete",
                "diagnostic_readback_reason": "readback_evidence_inconsistent",
            },
            guard,
        )
        state = "incomplete"
    try:
        if resource is None or child.preview_id is None:
            raise ValueError("The smoke resource evidence is unavailable.")
        preview = require_current_preview(
            db,
            preview_id=child.preview_id,
            user_id=suite.user_id,
            settings=settings,
            allow_expired_linked_run=True,
        )
        bindings = json.loads(preview.bindings_json)
        if (
            suite.mode != ("demo" if settings.is_demo_mode else "live")
            or preview.accepted_suite_id != suite.id
            or suite.approval_digest != preview.approval_digest
            or suite.credential_bindings_json != preview.bindings_json
            or resource.approval_digest != preview.approval_digest
            or resource.resource_identity != preview.resource_identity
            or not manifest_matches(bindings)
        ):
            raise ValueError("The smoke binding changed.")
        snapshot = parse_snapshot(run.definition_snapshot_json)
        if not isinstance(
            snapshot.destination, PostgresTableLocator
        ) or snapshot.destination != PostgresTableLocator.model_validate_json(
            preview.target_locator_json
        ):
            raise ValueError("The smoke destination changed.")
        user = db.get(User, suite.user_id)
        if user is None:
            raise ValueError("The smoke owner is unavailable.")
        guard(False)
        creds, secret_id, revision = decrypt_user_credentials_for_run_with_revision(
            db,
            settings,
            user=user,
            provider="postgres",
            request=RequestMetadata(reference_id=suite.id),
            purpose="diagnostic_smoke_readback",
        )
        if (secret_id, revision.isoformat()) != (
            bindings["destination_secret_id"],
            bindings["destination_revision"],
        ):
            raise ValueError("The smoke credential revision changed.")
        validate_preview_credentials(preview, destination_credentials=creds)
        writer = destination_writer_for("postgres")
        identify = getattr(writer, "identify_diagnostic_target", None)
        readback = getattr(writer, "read_smoke_fixture", None)
        if not callable(identify) or not callable(readback):
            raise ValueError("The diagnostic readback is unavailable.")
        manifest = json.loads(run.destination_manifest_json or "{}")
        identity = manifest.get("remote_id")
        if not isinstance(identity, str) or not identity:
            raise ValueError("The publication identity is unavailable.")
        if resource.state == "planned":
            raise ValueError("A successful smoke publication has no creating resource record.")
        if resource.state == "creating":
            guard(False)
            if identify(creds, snapshot.destination) != identity:
                raise ValueError("The published scratch identity changed.")
            if state not in {"verified", "mismatch", "incomplete"}:
                try:
                    db.refresh(suite)
                    require_current_preview(
                        db,
                        preview_id=preview.id,
                        user_id=suite.user_id,
                        settings=settings,
                        allow_expired_linked_run=True,
                    )
                    if suite.cancel_requested_at is not None or (
                        suite.deadline_at is not None and suite.deadline_at <= utcnow()
                    ):
                        result = {
                            "diagnostic_readback_state": "incomplete",
                            "diagnostic_readback_reason": "diagnostic_deadline_expired"
                            if suite.deadline_at is not None and suite.deadline_at <= utcnow()
                            else "diagnostic_cancelled",
                        }
                    else:
                        guard(False)
                        result = readback(
                            creds,
                            snapshot.destination,
                            expected_identity=identity,
                            max_rows=bindings["limits"]["rows"],
                            max_bytes=min(
                                bindings["limits"]["bytes"], settings.pipeline_max_source_bytes
                            ),
                        )
                    if not isinstance(result, dict) or result.get(
                        "diagnostic_readback_state"
                    ) not in {
                        "verified",
                        "mismatch",
                        "incomplete",
                    }:
                        raise ValueError("Invalid readback evidence.")
                    safe_result = {"diagnostic_readback_state": result["diagnostic_readback_state"]}
                    if result.get("diagnostic_readback_reason") in READBACK_REASONS | {
                        "diagnostic_cancelled",
                        "diagnostic_deadline_expired",
                    }:
                        safe_result["diagnostic_readback_reason"] = result[
                            "diagnostic_readback_reason"
                        ]
                    for key in (
                        "diagnostic_schema_match",
                        "diagnostic_values_match",
                        "diagnostic_row_overflow",
                    ):
                        if type(result.get(key)) is bool:
                            safe_result[key] = result[key]
                    measured = result.get("destination_rows_after")
                    if type(measured) is int and 0 <= measured <= len(EXPECTED):
                        safe_result["diagnostic_observed_rows"] = measured
                    if safe_result["diagnostic_readback_state"] == "verified" and not (
                        safe_result.get("diagnostic_schema_match") is True
                        and safe_result.get("diagnostic_values_match") is True
                        and safe_result.get("diagnostic_observed_rows") == len(EXPECTED)
                    ):
                        safe_result["diagnostic_readback_state"] = "incomplete"
                        safe_result["diagnostic_readback_reason"] = "readback_evidence_inconsistent"
                    result = safe_result
                except ConnectorError as exc:
                    result = {
                        "diagnostic_readback_state": "incomplete",
                        "diagnostic_readback_reason": exc.code.value,
                        "report_protocol": {
                            "http_status": safe_http_status(exc.http_status),
                            "sqlstate": safe_sqlstate(exc.sqlstate),
                        },
                    }
                # Diagnostic readback remains independent of normal pipeline counter evidence.
                facts = _persist_facts(db, run, result, guard)
                state = facts["diagnostic_readback_state"]
            # Persist confirmed creation only after durable readback evidence.
            guard(True)
            resource = db.scalar(
                select(LiveDiagnosticResource)
                .where(LiveDiagnosticResource.id == resource.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if resource is None:
                raise ValueError("The smoke resource evidence disappeared.")
            if resource.state in {"planned", "creating"}:
                resource.remote_identity = identity
                resource.state = (
                    "cleanup_due" if bindings["cleanup"] == "automatic" else "manual_cleanup"
                )
                resource.cleanup_status = (
                    "pending" if bindings["cleanup"] == "automatic" else "manual_action"
                )
                db.commit()
        if resource.state in {"created", "cleanup_due", "cleaning"}:
            if facts.get("diagnostic_readback_state") not in {"verified", "mismatch", "incomplete"}:
                facts = _persist_facts(db, run, {"diagnostic_readback_state": "incomplete"}, guard)
            resource = cleanup_tracked_resource(
                db,
                resource_id=resource.id,
                user_id=suite.user_id,
                settings=settings,
                destination_credentials=creds,
                destination_secret_id=secret_id,
                destination_revision=revision.isoformat(),
                expected_approval_digest=preview.approval_digest,
                settlement_guard=guard,
            )
    except (DiagnosticCleanupUnavailable, SmokeSettlementLeaseLost):
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        guard(False)
        run = db.get(PipelineRun, run.id) or run
        facts = _facts(run)
        if facts.get("diagnostic_readback_state") not in {"verified", "mismatch", "incomplete"}:
            failure_update: dict[str, object] = {
                "diagnostic_readback_state": "incomplete",
                "diagnostic_readback_reason": "transfer_fixture_or_preview_invalid",
            }
            if isinstance(exc, ConnectorError):
                failure_update["diagnostic_readback_reason"] = exc.code.value
                failure_update["report_protocol"] = {
                    "http_status": safe_http_status(exc.http_status),
                    "sqlstate": safe_sqlstate(exc.sqlstate),
                }
            facts = _persist_facts(db, run, failure_update, guard)
        if resource is not None:
            resource = db.get(LiveDiagnosticResource, resource.id)
            if resource is not None and resource.state not in {
                "removed",
                "resolved",
                "manual_cleanup",
                "failed",
            }:
                guard(True)
                resource.state = "reconciliation_required"
                resource.cleanup_status = "needs_reconciliation"
                db.commit()
    guard(False)
    state = readback_state(facts)
    details["verification"] = "verified" if state == "verified" else "unverified"
    details["readback_state"] = str(state)
    if resource is None or resource.state not in {"removed", "resolved", "manual_cleanup"}:
        return "uncertain", "failed", "transfer_cleanup_failed", details
    if state == "mismatch":
        return "failed", "failed", "transfer_verification_mismatch", details
    if state != "verified":
        return "succeeded", "blocked", "transfer_verification_incomplete", details
    if resource.state == "manual_cleanup":
        return "succeeded", "blocked", "transfer_cleanup_manual", details
    return "succeeded", "succeeded", "transfer_verified", details
