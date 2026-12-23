"""Sequential matrix dispatch, worker authorization, and fenced phase settlement."""

from __future__ import annotations

import json
from datetime import datetime
from typing import cast

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.application.ports import RequestMetadata
from app.config import Settings
from app.connectors.errors import ConnectorError, TransferErrorCode
from app.connectors.registry import (
    connection_tester_for,
    destination_writer_for,
    object_schema_inspector_for,
    source_reader_for,
)
from app.db_compat import execute_dml
from app.domain.locators import (
    CsvUploadLocator,
    DatabricksTableLocator,
    FoundryDatasetFilesLocator,
    FoundryUploadLocator,
    parse_snapshot,
)
from app.models import (
    LiveDiagnosticChild,
    LiveDiagnosticPreview,
    LiveDiagnosticResource,
    LiveDiagnosticRun,
    PipelineDefinition,
    PipelineRun,
    User,
    utcnow,
)
from app.services.diagnostic_guards import DiagnosticCleanupUnavailable, SmokeSettlementLeaseLost
from app.services.diagnostic_matrix import materialize_phase, preview_for_phase, validate_phase
from app.services.diagnostic_matrix_catalog import PREFIX, SUITE, scenario_for_check
from app.services.diagnostic_matrix_verification import MatrixFence, read_fixture
from app.services.diagnostic_scratch import (
    _preflight_ready,
    _read_only_target_preflight,
    cleanup_tracked_resource,
    scratch_approvals,
    validate_preview_credentials,
)
from app.services.secrets import decrypt_user_credentials_for_run_with_revision


def _resource(db: Session, suite: LiveDiagnosticRun, case_key: str, preview_id: str):
    return db.scalar(
        select(LiveDiagnosticResource)
        .where(
            LiveDiagnosticResource.run_id == suite.id,
            LiveDiagnosticResource.check_key == case_key,
            LiveDiagnosticResource.preview_id == preview_id,
            LiveDiagnosticResource.resource_kind == "pipeline_destination",
        )
        .execution_options(populate_existing=True)
    )


def _bindings_credentials(
    db: Session,
    settings: Settings,
    user: User,
    run: LiveDiagnosticRun,
    preview: LiveDiagnosticPreview,
    provider: str,
) -> dict[str, str]:
    bindings = json.loads(preview.bindings_json)
    slot = "destination" if provider == preview.provider else "source"
    if provider not in {bindings["source_provider"], bindings["destination_provider"]}:
        raise ValueError("The provider is not bound to this case.")
    credentials, secret_id, revision = decrypt_user_credentials_for_run_with_revision(
        db,
        settings,
        user=user,
        provider=provider,
        request=RequestMetadata(reference_id=run.id),
        purpose="diagnostic_matrix",
    )
    if (
        secret_id != bindings[f"{slot}_secret_id"]
        or revision.isoformat() != bindings[f"{slot}_revision"]
    ):
        raise ValueError("The saved matrix connection changed.")
    if slot == "destination":
        validate_preview_credentials(preview, destination_credentials=credentials)
    else:
        from app.services.diagnostic_scratch import endpoint_fingerprint

        if endpoint_fingerprint(provider, credentials) != bindings["source_endpoint_fingerprint"]:
            raise ValueError("The approved matrix source connection changed.")
    _scope_credentials(provider, credentials, bindings["limits"])
    if provider in {"mss", "mcscop"}:
        locator = (
            bindings["target_locator"] if slot == "destination" else bindings["source_locator"]
        )
        credentials["dataset_rid"] = locator["dataset_rid"]
        credentials["branch"] = locator["branch"]
    return credentials


def _scope_credentials(provider: str, credentials: dict[str, str], limits: dict[str, int]) -> None:
    if provider in {"mss", "mcscop"}:
        credentials["_diagnostic_exact_branch"] = "true"
        credentials["_diagnostic_max_bytes"] = str(limits["bytes"])
    elif provider == "databricks":
        # Only the suite supervisor may request a start, after explicit consent.
        credentials["startup_policy"] = "manual"


def _ensure_sql_catalog(
    db: Session,
    run: LiveDiagnosticRun,
    user: User,
    settings: Settings,
    preview: LiveDiagnosticPreview,
    check: str,
    identity: tuple[str, datetime],
) -> bool:
    from app.connectors.registry import catalog_browser_for
    from app.services.live_diagnostics import (
        _diagnostic_check,
        _diagnostic_databricks_io,
        _diagnostic_wait,
        _record_check,
        _require_diagnostic_wait_authorized,
        _startup_deadline,
    )

    previous = _diagnostic_check(run, "databricks.catalog")
    if previous.get("status") == "passed":
        return True
    if previous.get("status") in {"blocked", "failed"}:
        return False
    compute = _diagnostic_check(run, "databricks.compute")
    details = compute.get("details")
    deadline = _startup_deadline(details if isinstance(details, dict) else {}, settings, run)
    while utcnow() < deadline:
        _require_diagnostic_wait_authorized(db, run, user, identity)
        preview_for_phase(db, run, check, settings)
        credentials = _bindings_credentials(db, settings, user, run, preview, "databricks")
        try:
            with _diagnostic_databricks_io(deadline):
                catalog_browser_for("databricks").list_namespaces(credentials)
            preview_for_phase(db, run, check, settings)
            _record_check(
                db, run, "databricks.catalog", "passed", "databricks_sql_catalog_available"
            )
            return True
        except ConnectorError as exc:
            db.rollback()
            if not (exc.retryable or exc.code == TransferErrorCode.COMPUTE_NOT_READY):
                _record_check(
                    db,
                    run,
                    "databricks.catalog",
                    "failed",
                    "matrix_case_preflight_failed",
                    exception=exc,
                )
                return False
            _record_check(db, run, "databricks.catalog", "running", "compute_sql_starting")
            _diagnostic_wait(
                min(
                    settings.pipeline_databricks_startup_poll_seconds,
                    max(0.0, (deadline - utcnow()).total_seconds()),
                )
            )
    _record_check(db, run, "databricks.catalog", "blocked", "compute_start_timeout")
    return False


