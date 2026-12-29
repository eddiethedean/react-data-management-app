"""Durable pipeline execution used by the FastAPI app runtime."""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import Any, cast

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.connectors.errors import (
    TRANSFER_FAILURES,
    ConnectorError,
    TransferErrorCode,
    UnsupportedCsvTimestampError,
)
from app.connectors.locators import DatabricksTableLocator, parse_snapshot
from app.connectors.registry import (
    connection_tester_for,
    destination_writer_for,
    source_reader_for,
)
from app.domain.csv_inference import CsvTimestampPrecisionError
from app.domain.feedback import DataImpact
from app.logging_config import (
    bind_reference,
    clear_request_id,
    log_event,
    safe_exception_traceback,
)
from app.models import (
    LiveDiagnosticChild,
    LiveDiagnosticPreview,
    LiveDiagnosticResource,
    LiveDiagnosticRun,
    PipelineDefinition,
    PipelineRun,
    User,
    UserSecret,
)
from app.services import pipeline_runs
from app.services.pipeline_state import RunConflictError
from app.services.secrets import decrypt_user_credentials_for_run
from app.services.transfer_engine import execute_transfer

log = logging.getLogger(__name__)


@dataclass
class LeaseKeeper:
    """Renew one claimed run from an independent database session."""

    settings: Settings
    run_id: str
    lease_token: str
    session_factory: Callable[[], AbstractContextManager[Session]] | None = None
    stopped: threading.Event = field(default_factory=threading.Event)
    lost: threading.Event = field(default_factory=threading.Event)
    _thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run,
            name=f"pipeline-lease-{self.run_id[:8]}",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self.stopped.set()
        if self._thread is not None:
            self._thread.join()

    def _run(self) -> None:
        bind_reference(reference_id=self.run_id, run_id=self.run_id)
        if self.session_factory is None:
            from app.database import SessionLocal

            session_factory = SessionLocal
        else:
            session_factory = self.session_factory

        interval = max(1.0, self.settings.pipeline_lease_seconds / 3)
        while not self.stopped.wait(interval):
            try:
                with session_factory() as heartbeat_db:
                    renewed = pipeline_runs.renew_lease(
                        heartbeat_db,
                        run_id=self.run_id,
                        lease_token=self.lease_token,
                        lease_seconds=self.settings.pipeline_lease_seconds,
                    )
            except Exception as exc:
                log_event(
                    log,
                    "pipeline.lease.heartbeat_failed",
                    outcome="failed",
                    error_code=str(TransferErrorCode.WORKER_LOST),
                    reference_id=self.run_id,
                    run_id=self.run_id,
                    operation="lease_heartbeat",
                    exception_type=type(exc).__name__,
                    traceback=safe_exception_traceback((type(exc), exc, exc.__traceback__)),
                )
                self.lost.set()
                clear_request_id()
                return
            if not renewed:
                self.lost.set()
                clear_request_id()
                return


def worker_id(settings: Settings) -> str:
    """Return the lease owner identifier for this FastAPI app process."""
    import os
    import socket

    return settings.pipeline_worker_id or f"{socket.gethostname()}-{os.getpid()}"