def _ensure_compute(
    db: Session,
    run: LiveDiagnosticRun,
    user: User,
    settings: Settings,
    preview: LiveDiagnosticPreview,
    check: str,
) -> bool:
    from app.services.live_diagnostics import (
        _DATABRICKS_READY_STATES,
        _DATABRICKS_STARTING_STATES,
        _DATABRICKS_STOPPED_STATES,
        _diagnostic_check,
        _diagnostic_compute_state,
        _record_check,
        _request_diagnostic_compute_start,
    )

    bindings = json.loads(preview.bindings_json)
    credentials = _bindings_credentials(db, settings, user, run, preview, "databricks")
    slot = "destination" if preview.provider == "databricks" else "source"
    identity = (bindings[f"{slot}_secret_id"], datetime.fromisoformat(bindings[f"{slot}_revision"]))
    previous = _diagnostic_check(run, "databricks.compute")
    if previous.get("status") in {"blocked", "failed"}:
        return False
    health = connection_tester_for("databricks").test_connection(credentials)
    state = _diagnostic_compute_state(health.runtime_status)
    if health.status != "connected":
        _record_check(db, run, "databricks.compute", "failed", "connection_check_required")
        return False
    if state in _DATABRICKS_READY_STATES:
        _record_check(
            db,
            run,
            "databricks.compute",
            "passed",
            "compute_ready",
            details={
                "last_compute_state": state,
                "initial_compute_state": state,
                "startup_outcome": "already_running",
                "compute_kind": credentials.get("compute_kind", ""),
            },
        )
        return _ensure_sql_catalog(db, run, user, settings, preview, check, identity)
    if previous.get("status") == "passed":
        # A later stop is not another implicit startup consent.
        return False
    if state in _DATABRICKS_STOPPED_STATES and not bindings.get("startup"):
        _record_check(db, run, "databricks.compute", "blocked", "compute_start_not_authorized")
        return False
    if state not in _DATABRICKS_STARTING_STATES | _DATABRICKS_STOPPED_STATES:
        _record_check(db, run, "databricks.compute", "blocked", "compute_not_ready")
        return False

    def progress(facts: dict[str, str]) -> None:
        # In addition to the ordinary lease/startup guards, pin the case's
        # independent source and destination approvals throughout startup.
        preview_for_phase(db, run, check, settings)
        _record_check(db, run, "databricks.compute", "running", "compute_starting", details=facts)

    _record_check(db, run, "databricks.compute", "running", "compute_starting")

    def authorize_start() -> None:
        preview_for_phase(db, run, check, settings)

    outcome = _request_diagnostic_compute_start(
        db,
        run=run,
        user=user,
        settings=settings,
        expected_identity=identity,
        observed_state=state,
        prior_details=cast(dict, previous.get("details") or {}),
        progress=progress,
        additional_authorization=authorize_start,
    )
    _record_check(
        db,
        run,
        "databricks.compute",
        "passed" if outcome == "compute_ready" else "blocked",
        "compute_ready_after_start" if outcome == "compute_ready" else outcome,
        details=cast(dict, _diagnostic_check(run, "databricks.compute").get("details") or {}),
    )
    return outcome == "compute_ready" and _ensure_sql_catalog(
        db, run, user, settings, preview, check, identity
    )


def _stop_uncertain_provision(
    db: Session, run: LiveDiagnosticRun, resource: LiveDiagnosticResource, identity=None
) -> None:
    """Fence the resource and all remaining work in a single transaction."""
    from app.services.live_diagnostics import _renew_diagnostic_lease

    _renew_diagnostic_lease(db, run)
    resource.state = "reconciliation_required"
    resource.cleanup_status = "needs_reconciliation"
    if identity:
        resource.remote_identity = identity
    now = utcnow()
    checks = json.loads(run.checks_json)
    for item in checks:
        if item["key"] == resource.check_key:
            item.update(
                status="failed", code="matrix_provision_uncertain", completed_at=now.isoformat()
            )
        elif item["status"] in {"pending", "running"}:
            item.update(status="blocked", code="diagnostic_not_run", completed_at=now.isoformat())
    run.checks_json = json.dumps(checks, separators=(",", ":"))
    run.status = "completed_with_failures"
    run.active_slot = None
    run.worker_token = None
    run.lease_expires_at = None
    run.finished_at = now
    db.commit()


def _dispatch_provision(
    db: Session, run: LiveDiagnosticRun, user: User, settings: Settings, check: str
) -> bool:
    """Execute one opt-in dataset creation with a durable no-replay fence."""
    from app.connectors.locators import DATASET_RID_PATTERN
    from app.connectors.registry import dataset_provisioner_for
    from app.services.diagnostic_matrix import owned_plan, require_provision_binding
    from app.services.diagnostic_matrix_catalog import PROVISION_CASES
    from app.services.diagnostic_scratch import (
        _canonical_digest,
        create_resource_intent,
        endpoint_fingerprint,
    )
    from app.services.live_diagnostics import (
        _record_check,
        _renew_diagnostic_lease,
    )

    provider = PROVISION_CASES[check]
    authority = json.loads(run.credential_bindings_json)
    plan = owned_plan(db, user_id=run.user_id, plan_id=authority["plan_id"])
    if (
        plan.accepted_suite_id != run.id
        or plan.status != "launched"
        or plan.plan_digest != run.approval_digest
    ):
        _record_check(db, run, check, "blocked", "matrix_case_preflight_failed")
        return True

    def stop_uncertain(resource, identity=None):
        _stop_uncertain_provision(db, run, resource, identity)
        return False

    resource = db.scalar(
        select(LiveDiagnosticResource).where(
            LiveDiagnosticResource.run_id == run.id,
            LiveDiagnosticResource.check_key == check,
            LiveDiagnosticResource.resource_kind == "foundry_dataset",
        )
    )
    if resource is not None:
        if resource.state == "manual_cleanup" and resource.remote_identity:
            _record_check(
                db,
                run,
                check,
                "passed",
                "matrix_provisioned",
                details=json.loads(resource.matrix_evidence_json),
            )
            return True
        if resource.state in {"creating", "uncertain", "reconciliation_required"}:
            return stop_uncertain(resource)
        if resource.state == "failed":
            _record_check(db, run, check, "failed", "matrix_provision_failed")
            return True
    try:
        binding = require_provision_binding(db, plan=plan, settings=settings, key=check)
        credentials, secret_id, revision = decrypt_user_credentials_for_run_with_revision(
            db,
            settings,
            user=user,
            provider=provider,
            purpose="diagnostic_dataset_create",
            request=RequestMetadata(reference_id=run.id),
        )
        if (
            secret_id != binding["secret_id"]
            or revision.isoformat() != binding["revision"]
            or endpoint_fingerprint(provider, credentials) != binding["endpoint_fingerprint"]
        ):
            raise ValueError("The provisioning connection changed.")
        provisioner = dataset_provisioner_for(provider)
        create = getattr(provisioner, "create_matrix_dataset", None)
        if not callable(create) or not provisioner.capabilities.dataset_creation:
            raise ValueError("The provider cannot return a diagnostic dataset receipt.")
        _renew_diagnostic_lease(db, run)
        if run.cancel_requested_at or (run.deadline_at and run.deadline_at <= utcnow()):
            return False
        resource = create_resource_intent(
            db,
            run_id=run.id,
            check_key=check,
            provider=provider,
            kind="foundry_dataset",
            intent={"parent_folder": binding["parent_folder"], "name": binding["name"]},
            binding_digest=binding["approval_digest"],
            resource_identity=_canonical_digest(
                {
                    "provider": provider,
                    "endpoint": binding["endpoint_fingerprint"],
                    "parent": binding["parent_folder"],
                    "name": binding["name"],
                }
            ),
        )
        if resource.state != "planned":
            return stop_uncertain(resource)
        require_provision_binding(db, plan=plan, settings=settings, key=check)
        _record_check(db, run, check, "running", "matrix_provisioning")
        _renew_diagnostic_lease(db, run)
        if run.cancel_requested_at or (run.deadline_at and run.deadline_at <= utcnow()):
            resource.state = "failed"
            resource.cleanup_status = "not_started"
            db.commit()
            return False
        resource.state = "creating"
        resource.cleanup_status = "in_progress"
        db.commit()
    except (ValueError, LookupError, PermissionError, ConnectorError) as exc:
        db.rollback()
        _record_check(db, run, check, "blocked", "matrix_case_preflight_failed", exception=exc)
        return True
    try:
        receipt = create(
            credentials, parent_folder_rid=binding["parent_folder"], name=binding["name"]
        )
        if not isinstance(receipt, dict):
            return stop_uncertain(resource)
        identity = receipt.get("rid")
        if not isinstance(identity, str) or not DATASET_RID_PATTERN.fullmatch(identity):
            return stop_uncertain(resource)
        if receipt.get("parent_match") is False or receipt.get("name_match") is False:
            return stop_uncertain(resource, identity)
        try:
            require_provision_binding(db, plan=plan, settings=settings, key=check)
        except (ValueError, LookupError, PermissionError):
            return stop_uncertain(resource, identity)
        _renew_diagnostic_lease(db, run)
        resource.remote_identity = identity
        resource.state = "manual_cleanup"
        resource.cleanup_status = "manual_action"
        facts = {
            "matrix_parent_receipt": "confirmed"
            if receipt.get("parent_match") is True
            else "unavailable"
        }
        resource.matrix_evidence_json = json.dumps(facts)
        db.commit()
        _record_check(db, run, check, "passed", "matrix_provisioned", details=facts)
        return True
    except ConnectorError as exc:
        if exc.code in {
            TransferErrorCode.PERMISSION_DENIED,
            TransferErrorCode.DESTINATION_NOT_FOUND,
            TransferErrorCode.DESTINATION_CONFLICT,
        }:
            _renew_diagnostic_lease(db, run)
            resource.state = "failed"
            resource.cleanup_status = "not_started"
            db.commit()
            _record_check(db, run, check, "failed", "matrix_provision_failed", exception=exc)
            return True
        return stop_uncertain(resource)