def process_one(
    db: Session,
    settings: Settings,
    *,
    run_id: str | None = None,
    stop_event: threading.Event | None = None,
    session_factory: Callable[[], AbstractContextManager[Session]] | None = None,
    credential_resolver: Callable[..., dict[str, str]] | None = None,
) -> bool:
    if stop_event is not None and stop_event.is_set():
        return False
    claimed = pipeline_runs.claim_run(
        db,
        worker_id=worker_id(settings),
        lease_seconds=settings.pipeline_lease_seconds,
        run_id=run_id,
    )
    if claimed is None:
        return False
    run, lease_token = claimed
    run_id = run.id
    user = db.get(User, run.user_id)
    if user is None:
        pipeline_runs.fail_run(
            db,
            run,
            code=TransferErrorCode.INTERNAL_ERROR,
            summary="The run owner no longer exists.",
            lease_token=lease_token,
        )
        return True
    if not user.is_active:
        pipeline_runs.cancel_claimed_run(db, run, lease_token=lease_token)
        return True
    bind_reference(reference_id=run_id, run_id=run_id)
    keeper = LeaseKeeper(
        settings=settings,
        run_id=run_id,
        lease_token=lease_token,
        session_factory=session_factory,
    )
    keeper.start()
    destination_credentials: dict[str, str] = {}
    try:
        snapshot = parse_snapshot(run.definition_snapshot_json)
        from app.services.diagnostic_matrix_catalog import PREFIX
        from app.services.diagnostic_matrix_execution import (
            prepare_matrix_worker,
            revalidate_matrix_worker,
        )
        from app.services.diagnostic_smoke_fixture import CHECK

        generated_definition = (
            db.get(PipelineDefinition, run.pipeline_definition_id)
            if run.pipeline_definition_id
            else None
        )
        if not run.is_diagnostic:
            pipeline_runs.bind_legacy_postgres_creation(
                snapshot, generated_definition, queued_at=run.queued_at
            )
            if snapshot.pipeline_id is None:
                snapshot.pipeline_id = run.pipeline_definition_id
        if generated_definition is not None and (
            generated_definition.diagnostic_check_key == CHECK
            or (generated_definition.diagnostic_check_key or "").startswith(PREFIX)
        ):
            owner_child = _diagnostic_child_for_pipeline(db, run)
            if (
                owner_child is None
                or owner_child.check_key != generated_definition.diagnostic_check_key
                or owner_child.preview_id is None
            ):
                raise ConnectorError(
                    TransferErrorCode.PERMISSION_DENIED,
                    "The approved diagnostic child binding is unavailable.",
                )
        if snapshot.source_provider == "csv" and snapshot.source_upload_id:
            from app.models import PipelineUpload

            upload = db.get(PipelineUpload, snapshot.source_upload_id)
            if upload is not None and (upload.storage_key or "").startswith("diagnostic-smoke:"):
                owner_child = _diagnostic_child_for_pipeline(db, run)
                if (
                    owner_child is None
                    or (
                        owner_child.check_key != CHECK
                        and not owner_child.check_key.startswith(PREFIX)
                    )
                    or upload.storage_key != f"diagnostic-smoke:{owner_child.run_id}"
                ):
                    raise ConnectorError(
                        TransferErrorCode.PERMISSION_DENIED,
                        "The diagnostic fixture is not available to ordinary pipelines.",
                    )
        resolve_credentials = credential_resolver or _credentials_for
        source_credentials = resolve_credentials(
            db, settings, user=user, provider=snapshot.source_provider, snapshot=snapshot
        )
        destination_credentials = resolve_credentials(
            db,
            settings,
            user=user,
            provider=snapshot.destination_provider,
            snapshot=snapshot,
        )
        scratch_child = _diagnostic_child_for_pipeline(db, run)
        matrix = scratch_child is not None and scratch_child.check_key.startswith(PREFIX)
        diagnostic_matrix_fence = None
        diagnostic_authorization_check = None
        smoke = scratch_child is not None and scratch_child.check_key == CHECK
        if matrix and scratch_child is not None:
            suite = db.get(LiveDiagnosticRun, scratch_child.run_id)
            try:
                if suite is None:
                    raise ValueError("The matrix suite is unavailable.")
                diagnostic_matrix_fence = prepare_matrix_worker(
                    db,
                    suite=suite,
                    child=scratch_child,
                    run=run,
                    user=user,
                    settings=settings,
                    snapshot=snapshot,
                    source_credentials=source_credentials,
                    destination_credentials=destination_credentials,
                )
                diagnostic_limits = diagnostic_matrix_fence.limits
            except (ValueError, LookupError, PermissionError) as exc:
                raise ConnectorError(
                    TransferErrorCode.CREDENTIALS_STALE,
                    "The accepted matrix case or scratch hold changed.",
                    retryable=False,
                ) from exc

            def require_matrix_authorization(child=scratch_child):
                try:
                    pipeline_runs._refresh_and_require_lease(db, run, lease_token)
                    revalidate_matrix_worker(
                        db,
                        suite=suite,
                        child=child,
                        run=run,
                        user=user,
                        settings=settings,
                        snapshot=snapshot,
                        source_credentials=source_credentials,
                        destination_credentials=destination_credentials,
                        fence=diagnostic_matrix_fence,
                    )
                except (ValueError, LookupError, PermissionError) as exc:
                    raise ConnectorError(
                        TransferErrorCode.CREDENTIALS_STALE,
                        "The accepted matrix case changed during transfer.",
                        retryable=False,
                    ) from exc

            diagnostic_authorization_check = require_matrix_authorization
        else:
            diagnostic_limits = _prepare_diagnostic_scratch(
                db,
                settings,
                run=run,
                user=user,
                snapshot=snapshot,
                source_credentials=source_credentials,
                destination_credentials=destination_credentials,
            )
        if not matrix and scratch_child is not None and scratch_child.preview_id is not None:
            from app.services.diagnostic_scratch import (
                require_current_preview,
                validate_preview_credentials,
            )

            if scratch_child.pipeline_run_id not in {None, run.id}:
                raise ConnectorError(
                    TransferErrorCode.PERMISSION_DENIED,
                    "The pipeline run does not match its diagnostic dispatch intent.",
                    retryable=False,
                )
            accepted_preview_id = scratch_child.preview_id
            diagnostic_suite_id = scratch_child.run_id

            def revalidate_diagnostic_authorization() -> None:
                try:
                    preview = require_current_preview(
                        db,
                        preview_id=accepted_preview_id,
                        user_id=user.id,
                        settings=settings,
                        allow_expired_linked_run=True,
                    )
                    suite = db.get(LiveDiagnosticRun, diagnostic_suite_id)
                    if (
                        suite is None
                        or preview.accepted_suite_id != suite.id
                        or suite.approval_digest != preview.approval_digest
                        or suite.credential_bindings_json != preview.bindings_json
                    ):
                        raise ValueError("The accepted diagnostic binding changed.")
                    validate_preview_credentials(
                        preview,
                        destination_credentials=destination_credentials,
                        source_credentials=(
                            source_credentials if snapshot.source_provider != "csv" else None
                        ),
                    )
                except (LookupError, PermissionError, ValueError) as exc:
                    raise ConnectorError(
                        TransferErrorCode.CREDENTIALS_STALE,
                        "The diagnostic approval or saved connection changed during the transfer.",
                        retryable=False,
                    ) from exc

            diagnostic_authorization_check = revalidate_diagnostic_authorization
        active_destination_identity = None
        if snapshot.destination_provider == "postgres":
            from app.services.destination_identity import (
                destination_connection_identity_from_credentials,
            )

            active_destination_identity = destination_connection_identity_from_credentials(
                snapshot.destination_provider, destination_credentials
            )
            if (
                run.destination_connection_identity is not None
                and active_destination_identity != run.destination_connection_identity
            ):
                raise ConnectorError(
                    TransferErrorCode.CREDENTIALS_STALE,
                    "The PostgreSQL destination changed after this run was queued.",
                    retryable=False,
                )
        destination_provider = getattr(snapshot, "destination_provider", None)
        if isinstance(destination_provider, str) and destination_provider:
            from app.services.live_diagnostics import (
                diagnostic_resource_identity_for,
                diagnostic_target_identity_for,
                require_diagnostic_target_available,
            )

            scratch_child = _diagnostic_child_for_pipeline(db, run)

            destination_locator = snapshot.destination
            legacy_target_identity = diagnostic_target_identity_for(
                destination_provider, destination_locator
            )
            resource_identity = diagnostic_resource_identity_for(
                destination_provider,
                destination_locator,
                active_destination_identity,
            )
            try:
                require_diagnostic_target_available(
                    db,
                    user_id=user.id,
                    provider=destination_provider.casefold(),
                    resource_identity=resource_identity,
                    legacy_resource_identity=legacy_target_identity,
                    exclude_run_id=(
                        scratch_child.run_id
                        if scratch_child is not None and scratch_child.preview_id is not None
                        else None
                    ),
                    exclude_preview_id=(
                        scratch_child.preview_id if scratch_child is not None else None
                    ),
                    destination_locator=destination_locator,
                )
            except ValueError as exc:
                raise ConnectorError(
                    TransferErrorCode.DESTINATION_CONFLICT,
                    "The destination is held for diagnostic reconciliation.",
                    retryable=False,
                    data_impact=DataImpact.UNCHANGED,
                ) from exc
            from app.services.pipeline_runs import require_destination_reconciled

            try:
                require_destination_reconciled(
                    db,
                    user_id=user.id,
                    provider=destination_provider,
                    destination=destination_locator,
                    connection_identity=active_destination_identity,
                )
            except ValueError as exc:
                raise ConnectorError(
                    TransferErrorCode.DESTINATION_CONFLICT,
                    str(exc),
                    retryable=False,
                    data_impact=DataImpact.UNCHANGED,
                ) from exc
        if (
            snapshot.source_provider == "databricks"
            or snapshot.destination_provider == "databricks"
        ):

            def require_current_databricks_generation(expected_generation: str) -> None:
                if session_factory is None:
                    from app.database import SessionLocal

                    revision_factory = SessionLocal
                else:
                    revision_factory = session_factory
                with revision_factory() as revision_db:
                    revision = revision_db.scalar(
                        select(UserSecret.updated_at).where(
                            UserSecret.user_id == user.id,
                            UserSecret.provider == "databricks",
                        )
                    )
                active_generation = (
                    revision.isoformat(timespec="microseconds") if revision is not None else ""
                )
                if not active_generation or active_generation != expected_generation:
                    raise ConnectorError(
                        TransferErrorCode.CREDENTIALS_STALE,
                        "The Databricks connection changed during this transfer. Reconnect and review the route before retrying.",
                        retryable=False,
                    )

            expected_generations = []
            if snapshot.source_provider == "databricks":
                expected_generations.append(
                    (source_credentials, getattr(snapshot.source, "connection_generation", ""))
                )
            if snapshot.destination_provider == "databricks":
                expected_generations.append(
                    (
                        destination_credentials,
                        getattr(snapshot.destination, "connection_generation", ""),
                    )
                )
            for credentials, expected_generation in expected_generations:
                credentials["_authorization_check"] = lambda generation=expected_generation: (
                    require_current_databricks_generation(generation)
                )
            for provider, credentials in (
                (snapshot.source_provider, source_credentials),
                (snapshot.destination_provider, destination_credentials),
            ):
                if provider == "databricks" and credentials.get("startup_policy") == "allow_start":

                    def request_databricks_start(
                        observed_state: str, *, bundle=credentials
                    ) -> dict[str, str]:
                        from app.services.databricks_compute import request_compute_start

                        return request_compute_start(
                            db,
                            settings=settings,
                            user=user,
                            credentials=bundle,
                            connector_resolver=connection_tester_for,
                            observed_state=observed_state,
                            pipeline_run=run,
                            lease_token=lease_token,
                            require_opt_in=True,
                        )

                    cast(dict[str, Any], credentials)["_startup_request"] = request_databricks_start
            if snapshot.destination_provider == "databricks":
                from app.services.databricks_publication import record_publication_event

                target_locator = snapshot.destination
                if not isinstance(target_locator, DatabricksTableLocator):
                    raise ConnectorError(
                        TransferErrorCode.SCHEMA_DRIFT,
                        "The Databricks publication target is invalid.",
                        retryable=False,
                    )
                target_generation = str(getattr(target_locator, "connection_generation", ""))

                def persist_databricks_publication(event: str, **facts: object) -> None:
                    if (
                        str(facts.get("run_id", "")) != run.id
                        or facts.get("target") != target_locator
                    ):
                        raise ConnectorError(
                            TransferErrorCode.SCHEMA_DRIFT,
                            "The Databricks publication target changed during this transfer.",
                            retryable=False,
                        )
                    rows_value = facts.get("rows")
                    bytes_value = facts.get("bytes_written")
                    error_value = facts.get("error")
                    record_publication_event(
                        db,
                        run_id=run.id,
                        lease_token=lease_token,
                        user_id=run.user_id,
                        locator=target_locator,
                        connection_generation=target_generation,
                        write_mode=snapshot.write_policy.kind,
                        event=event,
                        staging_name=str(facts.get("staging_name", "")),
                        rows=(
                            rows_value
                            if isinstance(rows_value, int) and not isinstance(rows_value, bool)
                            else 0
                        ),
                        bytes_written=(
                            bytes_value
                            if isinstance(bytes_value, int) and not isinstance(bytes_value, bool)
                            else 0
                        ),
                        error=error_value if isinstance(error_value, ConnectorError) else None,
                    )

                cast(dict[str, Any], destination_credentials)["_publication_event"] = (
                    persist_databricks_publication
                )
        execute_transfer(
            db,
            run=run,
            lease_token=lease_token,
            snapshot=snapshot,
            source_credentials=source_credentials,
            destination_credentials=destination_credentials,
            settings=settings,
            cancel_requested=lambda: (
                _cancel_flag(db, run_id)
                or _diagnostic_cancel_flag(db, run_id)
                or (stop_event is not None and stop_event.is_set())
            ),
            lease_lost=keeper.lost.is_set,
            source_resolver=source_reader_for,
            destination_resolver=destination_writer_for,
            diagnostic_limits=diagnostic_limits,
            diagnostic_authorization_check=diagnostic_authorization_check,
            diagnostic_create_only=smoke,
            diagnostic_matrix_fence=diagnostic_matrix_fence,
        )
    except ConnectorError as exc:
        db.rollback()
        failed = db.get(PipelineRun, run_id)
        if failed is None:
            return True
        try:
            if exc.code is TransferErrorCode.COMPUTE_NOT_READY:
                if exc.retryable and pipeline_runs.defer_run_for_databricks_compute(
                    db,
                    failed,
                    lease_token=lease_token,
                    settings=settings,
                ):
                    return True
                if not exc.retryable and failed.stage == "authenticate" and failed.loaded_rows == 0:
                    pipeline_runs.block_compute_readiness(
                        db,
                        failed,
                        lease_token=lease_token,
                        summary=str(exc),
                    )
                    return True
            pipeline_runs.fail_run(
                db,
                failed,
                code=exc.code,
                summary=str(exc),
                retryable=bool(exc.retryable),
                lease_token=lease_token,
                data_impact=exc.data_impact,
                provider_correlation_id=exc.provider_correlation_id,
                http_status=exc.http_status,
                sqlstate=exc.sqlstate,
                exception_type=type(exc).__name__,
            )
        except RunConflictError:
            log.warning(
                "pipeline lease was lost before failure could be recorded", extra={"run_id": run_id}
            )
    except RunConflictError:
        db.rollback()
        log.warning("pipeline worker stopped after losing its lease", extra={"run_id": run_id})
    except TRANSFER_FAILURES as exc:
        exception_type = type(exc).__name__
        log.error(
            "pipeline run %s failed unexpectedly (%s)",
            run_id,
            exception_type,
            extra={"exception_type": exception_type},
        )
        log_event(
            log,
            "pipeline.run.unexpected_failure",
            outcome="failed",
            run_id=run_id,
            reference_id=run_id,
            user_id=run.user_id,
            operation="transfer",
            exception_type=exception_type,
            traceback=safe_exception_traceback((type(exc), exc, exc.__traceback__)),
        )
        db.rollback()
        failed = db.get(PipelineRun, run_id)
        if failed is not None:
            try:
                pipeline_runs.fail_run(
                    db,
                    failed,
                    code=TransferErrorCode.INTERNAL_ERROR,
                    summary="The transfer failed unexpectedly.",
                    lease_token=lease_token,
                )
            except RunConflictError:
                log.warning(
                    "pipeline lease was lost before an unexpected failure could be recorded",
                    extra={"run_id": run_id},
                )
    finally:
        keeper.stop()
        try:
            _finish_diagnostic_scratch_resource(
                db,
                run_id=run_id,
                settings=settings,
                destination_credentials=destination_credentials,
            )
        except Exception as exc:
            log.warning(
                "Diagnostic scratch resource state could not be finalized (%s)",
                type(exc).__name__,
                extra={"run_id": run_id, "exception_type": type(exc).__name__},
            )
        clear_request_id()
    return True