def dispatch_matrix(db: Session, run: LiveDiagnosticRun, settings: Settings) -> None:
    """Admit exactly one normal-pipeline phase; determinate gaps are localized."""
    from app.services.catalogs import UserCatalog
    from app.services.live_diagnostics import (
        DiagnosticAdministratorUnavailable,
        DiagnosticCancelled,
        DiagnosticDeadlineExpired,
        _active_administrator,
        _diagnostic_check,
        _diagnostic_run_status,
        _finish_run,
        _record_check,
        dispatch_diagnostic_child,
    )
    from app.services.pipeline_runs import enqueue_run, snapshot_from_definition
    from app.worker import _credentials_for

    uncertain_resource = db.scalar(
        select(LiveDiagnosticResource).where(
            LiveDiagnosticResource.run_id == run.id,
            LiveDiagnosticResource.resource_kind == "foundry_dataset",
            LiveDiagnosticResource.state.in_(("creating", "uncertain", "reconciliation_required")),
        )
    )
    if uncertain_resource is not None:
        _stop_uncertain_provision(db, run, uncertain_resource)
        return

    common_ready = all(
        _diagnostic_check(run, key).get("status") == "passed"
        for key in ("deployment.database", "deployment.spool", "deployment.schema")
    )
    for entry in json.loads(run.checks_json):
        check = entry["key"]
        if not check.startswith(PREFIX) or entry["status"] not in {"pending", "running"}:
            continue
        if run.cancel_requested_at is not None:
            raise DiagnosticCancelled()
        if run.deadline_at is not None and run.deadline_at <= utcnow():
            raise DiagnosticDeadlineExpired()
        if not common_ready:
            _record_check(db, run, check, "blocked", "transfer_prerequisite_failed")
            continue
        from app.services.diagnostic_matrix_catalog import PROVISION_CASES

        if check in PROVISION_CASES:
            user = _active_administrator(db, run.user_id)
            if user is None:
                raise DiagnosticAdministratorUnavailable()
            if not _dispatch_provision(db, run, user, settings, check):
                return
            continue
        case, seed = scenario_for_check(check)
        if (
            not seed
            and case.seed
            and _diagnostic_check(run, case.key + ".seed").get("status") != "succeeded"
        ):
            _record_check(db, run, check, "blocked", "matrix_seed_failed")
            continue
        user = _active_administrator(db, run.user_id)
        if user is None:
            raise DiagnosticAdministratorUnavailable()
        try:
            preview = preview_for_phase(db, run, check, settings)
            bindings = json.loads(preview.bindings_json)
            if "databricks" in (case.source, case.destination) and not _ensure_compute(
                db, run, user, settings, preview, check
            ):
                _record_check(db, run, check, "blocked", "compute_not_ready")
                continue
            destination_credentials = _bindings_credentials(
                db, settings, user, run, preview, case.destination
            )
            if seed or not case.seed:
                approval = next(
                    item
                    for item in scratch_approvals(settings)
                    if item.approval_id == preview.approval_id
                )
                preflight = _read_only_target_preflight(
                    approval=approval,
                    target=bindings["target_locator"],
                    credentials=destination_credentials,
                    settings=settings,
                )
                if not _preflight_ready(preflight, provider=case.destination):
                    from app.services.diagnostic_reports import matrix_preflight_summary

                    details = {}
                    for stage in (
                        "connection",
                        "compute",
                        "namespace",
                        "target",
                        "write_permission",
                        "staging",
                        "fixture",
                    ):
                        result = preflight.get(stage)
                        if isinstance(result, dict) and result.get("code"):
                            candidate = {
                                "matrix_preflight_stage": stage,
                                "matrix_preflight_reason": str(result["code"]),
                            }
                            summary = matrix_preflight_summary(candidate)
                            if summary and not summary.endswith("unknown"):
                                from app.services.diagnostic_reports import (
                                    safe_http_status,
                                    safe_sqlstate,
                                )

                                http = safe_http_status(result.get("http_status"))
                                sql = safe_sqlstate(result.get("sqlstate"))
                                if http is not None:
                                    candidate["matrix_preflight_http"] = str(http)
                                if sql:
                                    candidate["matrix_preflight_sqlstate"] = sql
                                details = candidate
                                break
                    _record_check(
                        db, run, check, "blocked", "matrix_target_preflight_failed", details=details
                    )
                    continue

            def resolve(
                *,
                user_id: str,
                provider: str,
                purpose: str,
                check=check,
                user=user,
                preview=preview,
            ) -> dict[str, str]:
                if user_id != run.user_id:
                    raise ValueError("The matrix catalog owner changed.")
                preview_for_phase(db, run, check, settings)
                return _bindings_credentials(db, settings, user, run, preview, provider)

            catalog = UserCatalog(
                db,
                settings,
                user,
                cache_enabled=False,
                allow_compute_start=False,
                require_administrator=True,
                credential_resolver=resolve,
            )
            definition = materialize_phase(
                db, run=run, preview=preview, check=check, settings=settings, catalog=catalog
            )
            snapshot = snapshot_from_definition(definition)
            csv_schema = None
            if isinstance(snapshot.source, CsvUploadLocator):
                csv_schema = object_schema_inspector_for("csv").inspect_object(
                    _credentials_for(db, settings, user=user, provider="csv", snapshot=snapshot),
                    snapshot.source,
                )
            dispatch_diagnostic_child(
                db,
                run=run,
                check_key=check,
                pipeline=definition,
                catalog=catalog,
                csv_source_schema=csv_schema,
                preview_id=preview.id,
                settings=settings,
                enqueue=lambda child_id, token, worker_token, user=user, definition=definition, snapshot=snapshot: (
                    enqueue_run(
                        db,
                        user=user,
                        pipeline=definition,
                        snapshot=snapshot,
                        idempotency_token=token,
                        diagnostic_child_id=child_id,
                        diagnostic_worker_token=worker_token,
                        diagnostic_settings=settings,
                    )
                ),
            )
            return
        except (ConnectorError, ValueError, LookupError, PermissionError) as exc:
            db.rollback()
            db.refresh(run)
            if run.status != "running":
                return
            # If dispatch intent exists, let the normal reconciler determine the
            # durable outcome. Do not continue past a potentially queued child.
            existing = db.scalar(
                select(LiveDiagnosticChild.id).where(
                    LiveDiagnosticChild.run_id == run.id,
                    LiveDiagnosticChild.check_key == check,
                    LiveDiagnosticChild.dispatch_state.in_(
                        ("prepared", "dispatching", "linked", "uncertain")
                    ),
                )
            )
            if existing is not None:
                return
            _record_check(db, run, check, "blocked", "matrix_case_preflight_failed", exception=exc)
    for prerequisite in ("databricks.compute", "databricks.catalog"):
        if _diagnostic_check(run, prerequisite).get("status") in {"pending", "running"}:
            _record_check(db, run, prerequisite, "skipped", "diagnostic_not_run")
    _finish_run(db, run, _diagnostic_run_status(json.loads(run.checks_json)))


def _worker_case(
    db: Session,
    *,
    suite: LiveDiagnosticRun,
    child: LiveDiagnosticChild,
    run: PipelineRun,
    user: User,
    settings: Settings,
    snapshot,
    source_credentials,
    destination_credentials,
):
    if (
        suite.status not in {"running", "waiting_child"}
        or suite.active_slot != "deployment"
        or suite.cancel_requested_at
        or (suite.deadline_at and suite.deadline_at <= utcnow())
    ):
        raise ValueError("The matrix suite is no longer accepting writes.")
    if (
        child.run_id != suite.id
        or child.user_id != user.id
        or suite.user_id != user.id
        or run.user_id != user.id
        or child.pipeline_definition_id != run.pipeline_definition_id
        or child.idempotency_token != run.idempotency_token
        or child.pipeline_run_id not in {None, run.id}
        or child.dispatch_state not in {"dispatching", "linked"}
    ):
        raise ValueError("The matrix worker child binding changed.")
    case, seed = scenario_for_check(child.check_key)
    preview = preview_for_phase(db, suite, child.check_key, settings)
    definition = db.get(PipelineDefinition, run.pipeline_definition_id)
    if definition is None or preview.id != child.preview_id:
        raise ValueError("The matrix pipeline definition changed.")
    validate_phase(
        db,
        run=suite,
        check=child.check_key,
        preview=preview,
        definition=definition,
        settings=settings,
        snapshot=snapshot,
    )
    validate_preview_credentials(
        preview,
        destination_credentials=destination_credentials,
        source_credentials=source_credentials if snapshot.source_provider != "csv" else None,
    )
    resource = _resource(db, suite, case.key, preview.id)
    if (
        resource is None
        or resource.approval_digest != preview.approval_digest
        or resource.resource_identity != preview.resource_identity
    ):
        raise ValueError("The matrix scratch target hold changed.")
    return case, seed, preview, resource


def prepare_matrix_worker(
    db: Session,
    *,
    suite: LiveDiagnosticRun,
    child: LiveDiagnosticChild,
    run: PipelineRun,
    user: User,
    settings: Settings,
    snapshot,
    source_credentials,
    destination_credentials,
) -> MatrixFence:
    case, seed, preview, resource = _worker_case(
        db,
        suite=suite,
        child=child,
        run=run,
        user=user,
        settings=settings,
        snapshot=snapshot,
        source_credentials=source_credentials,
        destination_credentials=destination_credentials,
    )
    bindings = json.loads(preview.bindings_json)
    creates = seed or not case.seed
    if (creates and (resource.state != "planned" or resource.remote_identity)) or (
        not creates and (resource.state != "created" or not resource.remote_identity)
    ):
        raise ValueError("The matrix scratch target is not in its expected phase.")
    for provider, credentials, locator in (
        (snapshot.source_provider, source_credentials, snapshot.source),
        (snapshot.destination_provider, destination_credentials, snapshot.destination),
    ):
        _scope_credentials(provider, credentials, bindings["limits"])
        if isinstance(locator, (FoundryDatasetFilesLocator, FoundryUploadLocator)):
            credentials["dataset_rid"] = locator.dataset_rid
            credentials["branch"] = locator.branch
    evidence = json.loads(resource.matrix_evidence_json)
    sibling_identity = evidence.get("sibling_identity")
    if case.destination in {"mss", "mcscop"}:
        writer = destination_writer_for(case.destination)
        identify = getattr(writer, "matrix_file_identity", None)
        if not callable(identify):
            raise ValueError("The provider lacks committed file identity evidence.")
        sibling = FoundryDatasetFilesLocator.model_validate(bindings["sibling"])
        actual = identify(destination_credentials, sibling, max_bytes=bindings["limits"]["bytes"])
        if (
            not isinstance(actual, str)
            or not actual
            or (not creates and actual != sibling_identity)
        ):
            raise ValueError("The approved sibling file is not observable or changed.")
        if creates:
            sibling_identity = actual
            evidence["sibling_identity"] = actual
    if not creates and evidence.get("verified_seed") is not True:
        raise ValueError("The matrix seed was not verified.")
    fence = MatrixFence(
        case,
        seed,
        resource.remote_identity,
        bindings["limits"],
        bindings.get("sibling"),
        sibling_identity,
    )
    # Persist authorization before the connector can create or mutate the target.
    # The normal pipeline claim admits one worker; the conditional state transition
    # also rejects a reclaimed / stale prior attempt.
    result = execute_dml(
        db,
        update(LiveDiagnosticResource)
        .where(
            LiveDiagnosticResource.id == resource.id,
            LiveDiagnosticResource.state == ("planned" if creates else "created"),
        )
        .values(
            state="creating",
            cleanup_status="in_progress",
            matrix_evidence_json=json.dumps(evidence, separators=(",", ":")),
        ),
    )
    if result.rowcount != 1:
        raise ValueError("The matrix target already has an active attempt.")
    db.commit()
    return fence