def _prepare_diagnostic_scratch(
    db: Session,
    settings: Settings,
    *,
    run: PipelineRun,
    user: User,
    snapshot,
    source_credentials: dict[str, str],
    destination_credentials: dict[str, str],
) -> dict[str, int] | None:
    """Revalidate an accepted preview and claim its durable target hold before transfer."""
    from app.services.diagnostic_scratch import (
        require_current_preview,
        require_preview_matches_pipeline,
        scratch_approvals,
        transition_resource,
        validate_preview_credentials,
    )

    child = _diagnostic_child_for_pipeline(db, run)
    if child is None:
        return None
    if child.pipeline_run_id not in {None, run.id}:
        raise ConnectorError(
            TransferErrorCode.PERMISSION_DENIED,
            "The pipeline run does not match its diagnostic dispatch intent.",
            retryable=False,
        )
    suite = db.get(LiveDiagnosticRun, child.run_id)
    if child.preview_id is None:
        if child.check_key == "diagnostic.transfer.csv_postgres_smoke" or (
            suite is not None and suite.approval_digest is not None
        ):
            raise ConnectorError(
                TransferErrorCode.CREDENTIALS_STALE,
                "The accepted diagnostic preview is missing from this transfer.",
                retryable=False,
            )
        return None
    if suite is None or suite.user_id != user.id:
        raise ConnectorError(
            TransferErrorCode.PERMISSION_DENIED,
            "The accepted diagnostic preview is no longer available.",
            retryable=False,
        )
    try:
        preview = require_current_preview(
            db,
            preview_id=child.preview_id,
            user_id=user.id,
            settings=settings,
            allow_expired_linked_run=True,
        )
        approval = next(
            (
                item
                for item in scratch_approvals(settings)
                if item.approval_id == preview.approval_id
            ),
            None,
        )
        if approval is None:
            raise ValueError("The operator approval is unavailable.")
        if (
            preview.accepted_suite_id != suite.id
            or suite.approval_digest != preview.approval_digest
            or suite.credential_bindings_json != preview.bindings_json
        ):
            raise ValueError("The diagnostic suite binding changed.")
        definition = db.get(PipelineDefinition, run.pipeline_definition_id)
        if definition is None:
            raise ValueError("The diagnostic pipeline definition is unavailable.")
        require_preview_matches_pipeline(
            preview,
            approval=approval,
            user_id=user.id,
            source_provider=snapshot.source_provider,
            source_locator=snapshot.source.model_dump(mode="json", by_alias=True),
            destination_provider=snapshot.destination_provider,
            destination_locator=snapshot.destination.model_dump(mode="json", by_alias=True),
            write_mode=definition.write_mode,
            destination_create=definition.destination_create,
        )
        from app.services.diagnostic_smoke_fixture import (
            CHECK,
            SUITE,
            definition_id,
            fixture_policy,
            manifest_matches,
            validate_upload,
        )

        if child.check_key == CHECK:
            from app.domain.locators import CsvUploadLocator

            if (
                child.user_id != user.id
                or run.user_id != child.user_id
                or run.idempotency_token != child.idempotency_token
                or run.pipeline_definition_id != child.pipeline_definition_id
                or definition.diagnostic_suite_id != suite.id
                or definition.diagnostic_check_key != CHECK
                or suite.suite_version != SUITE
                or suite.mode != ("demo" if settings.is_demo_mode else "live")
                or not isinstance(snapshot.source, CsvUploadLocator)
                or snapshot.source_upload_id != snapshot.source.upload_id
                or snapshot.write_policy != fixture_policy()
                or snapshot.guardrail_actions
                or definition.id != definition_id(suite.id)
                or not manifest_matches(json.loads(preview.bindings_json))
            ):
                raise ValueError("The executable smoke fixture or policy changed.")
            validate_upload(db, suite_id=suite.id, user_id=user.id, locator=snapshot.source)
        validate_preview_credentials(
            preview,
            destination_credentials=destination_credentials,
            source_credentials=(source_credentials if snapshot.source_provider != "csv" else None),
        )
        resource = db.scalar(
            select(LiveDiagnosticResource).where(
                LiveDiagnosticResource.run_id == suite.id,
                LiveDiagnosticResource.check_key == child.check_key,
                LiveDiagnosticResource.preview_id == preview.id,
            )
        )
        if (
            resource is None
            or resource.approval_digest != preview.approval_digest
            or resource.resource_identity != preview.resource_identity
            or resource.state not in {"planned", "creating"}
        ):
            raise ValueError("The approved scratch target is not held by its resource ledger.")
        if resource.state == "planned":
            transition_resource(
                db,
                resource_id=resource.id,
                to_state="creating",
                cleanup_status="in_progress",
                expected_approval_digest=preview.approval_digest,
            )
        elif run.loaded_rows > 0:
            raise ValueError("This scratch target has an uncertain prior transfer attempt.")
        bindings = json.loads(preview.bindings_json)
        limits = bindings.get("limits")
        if (
            not isinstance(limits, dict)
            or type(limits.get("rows")) is not int
            or type(limits.get("bytes")) is not int
        ):
            raise ValueError("The accepted diagnostic transfer limits are invalid.")
        return {"rows": limits["rows"], "bytes": limits["bytes"]}
    except (LookupError, PermissionError, ValueError) as exc:
        raise ConnectorError(
            TransferErrorCode.CREDENTIALS_STALE,
            "The accepted diagnostic target or connection changed. Review the preview and run diagnostics again.",
            retryable=False,
        ) from exc