def revalidate_matrix_worker(
    db: Session,
    *,
    suite: LiveDiagnosticRun,
    child: LiveDiagnosticChild,
    run: PipelineRun,
    user: User,
    settings: Settings,
    snapshot,
    source_credentials,
    destination_credentials,
    fence: MatrixFence,
) -> None:
    db.refresh(suite)
    db.refresh(child)
    _, _, _, resource = _worker_case(
        db,
        suite=suite,
        child=child,
        run=run,
        user=user,
        settings=settings,
        snapshot=snapshot,
        source_credentials=source_credentials,
        destination_credentials=destination_credentials,
    )
    if resource.state != "creating" or resource.remote_identity != fence.expected_identity:
        raise ValueError("The matrix target phase changed.")


def matrix_readback_state(facts: dict, check: str) -> str:
    case, seed = scenario_for_check(check)
    state = facts.get("diagnostic_readback_state")
    if state == "verified":
        if (
            facts.get("diagnostic_readback_verified") is True
            and type(facts.get("diagnostic_expected_rows")) is int
            and facts["diagnostic_expected_rows"] == len(case.expected(seed=seed))
            and type(facts.get("diagnostic_observed_rows")) is int
            and facts["diagnostic_observed_rows"] == len(case.expected(seed=seed))
            and facts.get("diagnostic_schema_match") is True
            and facts.get("diagnostic_values_match") is True
            and facts.get("diagnostic_row_overflow", False) is False
            and (
                case.destination not in {"mss", "mcscop"}
                or facts.get("matrix_sibling_unchanged") is True
            )
        ):
            return "verified"
        return "incomplete"
    return (
        state
        if isinstance(state, str) and state in {"mismatch", "incomplete", "not_attempted"}
        else "unknown"
    )