def _finish_diagnostic_scratch_resource(
    db: Session,
    *,
    run_id: str,
    settings: Settings,
    destination_credentials: dict[str, str],
) -> None:
    """Persist confirmed creation or preserve an unresolved cleanup/reconciliation hold."""
    from app.connectors.base import DiagnosticScratchCleaner
    from app.connectors.registry import destination_writer_for
    from app.services.diagnostic_scratch import (
        cleanup_tracked_resource,
        transition_resource,
    )
    from app.services.pipeline_runs import TERMINAL_STATUSES

    run = db.get(PipelineRun, run_id)
    child = _diagnostic_child_for_pipeline(db, run) if run is not None else None
    if child is None or child.preview_id is None or run is None:
        return
    from app.services.diagnostic_smoke_fixture import CHECK

    if child.check_key == CHECK or child.check_key.startswith("matrix."):
        # The supervisor settles readback and cleanup in order after terminal publication.
        return
    resource = db.scalar(
        select(LiveDiagnosticResource).where(
            LiveDiagnosticResource.run_id == child.run_id,
            LiveDiagnosticResource.check_key == child.check_key,
            LiveDiagnosticResource.preview_id == child.preview_id,
        )
    )
    if resource is None or resource.state not in {"planned", "creating"}:
        return
    preview = db.get(LiveDiagnosticPreview, child.preview_id)
    if preview is None or not preview.approval_digest:
        resource.state = "uncertain"
        resource.cleanup_status = "needs_reconciliation"
        db.commit()
        return
    if run.status == "succeeded":
        snapshot = parse_snapshot(run.definition_snapshot_json)
        try:
            manifest = json.loads(run.destination_manifest_json or "{}")
        except (TypeError, ValueError):
            manifest = {}
        writer = destination_writer_for(snapshot.destination_provider)
        manifest_identity = str(manifest.get("remote_id") or "")
        if isinstance(writer, DiagnosticScratchCleaner):
            observed_identity = writer.identify_diagnostic_target(
                destination_credentials, snapshot.destination
            )
            remote_identity = observed_identity if observed_identity == manifest_identity else ""
        else:
            remote_identity = manifest_identity
        if not remote_identity:
            transition_resource(
                db,
                resource_id=resource.id,
                to_state="uncertain",
                cleanup_status="needs_reconciliation",
                expected_approval_digest=preview.approval_digest,
            )
            return
        transition_resource(
            db,
            resource_id=resource.id,
            to_state="created",
            remote_identity=remote_identity,
            cleanup_status="pending",
            expected_approval_digest=preview.approval_digest,
        )
        bindings = json.loads(preview.bindings_json)
        cleanup_state = (
            "cleanup_due" if bindings.get("cleanup") == "automatic" else "manual_cleanup"
        )
        transition_resource(
            db,
            resource_id=resource.id,
            to_state=cleanup_state,
            cleanup_status="pending" if cleanup_state == "cleanup_due" else "manual_action",
            expected_approval_digest=preview.approval_digest,
        )
        if cleanup_state == "cleanup_due":
            cleanup_tracked_resource(
                db,
                resource_id=resource.id,
                user_id=preview.user_id,
                settings=settings,
                destination_credentials=destination_credentials,
                destination_secret_id=str(bindings["destination_secret_id"]),
                destination_revision=str(bindings["destination_revision"]),
                expected_approval_digest=preview.approval_digest,
            )
        return
    if run.status not in TERMINAL_STATUSES:
        return
    uncertain = (
        bool(run.reconciliation_required)
        or run.data_impact == DataImpact.UNCERTAIN.value
        or run.status == "failed_needs_reconciliation"
    )
    if uncertain:
        transition_resource(
            db,
            resource_id=resource.id,
            to_state="uncertain",
            cleanup_status="needs_reconciliation",
            expected_approval_digest=preview.approval_digest,
        )
    else:
        transition_resource(
            db,
            resource_id=resource.id,
            to_state="failed",
            cleanup_status="not_started",
            expected_approval_digest=preview.approval_digest,
        )