def settle_matrix(
    db: Session,
    suite: LiveDiagnosticRun,
    child: LiveDiagnosticChild,
    run: PipelineRun,
    settings: Settings,
    *,
    settlement_token: str,
) -> tuple[str, str, str, dict[str, str]]:
    """Verify the committed target, retain its identity and cleanup independently."""
    from app.services.live_diagnostics import _terminal_diagnostic_child_result

    def guard(lock: bool) -> None:
        conditions = (
            LiveDiagnosticRun.id == suite.id,
            LiveDiagnosticRun.status == "waiting_child",
            LiveDiagnosticRun.active_slot == "deployment",
            LiveDiagnosticRun.worker_token == settlement_token,
            LiveDiagnosticRun.lease_expires_at > utcnow(),
        )
        if lock:
            result = execute_dml(
                db,
                update(LiveDiagnosticRun).where(*conditions).values(worker_token=settlement_token),
            )
            valid = result.rowcount == 1
        else:
            valid = db.scalar(select(LiveDiagnosticRun.id).where(*conditions)) is not None
        if not valid:
            raise SmokeSettlementLeaseLost("The matrix settlement lease was lost.")

    guard(False)
    case, seed = scenario_for_check(child.check_key)
    resource = _resource(db, suite, case.key, child.preview_id or "")
    terminal = _terminal_diagnostic_child_result(run)
    assert terminal is not None
    details = terminal[3]
    facts = json.loads(run.verification_json or "{}")
    expected = len(case.expected(seed=seed))

    def persist(
        updates: dict,
        *,
        state: str | None = None,
        cleanup: str | None = None,
        identity: str | None = None,
        verified_seed: bool = False,
    ):
        guard(True)
        db.refresh(run)
        merged = json.loads(run.verification_json or "{}")
        merged.update(updates)
        merged["diagnostic_expected_rows"] = expected
        merged["diagnostic_readback_verified"] = (
            merged.get("diagnostic_readback_state") == "verified"
        )
        if (
            merged["diagnostic_readback_verified"]
            and matrix_readback_state(merged, child.check_key) != "verified"
        ):
            merged["diagnostic_readback_state"] = "incomplete"
            merged["diagnostic_readback_verified"] = False
        run.verification_json = json.dumps(merged, separators=(",", ":"))
        if resource is not None:
            if state:
                resource.state = state
            if cleanup:
                resource.cleanup_status = cleanup
            if identity:
                resource.remote_identity = identity
            if verified_seed:
                evidence = json.loads(resource.matrix_evidence_json)
                evidence["verified_seed"] = True
                resource.matrix_evidence_json = json.dumps(evidence, separators=(",", ":"))
        db.commit()
        return merged

    binding_valid = False

    def uncertain():
        nonlocal facts
        previous = matrix_readback_state(facts, child.check_key)
        facts = persist(
            {}
            if previous in {"verified", "mismatch", "incomplete"}
            else {"diagnostic_readback_state": "incomplete"},
            state="reconciliation_required"
            if resource is None or resource.state not in {"removed", "resolved"}
            else None,
            cleanup="needs_reconciliation"
            if resource is None or resource.state not in {"removed", "resolved"}
            else None,
        )
        if previous == "verified":
            details["verification"] = "verified"
        if binding_valid and resource is not None and resource.state in {"removed", "resolved"}:
            if previous == "verified":
                return "succeeded", "succeeded", "matrix_transfer_verified", details
            return (
                "failed",
                "failed",
                "transfer_verification_mismatch"
                if previous == "mismatch"
                else "transfer_verification_incomplete",
                details,
            )
        return "uncertain", "failed", "transfer_reconciliation_required", details

    if (
        resource is None
        or suite.suite_version != SUITE
        or child.user_id != suite.user_id
        or child.run_id != suite.id
        or run.user_id != suite.user_id
        or child.idempotency_token != run.idempotency_token
        or child.pipeline_definition_id != run.pipeline_definition_id
        or child.pipeline_run_id not in {None, run.id}
    ):
        return uncertain()
    binding_valid = True
    if run.status != "succeeded":
        if (
            terminal[0] == "uncertain"
            or run.reconciliation_required
            or run.data_impact not in {"unchanged", "rolled_back", "not_applicable", None}
        ):
            return uncertain()
        # A determinate failure never releases the already confirmed seed hold.
        has_seed = bool(resource.remote_identity)
        persist(
            {"diagnostic_readback_state": "not_attempted"},
            state="cleanup_due" if has_seed else "failed",
            cleanup="manual_action" if has_seed else "not_started",
        )
        if run.error_code == TransferErrorCode.DIAGNOSTIC_FIXTURE_MISMATCH:
            return "failed", "failed", "matrix_source_fixture_mismatch", details
        return terminal
    try:
        preview = preview_for_phase(db, suite, child.check_key, settings)
        definition = (
            db.get(PipelineDefinition, child.pipeline_definition_id)
            if child.pipeline_definition_id
            else None
        )
        if (
            definition is None
            or resource.approval_digest != preview.approval_digest
            or resource.resource_identity != preview.resource_identity
        ):
            raise ValueError("The matrix settlement binding changed.")
        snapshot = parse_snapshot(run.definition_snapshot_json)
        validate_phase(
            db,
            run=suite,
            check=child.check_key,
            preview=preview,
            definition=definition,
            settings=settings,
            snapshot=snapshot,
        )
        bindings = json.loads(preview.bindings_json)
        user = db.get(User, suite.user_id)
        if user is None:
            raise ValueError("The matrix owner is unavailable.")
        credentials = _bindings_credentials(db, settings, user, suite, preview, case.destination)
        manifest = json.loads(run.destination_manifest_json or "{}")
        if case.destination == "postgres":
            identity = manifest.get("remote_id")
        else:
            identity = manifest.get("details", {}).get("matrix_target_identity")
        if not isinstance(identity, str) or not identity:
            return uncertain()
        if (
            case.destination in {"mss", "mcscop"}
            and manifest.get("details", {}).get("publication") != "committed_upload"
        ):
            return uncertain()
        if case.destination == "databricks":
            stage = manifest.get("details", {}).get("staging_cleanup_pending")
        else:
            stage = None
        writer = destination_writer_for(case.destination)
        state = matrix_readback_state(facts, child.check_key)
        # Persist independent identity confirmation before attempting typed readback.
        # A restart after cleanup must never reread an already removed target.
        if (
            state not in {"verified", "mismatch", "incomplete"}
            or resource.remote_identity != identity
        ):
            guard(False)
            db.refresh(suite)
            if suite.cancel_requested_at is not None or (
                suite.deadline_at is not None and suite.deadline_at <= utcnow()
            ):
                facts = persist(
                    {
                        "diagnostic_readback_state": "incomplete",
                        "diagnostic_readback_reason": "diagnostic_deadline_expired"
                        if suite.deadline_at is not None and suite.deadline_at <= utcnow()
                        else "diagnostic_cancelled",
                    }
                )
                # No new provider calls after cancellation/deadline. A previously
                # confirmed current target may still be conditionally cleaned.
                if resource.state != "created" or resource.remote_identity != identity:
                    return uncertain()
                state = "incomplete"
            else:
                target = snapshot.destination
                limits = bindings["limits"]
                if case.destination == "postgres":
                    identify = getattr(writer, "identify_diagnostic_target", None)
                    reader = getattr(writer, "read_matrix_fixture", None)
                    if not callable(identify) or not callable(reader):
                        return uncertain()

                    def postgres_identity():
                        return identify(credentials, target)

                    def postgres_read():
                        return reader(
                            credentials,
                            target,
                            expected_identity=identity,
                            case=case,
                            seed=seed,
                            limits=limits,
                        )

                    current_identity, read = postgres_identity, postgres_read
                elif isinstance(target, FoundryUploadLocator):
                    identify = getattr(writer, "matrix_file_identity", None)
                    if not callable(identify):
                        return uncertain()
                    read_locator = FoundryDatasetFilesLocator(
                        dataset_rid=target.dataset_rid,
                        branch=target.branch,
                        file_paths=[target.file_name],
                    )

                    def foundry_identity():
                        return identify(credentials, target, max_bytes=limits["bytes"])

                    def foundry_read():
                        result = read_fixture(
                            source_reader_for(case.destination),
                            credentials,
                            read_locator,
                            case=case,
                            seed=seed,
                            limits=limits,
                        )
                        sibling_identity = json.loads(resource.matrix_evidence_json).get(
                            "sibling_identity"
                        )
                        sibling = FoundryDatasetFilesLocator.model_validate(bindings["sibling"])
                        unchanged = bool(
                            sibling_identity
                            and identify(credentials, sibling, max_bytes=limits["bytes"])
                            == sibling_identity
                        )
                        result["matrix_sibling_unchanged"] = unchanged
                        if not unchanged:
                            result["diagnostic_readback_state"] = "mismatch"
                            result["diagnostic_readback_reason"] = "matrix_sibling_changed"
                        return result

                    current_identity, read = foundry_identity, foundry_read
                elif isinstance(target, DatabricksTableLocator):
                    unpinned = target.model_copy(
                        update={
                            "object_id": "",
                            "schema_fingerprint": "",
                            "sensitivity_fingerprint": "",
                        }
                    )
                    remote = source_reader_for("databricks")
                    identify = getattr(remote, "matrix_table_identity", None)
                    if not callable(identify):
                        return uncertain()

                    def databricks_identity():
                        return identify(credentials, unpinned)

                    def databricks_read():
                        observed = remote.inspect_object(credentials, unpinned)
                        if not isinstance(observed.locator, DatabricksTableLocator):
                            raise ValueError("Invalid matrix table evidence.")
                        result = read_fixture(
                            remote,
                            credentials,
                            observed.locator,
                            case=case,
                            seed=seed,
                            limits=limits,
                        )
                        result["matrix_stage_cleanup"] = (
                            "pending"
                            if stage == "true"
                            else "confirmed"
                            if stage == "false"
                            else "unknown"
                        )
                        return result

                    current_identity, read = databricks_identity, databricks_read
                else:
                    return uncertain()
                if current_identity() != identity:
                    return uncertain()
                facts = persist({}, state="created", cleanup="not_started", identity=identity)
                db.refresh(suite)
                read_failed = False
                try:
                    if suite.cancel_requested_at is not None or (
                        suite.deadline_at is not None and suite.deadline_at <= utcnow()
                    ):
                        readback = {
                            "diagnostic_readback_state": "incomplete",
                            "diagnostic_readback_reason": "diagnostic_deadline_expired"
                            if suite.deadline_at is not None and suite.deadline_at <= utcnow()
                            else "diagnostic_cancelled",
                        }
                    else:
                        guard(False)
                        readback = read()
                except ConnectorError as exc:
                    if exc.code == TransferErrorCode.DESTINATION_CONFLICT:
                        return uncertain()
                    read_failed = True
                    from app.services.diagnostic_reports import safe_http_status, safe_sqlstate

                    readback = {
                        "diagnostic_readback_state": "incomplete",
                        "diagnostic_readback_reason": exc.code.value,
                        "report_protocol": {
                            "http_status": safe_http_status(exc.http_status),
                            "sqlstate": safe_sqlstate(exc.sqlstate),
                        },
                    }
                if not isinstance(readback, dict):
                    return uncertain()
                db.refresh(suite)
                if suite.cancel_requested_at is not None or (
                    suite.deadline_at is not None and suite.deadline_at <= utcnow()
                ):
                    readback = {
                        "diagnostic_readback_state": "incomplete",
                        "diagnostic_readback_reason": "diagnostic_deadline_expired"
                        if suite.deadline_at is not None and suite.deadline_at <= utcnow()
                        else "diagnostic_cancelled",
                    }
                elif not read_failed and current_identity() != identity:
                    return uncertain()
                preview_for_phase(db, suite, child.check_key, settings)
                facts = persist(
                    readback,
                    state="created",
                    cleanup="not_started",
                    identity=identity,
                    verified_seed=seed and readback.get("diagnostic_readback_state") == "verified",
                )
                state = matrix_readback_state(facts, child.check_key)
        verified = state == "verified"
        if seed and verified:
            details["verification"] = "verified"
            return "succeeded", "succeeded", "matrix_seed_verified", details
        # Operation complete, or a determinate seed mismatch. Protect the exact
        # confirmed target until conditional cleanup or manual operator resolution.
        if resource.state not in {"removed", "resolved"}:
            if bindings["cleanup"] == "automatic" and case.destination == "postgres":
                if resource.state == "created":
                    persist({}, state="cleanup_due", cleanup="pending")
                cleanup_tracked_resource(
                    db,
                    resource_id=resource.id,
                    user_id=suite.user_id,
                    settings=settings,
                    destination_credentials=credentials,
                    destination_secret_id=bindings["destination_secret_id"],
                    destination_revision=bindings["destination_revision"],
                    expected_approval_digest=preview.approval_digest,
                    settlement_guard=guard,
                )
                db.refresh(resource)
            else:
                persist({}, state="manual_cleanup", cleanup="manual_action")
        details["verification"] = "verified" if verified else "unverified"
        if resource.state in {"reconciliation_required", "uncertain"}:
            return "uncertain", "failed", "transfer_reconciliation_required", details
        if not verified:
            return (
                "failed",
                "failed",
                "transfer_verification_mismatch"
                if state == "mismatch"
                else "transfer_verification_incomplete",
                details,
            )
        if resource.state == "cleanup_failed":
            return "succeeded", "failed", "matrix_cleanup_failed", details
        return "succeeded", "succeeded", "matrix_transfer_verified", details
    except (DiagnosticCleanupUnavailable, SmokeSettlementLeaseLost):
        raise
    except (ConnectorError, ValueError, LookupError, PermissionError):
        db.rollback()
        return uncertain()