def _diagnostic_child_for_pipeline(db: Session, run: PipelineRun) -> LiveDiagnosticChild | None:
    """Resolve a diagnostic child during the enqueue/link commit window by its token."""
    child = db.scalar(
        select(LiveDiagnosticChild).where(LiveDiagnosticChild.pipeline_run_id == run.id)
    )
    if child is not None or not run.idempotency_token:
        return child
    return db.scalar(
        select(LiveDiagnosticChild).where(
            LiveDiagnosticChild.user_id == run.user_id,
            LiveDiagnosticChild.idempotency_token == run.idempotency_token,
        )
    )


def _credentials_for(db, settings, *, user, provider, snapshot) -> dict[str, str]:
    if not user.is_active:
        raise ConnectorError(
            TransferErrorCode.PERMISSION_DENIED,
            "The run owner account is disabled.",
            retryable=False,
        )
    if provider == "csv":
        from app.models import PipelineUpload

        upload_id = snapshot.source_upload_id or getattr(snapshot.source, "upload_id", "")
        upload = db.get(PipelineUpload, upload_id) if upload_id else None
        if upload is None or upload.user_id != user.id:
            raise ConnectorError(
                TransferErrorCode.SOURCE_NOT_FOUND, "The CSV upload is no longer available."
            )
        if upload.checksum_sha256 != getattr(
            snapshot.source, "checksum_sha256", upload.checksum_sha256
        ):
            raise ConnectorError(
                TransferErrorCode.SCHEMA_DRIFT, "The CSV upload checksum no longer matches."
            )
        from app.services.csv_uploads import inspection_from_upload

        try:
            inspection = inspection_from_upload(upload)
        except CsvTimestampPrecisionError as exc:
            raise UnsupportedCsvTimestampError(exc) from exc
        return {
            "content": upload.content.decode("utf-8") if isinstance(upload.content, bytes) else "",
            "delimiter": inspection.delimiter,
            "quote_char": inspection.quote_char,
            "skip_initial_space": str(inspection.skip_initial_space).lower(),
            "columns": json.dumps([column.name for column in inspection.columns]),
            "column_types": json.dumps([column.inferred_type for column in inspection.columns]),
            "column_timezones": json.dumps(
                [column.timezone_aware for column in inspection.columns]
            ),
            "column_decimal_specs": json.dumps(
                [
                    {
                        "precision": column.decimal_precision,
                        "scale": column.decimal_scale,
                    }
                    for column in inspection.columns
                ]
            ),
        }
    credentials = decrypt_user_credentials_for_run(db, settings, user=user, provider=provider)
    if provider == "databricks":
        revision = db.scalar(
            select(UserSecret.updated_at).where(
                UserSecret.user_id == user.id,
                UserSecret.provider == provider,
            )
        )
        active_generation = (
            revision.isoformat(timespec="microseconds") if revision is not None else ""
        )
        locators = []
        if snapshot.source_provider == provider:
            locators.append(snapshot.source)
        if snapshot.destination_provider == provider:
            locators.append(snapshot.destination)
        if not active_generation or any(
            getattr(locator, "connection_generation", "") != active_generation
            for locator in locators
        ):
            raise ConnectorError(
                TransferErrorCode.CREDENTIALS_STALE,
                "The Databricks connection changed after this pipeline was reviewed. Update the route and review its sensitive-data actions again.",
                retryable=False,
            )
        credentials["connection_generation"] = active_generation
    return credentials


def _cancel_flag(db: Session, run_id: str) -> bool:
    # ``db.get`` may return the worker's already-loaded PipelineRun from the
    # identity map. Cancellation is requested by a different transaction, so
    # read this one scalar directly from the database on every check.
    return (
        db.scalar(select(PipelineRun.cancel_requested_at).where(PipelineRun.id == run_id))
        is not None
    )


def _diagnostic_cancel_flag(db: Session, run_id: str) -> bool:
    from app.services.live_diagnostics import diagnostic_child_cancel_requested

    return diagnostic_child_cancel_requested(db, pipeline_run_id=run_id)
