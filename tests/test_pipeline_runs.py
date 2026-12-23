"""Durable run state machine, worker execution, and retention janitor."""

from __future__ import annotations

import json
import logging
import os
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock
from uuid import uuid4

import polars as pl
import pytest
from sqlalchemy import select

from app.api import delete_pipeline_api
from app.config import get_settings
from app.connectors.errors import TransferErrorCode
from app.connectors.locators import parse_snapshot
from app.database import SessionLocal
from app.domain.feedback import DataImpact
from app.models import (
    DatabricksPublication,
    LiveDiagnosticResource,
    LiveDiagnosticRun,
    PipelineDefinition,
    PipelineRun,
    PipelineRunEvent,
    PipelineRunStatus,
    User,
    utcnow,
)
from app.services.pipeline_runs import (
    ActiveRunError,
    _run_requires_reconciliation_review,
    append_event,
    cancel_claimed_run,
    claim_run,
    complete_run,
    enqueue_run,
    enqueue_run_result,
    fail_run,
    heartbeat,
    janitor,
    record_reconciliation_review,
    renew_lease,
    request_cancel,
    snapshot_from_definition,
)
from app.services.pipeline_state import RunConflictError
from app.services.pipelines import save_pipeline
from app.services.transfer_engine import _guardrail_hmac_key
from app.worker import _cancel_flag, process_one


def test_worker_blocks_later_page_foundry_pii_before_extract_or_destination_writes(
    access_app, demo_connections, monkeypatch
) -> None:
    from app.connectors.mss import MssConnector
    from app.connectors.registry import destination_writer_for as registry_destination_writer_for
    from app.database import SessionLocal
    from app.services.demo import DEMO_CONNECTION_CREDENTIALS
    from tests.simulators.foundry import FOUNDRY_DATASET, FOUNDRY_TOKEN, FoundrySimulator

    simulator = FoundrySimulator()
    simulator.marking_pages = {
        "": {"data": ["public"], "nextPageToken": "page-2"},
        "page-2": {"data": ["pii"], "nextPageToken": ""},
    }
    simulator.marking_details["public"] = {"name": "Public"}

    with simulator.serve():
        settings = get_settings().model_copy(update={"pipeline_sensitive_metadata_markers": "pii"})
        source = MssConnector(settings)
        destination = registry_destination_writer_for("postgres")
        source_extract_calls: list[bool] = []
        destination_prepare_calls: list[bool] = []
        destination_write_calls: list[bool] = []

        original_extract = source.extract
        original_prepare = destination.prepare_destination
        original_write = destination.write_batch

        def record_extract(*args, **kwargs):
            source_extract_calls.append(True)
            return original_extract(*args, **kwargs)

        def record_prepare(*args, **kwargs):
            destination_prepare_calls.append(True)
            return original_prepare(*args, **kwargs)

        def record_write(*args, **kwargs):
            destination_write_calls.append(True)
            return original_write(*args, **kwargs)

        monkeypatch.setattr(source, "extract", record_extract)
        monkeypatch.setattr(destination, "prepare_destination", record_prepare)
        monkeypatch.setattr(destination, "write_batch", record_write)
        monkeypatch.setattr("app.worker.source_reader_for", lambda _provider: source)
        monkeypatch.setattr("app.worker.destination_writer_for", lambda _provider: destination)

        def credentials_for(_db, _settings, *, provider, **_kwargs):
            if provider == "mss":
                return {
                    "endpoint": simulator.base_url,
                    "token": FOUNDRY_TOKEN,
                    "dataset_rid": FOUNDRY_DATASET,
                    "branch": "master",
                }
            return DEMO_CONNECTION_CREDENTIALS[provider]

        with SessionLocal() as db:
            user = db.scalar(select(User).where(User.email == "admin@example.gov"))
            assert user is not None
            pipeline = save_pipeline(
                db,
                user=user,
                name="Later page PII block",
                source_provider="mss",
                destination_provider="postgres",
                write_mode="append",
                available_providers={"mss", "postgres"},
                source_schema=FOUNDRY_DATASET,
                source_table="notes.csv",
                destination_schema="public",
                destination_table="later_page_pii_block",
            )
            run = enqueue_run(
                db,
                user=user,
                pipeline=pipeline,
                snapshot=snapshot_from_definition(pipeline),
            )
            run_id = run.id

        with SessionLocal() as db:
            assert (
                process_one(db, settings, run_id=run_id, credential_resolver=credentials_for)
                is True
            )

        with SessionLocal() as db:
            blocked = db.get(PipelineRun, run_id)
            assert blocked is not None
            assert blocked.status == PipelineRunStatus.BLOCKED.value
            assert blocked.error_code == "sensitive_data_guardrail_blocked"
            assert blocked.last_safe_stage == "guardrails"
            assert blocked.source_rows == 0
            assert blocked.loaded_rows == 0
            assert json.loads(blocked.guardrail_json or "{}")["outcome"] == "blocked"

        assert simulator.marking_requests == ["", "page-2"]
        assert source_extract_calls == []
        assert destination_prepare_calls == []
        assert destination_write_calls == []


def _polars_panic(marker: str) -> BaseException:
    # Polars panics do not inherit from Exception.
    return cast(BaseException, cast(Any, pl.exceptions.PanicException)(marker))


@pytest.mark.parametrize("failure", [RuntimeError, _polars_panic], ids=["exception", "panic"])
def test_worker_unexpected_failures_do_not_log_exception_values(
    access_app, caplog, monkeypatch, failure
):
    from app import worker

    marker = "AUDIT_SYNTHETIC_PRIVATE_CELL"
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == "admin@example.gov"))
        assert user is not None
        run = PipelineRun(
            user_id=user.id,
            status=PipelineRunStatus.QUEUED.value,
            definition_snapshot_json="{}",
        )
        db.add(run)
        db.commit()
        run_id = run.id

    monkeypatch.setattr(
        worker,
        "execute_transfer",
        Mock(side_effect=failure(marker)),
    )
    monkeypatch.setattr(worker, "parse_snapshot", Mock(return_value=Mock()))
    with caplog.at_level(logging.ERROR, logger="app.worker"):
        with SessionLocal() as db:
            assert process_one(
                db,
                get_settings(),
                run_id=run_id,
                credential_resolver=lambda *args, **kwargs: {},
            )

    assert marker not in caplog.text
    exception_type = type(failure(marker)).__name__
    assert exception_type in caplog.text
    assert any(getattr(record, "exception_type", "") == exception_type for record in caplog.records)
    with SessionLocal() as db:
        failed = db.get(PipelineRun, run_id)
        assert failed is not None
        assert failed.status == PipelineRunStatus.FAILED.value
        assert failed.error_summary == "The transfer failed unexpectedly."


@pytest.mark.parametrize(
    ("code", "impact"),
    [
        (TransferErrorCode.PARTIAL_WRITE, None),
        (TransferErrorCode.PUBLISH_UNCERTAIN, DataImpact.ROLLED_BACK),
    ],
)
def test_uncertain_publication_is_persisted_as_reconciliation_required(
    access_app, code, impact
) -> None:
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == "admin@example.gov"))
        assert user is not None
        run = PipelineRun(
            user_id=user.id,
            definition_snapshot_json="{}",
            status=PipelineRunStatus.LOADING.value,
            stage="loading",
            loaded_rows=0,
        )
        db.add(run)
        db.commit()
        fail_run(
            db,
            run,
            code=code,
            summary="The destination write was only partially acknowledged.",
            data_impact=impact,
        )

        assert run.status == PipelineRunStatus.FAILED_NEEDS_RECONCILIATION.value
        assert run.retryable is False
        facts = json.loads(run.verification_json or "{}")
        assert facts["data_impact"] == "uncertain"
        assert facts["reconciliation_required"] is True
        assert _run_requires_reconciliation_review(run)


@pytest.mark.parametrize("legacy_snapshot", [False, True])
@pytest.mark.parametrize("creates_table", [False, True])
def test_queued_run_preserves_hash_scope_and_creation_intent_after_pipeline_deletion(
    access_app, demo_connections, legacy_snapshot, creates_table
) -> None:
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == "admin@example.gov"))
        assert user is not None
        pipeline = save_pipeline(
            db,
            user=user,
            name="Queued transfer",
            source_provider="mss",
            destination_provider="postgres",
            write_mode="append",
            available_providers={"mss", "postgres"},
            source_schema="ri.foundry.main.dataset.demo-operations",
            source_table="mission_orders.parquet",
            destination_schema="public",
            destination_table="__new__" if creates_table else "mission_orders",
            destination_table_new="new_mission_orders" if creates_table else "",
        )
        snapshot = snapshot_from_definition(pipeline)
        run = enqueue_run(db, user=user, pipeline=pipeline, snapshot=snapshot)
        facts = json.loads(run.definition_snapshot_json)
        assert facts["pipeline_id"] == pipeline.id
        assert facts["write_policy"]["allow_create"] is creates_table
        if legacy_snapshot:
            facts.pop("pipeline_id")
            facts["write_policy"].pop("allow_create")
            run.definition_snapshot_json = json.dumps(facts)
            db.commit()
        scope_before = _guardrail_hmac_key(
            get_settings(), run, parse_snapshot(run.definition_snapshot_json)
        )

        delete_pipeline_api(pipeline.id, cast(Any, SimpleNamespace(user=user)), db)
        db.refresh(run)

        assert run.status == PipelineRunStatus.QUEUED.value
        assert run.pipeline_definition_id is None
        after = parse_snapshot(run.definition_snapshot_json)
        assert after.write_policy.model_dump()["allow_create"] is creates_table
        assert _guardrail_hmac_key(get_settings(), run, after) == scope_before


def _guardrail_review(*, clear: bool = False) -> dict[str, object]:
    return {
        "version": 1,
        "outcome": "clear" if clear else "pending",
        "execution_outcome": "not_started",
        "destination_outcome": "pending",
        "scan_complete": True,
        "scanned_rows": 2,
        "findings": []
        if clear
        else [
            {
                "detector": "ssn",
                "column": "ssn",
                "action": "remove",
                "outcome": "selected",
            }
        ],
        "actions": [] if clear else [{"detector": "ssn", "column": "ssn", "action": "remove"}],
    }


@pytest.mark.parametrize(
    (
        "clear",
        "source_rows",
        "loaded_rows",
        "stage",
        "code",
        "data_impact",
        "expected_outcome",
        "expected_execution",
        "expected_destination",
    ),
    [
        (
            False,
            0,
            0,
            "loading",
            TransferErrorCode.SCHEMA_DRIFT,
            None,
            "failed",
            "not_started",
            "unchanged",
        ),
        (
            True,
            0,
            0,
            "loading",
            TransferErrorCode.SCHEMA_DRIFT,
            None,
            "clear",
            "not_applicable",
            "unchanged",
        ),
        (
            False,
            1,
            1,
            "transfer",
            TransferErrorCode.PARTIAL_WRITE,
            DataImpact.ROLLED_BACK,
            "failed",
            "partial",
            "rolled_back",
        ),
        (
            False,
            2,
            1,
            "transfer",
            TransferErrorCode.PARTIAL_WRITE,
            None,
            "reconciliation_required",
            "completed",
            "reconciliation_required",
        ),
    ],
)
def test_fail_run_persists_guardrail_terminal_outcomes(
    access_app,
    clear,
    source_rows,
    loaded_rows,
    stage,
    code,
    data_impact,
    expected_outcome,
    expected_execution,
    expected_destination,
) -> None:
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == "admin@example.gov"))
        assert user is not None
        run = PipelineRun(
            user_id=user.id,
            definition_snapshot_json="{}",
            guardrail_json=json.dumps(_guardrail_review(clear=clear)),
            status=PipelineRunStatus.LOADING.value,
            stage=stage,
            source_rows=source_rows,
            loaded_rows=loaded_rows,
        )
        db.add(run)
        db.commit()

        fail_run(
            db,
            run,
            code=code,
            summary="Synthetic guardrail terminal-state failure.",
            data_impact=data_impact,
        )
        db.refresh(run)
        review = json.loads(run.guardrail_json or "{}")

        assert review["outcome"] == expected_outcome
        assert review["execution_outcome"] == expected_execution
        assert review["destination_outcome"] == expected_destination
        if not clear:
            assert review["findings"][0]["action"] == "remove"
            assert review["findings"][0]["outcome"] == "selected"


@pytest.mark.parametrize(
    (
        "clear",
        "source_rows",
        "loaded_rows",
        "stage",
        "data_impact",
        "expected_outcome",
        "expected_execution",
        "expected_destination",
    ),
    [
        (False, 0, 0, "loading", None, "cancelled", "not_started", "unchanged"),
        (True, 0, 0, "loading", None, "clear", "not_applicable", "unchanged"),
        (
            False,
            1,
            1,
            "transfer",
            DataImpact.ROLLED_BACK,
            "cancelled",
            "partial",
            "rolled_back",
        ),
        (
            False,
            2,
            1,
            "transfer",
            None,
            "reconciliation_required",
            "completed",
            "reconciliation_required",
        ),
    ],
)
def test_cancel_claimed_run_persists_guardrail_terminal_outcomes(
    access_app,
    clear,
    source_rows,
    loaded_rows,
    stage,
    data_impact,
    expected_outcome,
    expected_execution,
    expected_destination,
) -> None:
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == "admin@example.gov"))
        assert user is not None
        pipeline = save_pipeline(
            db,
            user=user,
            name="Guardrail terminal cancellation",
            source_provider="mss",
            destination_provider="postgres",
            write_mode="append",
            available_providers={"mss", "postgres"},
            source_schema="ri.foundry.main.dataset.demo-operations",
            source_table="mission_orders.parquet",
            destination_schema="public",
            destination_table="guardrail_terminal_cancellation",
        )
        run = PipelineRun(
            pipeline_definition_id=pipeline.id,
            user_id=user.id,
            definition_snapshot_json="{}",
            guardrail_json=json.dumps(_guardrail_review(clear=clear)),
            status=PipelineRunStatus.LOADING.value,
            stage=stage,
            lease_token="guardrail-lease",
            lease_expires_at=utcnow() + timedelta(minutes=2),
            source_rows=source_rows,
            loaded_rows=loaded_rows,
        )
        db.add(run)
        db.commit()

        cancel_claimed_run(
            db,
            run,
            lease_token="guardrail-lease",
            data_impact=data_impact,
        )
        db.refresh(run)
        review = json.loads(run.guardrail_json or "{}")

        assert review["outcome"] == expected_outcome
        assert review["execution_outcome"] == expected_execution
        assert review["destination_outcome"] == expected_destination
        if not clear:
            assert review["findings"][0]["action"] == "remove"
            assert review["findings"][0]["outcome"] == "selected"


def test_unknown_failure_after_destination_work_requires_reconciliation(access_app) -> None:
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == "admin@example.gov"))
        assert user is not None
        run = PipelineRun(
            user_id=user.id,
            definition_snapshot_json="{}",
            status=PipelineRunStatus.LOADING.value,
            stage="transfer",
            loaded_rows=1,
        )
        db.add(run)
        db.commit()

        fail_run(db, run, code="future_provider_failure", summary="future failure", retryable=True)

        assert run.status == PipelineRunStatus.FAILED_NEEDS_RECONCILIATION.value
        assert run.reconciliation_required is True
        assert run.data_impact == "uncertain"
        assert run.retryable is False


def test_completion_impact_matches_provider_verification_level(access_app) -> None:
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == "admin@example.gov"))
        assert user is not None
        run = PipelineRun(
            user_id=user.id,
            definition_snapshot_json="{}",
            status=PipelineRunStatus.VERIFYING.value,
            stage="verify",
            lease_token="lease-1",
        )
        db.add(run)
        db.commit()

        complete_run(
            db,
            run,
            lease_token="lease-1",
            verification={"verification_level": "local_manifest"},
        )

        assert run.status == PipelineRunStatus.SUCCEEDED.value
        assert run.data_impact == "changed"


def test_uncertain_cancellation_is_reviewable_and_blocks_enqueue(
    access_app, demo_connections
) -> None:
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == "admin@example.gov"))
        assert user is not None
        pipeline = save_pipeline(
            db,
            user=user,
            name="Uncertain cancellation gate",
            source_provider="mss",
            destination_provider="postgres",
            write_mode="append",
            available_providers={"mss", "postgres"},
            source_schema="ri.foundry.main.dataset.demo-operations",
            source_table="mission_orders.parquet",
            destination_schema="public",
            destination_table="uncertain_cancellation",
        )
        run = PipelineRun(
            user_id=user.id,
            pipeline_definition_id=pipeline.id,
            definition_snapshot_json=snapshot_from_definition(pipeline).model_dump_json(),
            status=PipelineRunStatus.LOADING.value,
            stage="transfer",
            lease_token="lease-1",
            loaded_rows=1,
        )
        db.add(run)
        db.commit()

        cancel_claimed_run(db, run, lease_token="lease-1")
        assert run.status == PipelineRunStatus.FAILED_NEEDS_RECONCILIATION.value
        assert run.reconciliation_required is True
        assert run.last_safe_stage == "transfer"

        with pytest.raises(ValueError, match="reconciliation review"):
            enqueue_run(
                db,
                user=user,
                pipeline=pipeline,
                snapshot=snapshot_from_definition(pipeline),
            )

        record_reconciliation_review(db, user=user, run_id=run.id)
        retry = enqueue_run(
            db,
            user=user,
            pipeline=pipeline,
            snapshot=snapshot_from_definition(pipeline),
        )
        assert retry.parent_run_id == run.id
        assert retry.attempt == 2

        follow_up = enqueue_run(
            db,
            user=user,
            pipeline=pipeline,
            snapshot=snapshot_from_definition(pipeline),
        )
        assert follow_up.parent_run_id is None
        assert follow_up.attempt == 1


def test_stale_preload_worker_cancellation_persists_safe_facts(access_app) -> None:
    settings = get_settings()
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == "admin@example.gov"))
        assert user is not None
        run = PipelineRun(
            user_id=user.id,
            definition_snapshot_json="{}",
            status=PipelineRunStatus.EXTRACTING.value,
            stage="inspect",
            lease_token="stale-lease",
            lease_expires_at=utcnow() - timedelta(seconds=1),
            cancel_requested_at=utcnow(),
        )
        db.add(run)
        db.commit()

        assert (
            claim_run(
                db,
                worker_id="recovery-worker",
                lease_seconds=settings.pipeline_lease_seconds,
                run_id=run.id,
            )
            is None
        )
        db.refresh(run)

        assert run.status == PipelineRunStatus.CANCELLED.value
        assert run.data_impact == "unchanged"
        assert run.reconciliation_required is False
        assert run.last_safe_stage == "inspect"
        assert run.error_code == TransferErrorCode.CANCELLED_BY_USER.value
        facts = json.loads(run.verification_json or "{}")
        assert facts["data_impact"] == "unchanged"
        assert facts["reconciliation_required"] is False
        assert facts["last_safe_stage"] == "inspect"
        assert _run_requires_reconciliation_review(run) is False
        event = db.scalar(
            select(PipelineRunEvent)
            .where(PipelineRunEvent.run_id == run.id)
            .order_by(PipelineRunEvent.sequence.desc())
        )
        assert event is not None
        assert event.stage == "cancelled"
        assert "cancelled before destination writes" in event.message


def test_legacy_failed_run_with_loaded_rows_blocks_enqueue(access_app, demo_connections) -> None:
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == "admin@example.gov"))
        assert user is not None
        pipeline = save_pipeline(
            db,
            user=user,
            name="Legacy failed gate",
            source_provider="mss",
            destination_provider="postgres",
            write_mode="append",
            available_providers={"mss", "postgres"},
            source_schema="ri.foundry.main.dataset.demo-operations",
            source_table="mission_orders.parquet",
            destination_schema="public",
            destination_table="legacy_failed_gate",
        )
        run = PipelineRun(
            user_id=user.id,
            pipeline_definition_id=pipeline.id,
            definition_snapshot_json=snapshot_from_definition(pipeline).model_dump_json(),
            status=PipelineRunStatus.FAILED.value,
            stage="failed",
            loaded_rows=4,
            reconciliation_required=True,
        )
        db.add(run)
        db.commit()

        with pytest.raises(ValueError, match="reconciliation review"):
            enqueue_run(
                db,
                user=user,
                pipeline=pipeline,
                snapshot=snapshot_from_definition(pipeline),
            )


def test_malformed_legacy_safety_facts_block_reconciliation_review() -> None:
    run = cast(
        PipelineRun,
        SimpleNamespace(
            status=PipelineRunStatus.FAILED.value,
            reconciliation_required=False,
            data_impact=None,
            verification_json="{not-json",
        ),
    )

    assert _run_requires_reconciliation_review(run) is True


def test_worker_cancellation_check_reads_changes_from_another_session(access_app) -> None:
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == "admin@example.gov"))
        assert user is not None
        run = PipelineRun(
            user_id=user.id,
            definition_snapshot_json="{}",
            status=PipelineRunStatus.EXTRACTING.value,
            stage="inspect",
        )
        db.add(run)
        db.commit()
        run_id = run.id

    with SessionLocal() as worker_db:
        # Load the run first to reproduce the worker identity-map state.
        assert worker_db.get(PipelineRun, run_id) is not None
        with SessionLocal() as request_db:
            request_user = request_db.get(User, user.id)
            assert request_user is not None
            request_cancel(request_db, user=request_user, run_id=run_id)
        assert _cancel_flag(worker_db, run_id)


@pytest.mark.parametrize("access_app", ["sqlite", "postgres"], indirect=True)
def test_cancel_rechecks_status_after_worker_claims_queued_run(access_app, monkeypatch) -> None:
    from app.services import pipeline_runs

    with SessionLocal() as db:
        owner = db.scalar(select(User).where(User.email == "admin@example.gov"))
        assert owner is not None
        queued = PipelineRun(user_id=owner.id, definition_snapshot_json="{}")
        db.add(queued)
        db.commit()
        assert queued.status == "queued"
        real_owned_run = pipeline_runs.owned_run

        def claim_after_read(*args, **kwargs):
            run = real_owned_run(*args, **kwargs)
            with SessionLocal() as worker_db:
                claim = claim_run(worker_db, worker_id="worker", lease_seconds=60, run_id=run.id)
                assert claim is not None
            return run

        monkeypatch.setattr(pipeline_runs, "owned_run", claim_after_read)
        run = request_cancel(db, user=owner, run_id=queued.id)
        assert run.status == "validating"
        assert run.lease_token and run.cancel_requested_at
        assert run.worker_id == "worker"
        events = db.scalars(
            select(PipelineRunEvent)
            .where(PipelineRunEvent.run_id == run.id)
            .order_by(PipelineRunEvent.sequence)
        ).all()
        assert [event.message for event in events] == [
            "Worker claimed the run.",
            "Cancellation requested.",
        ]


def test_worker_cannot_claim_a_run_cancelled_after_selection(access_app, monkeypatch) -> None:
    from app.services import pipeline_runs

    with SessionLocal() as db:
        owner = db.scalar(select(User).where(User.email == "admin@example.gov"))
        assert owner is not None
        queued = PipelineRun(user_id=owner.id, definition_snapshot_json="{}")
        db.add(queued)
        db.commit()
        run_id = queued.id
        real_execute_dml = pipeline_runs.execute_dml

        def cancel_before_claim_write(session, statement):
            monkeypatch.setattr(pipeline_runs, "execute_dml", real_execute_dml)
            with SessionLocal() as request_db:
                request_owner = request_db.get(User, owner.id)
                assert request_owner is not None
                assert request_cancel(request_db, user=request_owner, run_id=run_id).status == (
                    "cancelled"
                )
            return real_execute_dml(session, statement)

        monkeypatch.setattr(pipeline_runs, "execute_dml", cancel_before_claim_write)
        assert claim_run(db, worker_id="worker", lease_seconds=60, run_id=run_id) is None
        db.refresh(queued)
        assert queued.status == "cancelled"
        assert queued.lease_token is None


def test_lease_renewal_is_atomic_and_stale_identity_map_is_rejected(access_app) -> None:
    settings = get_settings()
    with SessionLocal() as worker_db:
        user = worker_db.scalar(select(User).where(User.email == "admin@example.gov"))
        assert user is not None
        queued = PipelineRun(
            user_id=user.id,
            definition_snapshot_json="{}",
            status=PipelineRunStatus.QUEUED.value,
            stage="queued",
        )
        worker_db.add(queued)
        worker_db.commit()
        claimed = claim_run(
            worker_db,
            worker_id="worker-a",
            lease_seconds=settings.pipeline_lease_seconds,
            run_id=queued.id,
        )
        assert claimed is not None
        run, token = claimed

        with SessionLocal() as heartbeat_db:
            assert renew_lease(
                heartbeat_db,
                run_id=run.id,
                lease_token=token,
                lease_seconds=settings.pipeline_lease_seconds,
            )
            replacement = heartbeat_db.get(PipelineRun, run.id)
            assert replacement is not None
            replacement.lease_token = "worker-b-token"
            heartbeat_db.commit()

        with pytest.raises(RunConflictError):
            heartbeat(
                worker_db,
                run,
                lease_token=token,
                lease_seconds=settings.pipeline_lease_seconds,
            )


def test_reconciliation_review_is_recorded_without_clearing_safety_state(access_app) -> None:
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == "admin@example.gov"))
        assert user is not None
        run = PipelineRun(
            user_id=user.id,
            definition_snapshot_json="{}",
            status=PipelineRunStatus.FAILED_NEEDS_RECONCILIATION.value,
            stage="reconcile",
        )
        db.add(run)
        db.commit()
        run_id = run.id
        reviewed = record_reconciliation_review(db, user=user, run_id=run_id)
        verification = json.loads(reviewed.verification_json or "{}")
        assert reviewed.status == PipelineRunStatus.FAILED_NEEDS_RECONCILIATION.value
        assert verification["reconciliation_reviewed_at"]
        events = list(
            db.scalars(select(PipelineRunEvent).where(PipelineRunEvent.run_id == run_id)).all()
        )
        assert any("reconciliation review" in event.message.casefold() for event in events)


def test_janitor_purges_expired_events_and_terminal_runs(access_app, tmp_path) -> None:
    settings = get_settings()
    original_events = settings.pipeline_event_retention_days
    original_runs = settings.pipeline_run_retention_days
    original_spool = settings.pipeline_spool_root
    settings.pipeline_event_retention_days = 1
    settings.pipeline_run_retention_days = 1
    settings.pipeline_spool_root = str(tmp_path)
    stale = utcnow() - timedelta(days=40)
    expired_id = str(uuid4())
    stale_chunks = tmp_path / f"{expired_id}.chunks"
    stale_chunks.mkdir()
    (stale_chunks / "00000001.parquet").write_bytes(b"stale")
    old_timestamp = stale.timestamp()
    os.utime(stale_chunks, (old_timestamp, old_timestamp))
    stale_parquet = tmp_path / f"{expired_id}.snappy.parquet"
    unrelated_file = tmp_path / "notes.txt"
    unrelated_parquet = tmp_path / "archived_export.snappy.parquet"
    unrelated_chunks = tmp_path / "other.chunks"
    unrelated_chunks.mkdir()
    for path in (stale_parquet, unrelated_file, unrelated_parquet):
        path.touch()
    for path in (stale_parquet, unrelated_file, unrelated_parquet, unrelated_chunks):
        os.utime(path, (old_timestamp, old_timestamp))
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == "admin@example.gov"))
        assert user is not None
        run = PipelineRun(
            id=expired_id,
            user_id=user.id,
            definition_snapshot_json="{}",
            status=PipelineRunStatus.SUCCEEDED.value,
            stage="verify",
            finished_at=stale,
        )
        protected = PipelineRun(
            user_id=user.id,
            definition_snapshot_json="{}",
            status=PipelineRunStatus.FAILED_NEEDS_RECONCILIATION.value,
            stage="reconcile",
            finished_at=stale,
            reconciliation_required=True,
            data_impact="uncertain",
        )
        db.add(run)
        db.add(protected)
        active = PipelineRun(user_id=user.id, definition_snapshot_json="{}", status="loading")
        db.add(active)
        db.flush()
        active_spool = tmp_path / f"{active.id}.snappy.parquet"
        active_spool.touch()
        os.utime(active_spool, (old_timestamp, old_timestamp))
        db.add(
            PipelineRunEvent(
                run_id=run.id,
                sequence=1,
                occurred_at=stale,
                message="old event",
            )
        )
        db.add(
            PipelineRunEvent(
                run_id=protected.id,
                sequence=1,
                occurred_at=stale,
                message="reconciliation evidence",
            )
        )
        db.commit()
        run_id = run.id
        protected_id = protected.id
    with SessionLocal() as db:
        counts = janitor(db, settings)
        assert counts["events"] >= 1
        assert counts["runs"] >= 1
        assert counts["spool_files"] == 2
        assert not stale_chunks.exists()
        assert not stale_parquet.exists()
        assert unrelated_file.exists()
        assert unrelated_parquet.exists()
        assert unrelated_chunks.exists()
        assert active_spool.exists()
        assert db.get(PipelineRun, run_id) is None
        assert db.get(PipelineRun, protected_id) is not None
        assert (
            db.scalar(select(PipelineRunEvent).where(PipelineRunEvent.run_id == protected_id))
            is not None
        )
    settings.pipeline_event_retention_days = original_events
    settings.pipeline_run_retention_days = original_runs
    settings.pipeline_spool_root = original_spool


def test_janitor_continues_past_undeletable_spool_artifacts(
    access_app, tmp_path, monkeypatch, caplog
) -> None:
    denied_directory = tmp_path / f"{uuid4()}.chunks"
    denied_file = tmp_path / f"{uuid4()}.snappy.parquet"
    expired_directory = tmp_path / f"{uuid4()}.chunks"
    expired_file = tmp_path / f"{uuid4()}.snappy.parquet"
    for directory in (denied_directory, expired_directory):
        directory.mkdir()
    for file in (denied_file, expired_file):
        file.touch()

    entries = [denied_directory, denied_file, expired_directory, expired_file]
    expired_at = (utcnow() - timedelta(days=40)).replace(tzinfo=UTC).timestamp()
    for entry in entries:
        os.utime(entry, (expired_at, expired_at))

    real_iterdir = Path.iterdir
    real_rmtree = shutil.rmtree
    real_unlink = Path.unlink

    def spool_entries(path):
        return iter(entries) if path == tmp_path else real_iterdir(path)

    def deny_one_directory(path, *args, **kwargs):
        if path == denied_directory:
            raise PermissionError("directory deletion denied")
        return real_rmtree(path, *args, **kwargs)

    def deny_one_file(path, *args, **kwargs):
        if path == denied_file:
            raise PermissionError("file deletion denied")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "iterdir", spool_entries)
    monkeypatch.setattr(shutil, "rmtree", deny_one_directory)
    monkeypatch.setattr(Path, "unlink", deny_one_file)
    settings = get_settings().model_copy(
        update={"pipeline_spool_root": str(tmp_path), "pipeline_event_retention_days": 1}
    )
    with SessionLocal() as db:
        assert janitor(db, settings)["spool_files"] == 2

    assert denied_directory.is_dir()
    assert denied_file.is_file()
    assert not expired_directory.exists()
    assert not expired_file.exists()
    for denied in (denied_directory, denied_file):
        assert f"Could not remove spool artifact {denied.name} (PermissionError)" in caplog.text


@pytest.mark.parametrize(
    ("publication_state", "run_status", "active_fence", "reviewed", "protected"),
    [
        (
            "uncertain",
            PipelineRunStatus.FAILED_NEEDS_RECONCILIATION.value,
            True,
            False,
            True,
        ),
        (
            "uncertain",
            PipelineRunStatus.FAILED_NEEDS_RECONCILIATION.value,
            True,
            True,
            True,
        ),
        ("cleanup_pending", PipelineRunStatus.SUCCEEDED.value, False, False, True),
        ("complete", PipelineRunStatus.SUCCEEDED.value, False, False, False),
        ("unchanged", PipelineRunStatus.SUCCEEDED.value, False, False, False),
    ],
)
def test_janitor_retains_unresolved_databricks_publications(
    access_app, make_user, publication_state, run_status, active_fence, reviewed, protected
) -> None:
    settings = get_settings()
    original_events = settings.pipeline_event_retention_days
    original_runs = settings.pipeline_run_retention_days
    original_spool = settings.pipeline_spool_root
    settings.pipeline_event_retention_days = 1
    settings.pipeline_run_retention_days = 1
    settings.pipeline_spool_root = ""
    stale = utcnow() - timedelta(days=40)
    owner = make_user("retention.audit@example.gov")
    with SessionLocal() as db:
        run = PipelineRun(
            user_id=owner.id,
            definition_snapshot_json="{}",
            status=run_status,
            stage=(
                "reconcile"
                if run_status == PipelineRunStatus.FAILED_NEEDS_RECONCILIATION.value
                else "verify"
            ),
            finished_at=stale,
            created_at=stale,
            queued_at=stale,
            started_at=stale,
            next_event_sequence=1,
            reconciliation_required=(
                run_status == PipelineRunStatus.FAILED_NEEDS_RECONCILIATION.value
            ),
            data_impact=(
                "uncertain"
                if run_status == PipelineRunStatus.FAILED_NEEDS_RECONCILIATION.value
                else "verified"
                if run_status == PipelineRunStatus.SUCCEEDED.value
                else "changed"
            ),
        )
        db.add(run)
        db.flush()
        run_id = run.id
        target_key = "b" * 64
        db.add(
            DatabricksPublication(
                run_id=run_id,
                user_id=owner.id,
                workspace_id="a" * 64,
                connection_generation="retention-test",
                target_key=target_key,
                active_target_key=target_key if active_fence else None,
                target_locator_json="{}",
                write_mode="databricks_append",
                staging_name="private.staging.retention_test",
                state=publication_state,
                submission_id=run_id,
                created_at=stale,
                updated_at=stale,
                submitted_at=stale if publication_state == "uncertain" else None,
                confirmed_at=(
                    stale if publication_state in {"cleanup_pending", "complete"} else None
                ),
            )
        )
        db.add(
            PipelineRunEvent(
                run_id=run_id,
                sequence=1,
                occurred_at=stale,
                message="publication recovery evidence",
            )
        )
        db.commit()
        if reviewed:
            record_reconciliation_review(db, user=owner, run_id=run_id)

    with SessionLocal() as db:
        counts = janitor(db, settings)
        assert counts["runs"] == (0 if protected else 1)
        assert counts["events"] == (0 if protected else 1)
        assert (db.get(PipelineRun, run_id) is not None) is protected
        assert (db.get(DatabricksPublication, run_id) is not None) is protected
        old_event = db.scalar(
            select(PipelineRunEvent).where(
                PipelineRunEvent.run_id == run_id,
                PipelineRunEvent.sequence == 1,
            )
        )
        assert (old_event is not None) is protected

    settings.pipeline_event_retention_days = original_events
    settings.pipeline_run_retention_days = original_runs
    settings.pipeline_spool_root = original_spool


def test_process_one_is_idle_when_queue_is_empty(access_app) -> None:
    with SessionLocal() as db:
        assert process_one(db, get_settings()) is False


def test_event_sequences_are_atomic_across_sessions(access_app) -> None:
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == "admin@example.gov"))
        assert user is not None
        run = PipelineRun(
            user_id=user.id,
            definition_snapshot_json="{}",
            status=PipelineRunStatus.QUEUED.value,
            stage="queued",
        )
        db.add(run)
        db.commit()
        run_id = run.id

    barrier = threading.Barrier(2)

    def record(message: str) -> int:
        with SessionLocal() as db:
            current = db.get(PipelineRun, run_id)
            assert current is not None
            barrier.wait()
            event = append_event(db, current, message)
            db.commit()
            return event.sequence

    with ThreadPoolExecutor(max_workers=2) as executor:
        sequences = list(executor.map(record, ("worker event", "cancel event")))

    assert sorted(sequences) == [1, 2]
    with SessionLocal() as db:
        current = db.get(PipelineRun, run_id)
        assert current is not None
        assert current.next_event_sequence == 2


def test_idempotent_enqueue_is_atomic_across_sessions(access_app, demo_connections) -> None:
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == "admin@example.gov"))
        assert user is not None
        pipeline = save_pipeline(
            db,
            user=user,
            name="Concurrent enqueue",
            source_provider="mss",
            destination_provider="postgres",
            write_mode="append",
            available_providers={"mss", "postgres"},
            source_schema="ri.foundry.main.dataset.demo-operations",
            source_table="mission_orders.parquet",
            destination_schema="public",
            destination_table="mission_orders",
        )
        user_id = user.id
        pipeline_id = pipeline.id

    barrier = threading.Barrier(2)

    def enqueue() -> str:
        with SessionLocal() as db:
            user = db.get(User, user_id)
            pipeline = db.get(PipelineDefinition, pipeline_id)
            assert user is not None and pipeline is not None
            snapshot = snapshot_from_definition(pipeline)
            barrier.wait()
            return enqueue_run(
                db,
                user=user,
                pipeline=pipeline,
                snapshot=snapshot,
                idempotency_token="same-request",
            ).id

    with ThreadPoolExecutor(max_workers=2) as executor:
        run_ids = list(executor.map(lambda _index: enqueue(), range(2)))

    assert len(set(run_ids)) == 1
    with SessionLocal() as db:
        runs = list(
            db.scalars(
                select(PipelineRun).where(PipelineRun.idempotency_token == "same-request")
            ).all()
        )
        events = list(
            db.scalars(select(PipelineRunEvent).where(PipelineRunEvent.run_id == run_ids[0])).all()
        )
        assert len(runs) == 1
        assert [event.message for event in events] == ["Run queued."]


@pytest.mark.parametrize("access_app", ["sqlite", "postgres"], indirect=True)
def test_simultaneous_submissions_queue_one_unconfirmed_run(access_app, demo_connections) -> None:
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == "admin@example.gov"))
        assert user is not None
        pipeline = save_pipeline(
            db,
            user=user,
            name="Two sessions",
            source_provider="mss",
            destination_provider="postgres",
            write_mode="append",
            available_providers={"mss", "postgres"},
            source_schema="ri.foundry.main.dataset.demo-operations",
            source_table="mission_orders.parquet",
            destination_schema="public",
            destination_table="mission_orders",
        )
        user_id, pipeline_id = user.id, pipeline.id

    sessions = 4
    barrier = threading.Barrier(sessions)

    def submit(index: int) -> str:
        with SessionLocal() as db:
            user = db.get(User, user_id)
            pipeline = db.get(PipelineDefinition, pipeline_id)
            assert user is not None and pipeline is not None
            snapshot = snapshot_from_definition(pipeline)
            barrier.wait()
            try:
                enqueue_run_result(
                    db,
                    user=user,
                    pipeline=pipeline,
                    snapshot=snapshot,
                    idempotency_token=f"session-{index}-submission",
                    browser_submission=True,
                    allow_concurrent=False,
                )
            except ActiveRunError:
                return "refused"
            return "queued"

    with ThreadPoolExecutor(max_workers=sessions) as executor:
        outcomes = list(executor.map(submit, range(sessions)))

    assert sorted(outcomes) == ["queued"] + ["refused"] * (sessions - 1)
    with SessionLocal() as db:
        runs = db.scalars(
            select(PipelineRun).where(PipelineRun.pipeline_definition_id == pipeline_id)
        ).all()
        assert len(runs) == 1


def test_unresolved_destination_outcome_matches_connection_across_owners(
    access_app, demo_connections, make_user
) -> None:
    from app.config import get_settings
    from app.services.demo import DEMO_CONNECTION_CREDENTIALS
    from app.services.destination_identity import destination_connection_identity
    from app.services.live_diagnostics import (
        diagnostic_target_identity,
        diagnostic_target_identity_for,
    )
    from app.services.secrets import store_user_credentials

    other_user = make_user("other-owner@example.gov")
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == "admin@example.gov"))
        assert user is not None
        pipeline = save_pipeline(
            db,
            user=user,
            name="Owner destination guard",
            source_provider="mss",
            destination_provider="postgres",
            write_mode="append",
            available_providers={"mss", "postgres"},
            source_schema="ri.foundry.main.dataset.demo-operations",
            source_table="mission_orders.parquet",
            destination_schema="public",
            destination_table="owner_scoped_target",
        )
        same_owner_uncertain_pipeline = save_pipeline(
            db,
            user=user,
            name="Older destination connection",
            source_provider="mss",
            destination_provider="postgres",
            write_mode="append",
            available_providers={"mss", "postgres"},
            source_schema="ri.foundry.main.dataset.demo-operations",
            source_table="mission_orders.parquet",
            destination_schema="public",
            destination_table="owner_scoped_target",
        )
        other_pipeline = save_pipeline(
            db,
            user=other_user,
            name="Other owner destination guard",
            source_provider="mss",
            destination_provider="postgres",
            write_mode="append",
            available_providers={"mss", "postgres"},
            source_schema="ri.foundry.main.dataset.demo-operations",
            source_table="mission_orders.parquet",
            destination_schema="public",
            destination_table="owner_scoped_target",
        )
        old_connection_identity = destination_connection_identity(
            db, user_id=user.id, provider="postgres"
        )
        assert old_connection_identity is not None
        db.add(
            PipelineRun(
                user_id=other_user.id,
                pipeline_definition_id=other_pipeline.id,
                definition_snapshot_json=snapshot_from_definition(other_pipeline).model_dump_json(),
                destination_connection_identity=old_connection_identity,
                status=PipelineRunStatus.FAILED_NEEDS_RECONCILIATION.value,
                stage="reconciliation",
                reconciliation_required=True,
            )
        )
        db.commit()

        uncertain_runs = db.scalars(
            select(PipelineRun).where(
                PipelineRun.status == PipelineRunStatus.FAILED_NEEDS_RECONCILIATION.value
            )
        ).all()
        assert len(uncertain_runs) == 1
        assert all(
            run.destination_connection_identity == old_connection_identity for run in uncertain_runs
        )
        assert all(
            diagnostic_target_identity_for(
                json.loads(run.definition_snapshot_json)["destination_provider"],
                json.loads(run.definition_snapshot_json)["destination"],
            )
            == diagnostic_target_identity(pipeline)
            for run in uncertain_runs
        )

        with pytest.raises(ValueError, match="unresolved transfer outcome"):
            enqueue_run(
                db,
                user=user,
                pipeline=pipeline,
                snapshot=snapshot_from_definition(pipeline),
            )

        db.add(
            PipelineRun(
                user_id=user.id,
                pipeline_definition_id=same_owner_uncertain_pipeline.id,
                definition_snapshot_json=snapshot_from_definition(
                    same_owner_uncertain_pipeline
                ).model_dump_json(),
                destination_connection_identity=old_connection_identity,
                status=PipelineRunStatus.FAILED_NEEDS_RECONCILIATION.value,
                stage="reconciliation",
                reconciliation_required=True,
            )
        )
        db.commit()

        changed_credentials = dict(DEMO_CONNECTION_CREDENTIALS["postgres"])
        changed_credentials["host"] = "other-postgres.demo.invalid"
        store_user_credentials(
            db,
            get_settings(),
            user=user,
            provider="postgres",
            credentials=changed_credentials,
        )

        queued = enqueue_run(
            db,
            user=user,
            pipeline=pipeline,
            snapshot=snapshot_from_definition(pipeline),
        )
        assert queued.status == PipelineRunStatus.QUEUED.value
        assert queued.destination_connection_identity is not None
        assert queued.destination_connection_identity != old_connection_identity


def test_worker_rechecks_cross_admin_diagnostic_hold_before_transfer(
    access_app, demo_connections, make_user, monkeypatch
) -> None:
    from app.services.demo import DEMO_CONNECTION_CREDENTIALS
    from app.services.live_diagnostics import (
        diagnostic_resource_identity_for,
        diagnostic_target_identity_for,
    )
    from app.worker import process_one

    other_user = make_user("diagnostic-hold-owner@example.gov")
    transfer = Mock()
    monkeypatch.setattr("app.worker.execute_transfer", transfer)
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == "admin@example.gov"))
        assert user is not None
        pipeline = save_pipeline(
            db,
            user=user,
            name="Queued before diagnostic hold",
            source_provider="mss",
            destination_provider="postgres",
            write_mode="append",
            available_providers={"mss", "postgres"},
            source_schema="ri.foundry.main.dataset.demo-operations",
            source_table="mission_orders.parquet",
            destination_schema="public",
            destination_table="queued_then_held",
        )
        run = enqueue_run(
            db,
            user=user,
            pipeline=pipeline,
            snapshot=snapshot_from_definition(pipeline),
        )
        run_id = run.id
        assert run.destination_connection_identity is not None
        target = json.loads(pipeline.destination_locator_json)
        resource_identity = diagnostic_resource_identity_for(
            "postgres", target, run.destination_connection_identity
        )
        diagnostic_run = LiveDiagnosticRun(
            user_id=other_user.id,
            status="completed_with_failures",
            suite_version="readiness-v1",
        )
        db.add(diagnostic_run)
        db.flush()
        db.add(
            LiveDiagnosticResource(
                run_id=diagnostic_run.id,
                check_key="diagnostic.transfer.synthetic",
                provider="postgres",
                resource_kind="table",
                resource_intent="fixture",
                resource_identity=resource_identity,
                state="uncertain",
            )
        )
        db.commit()
        from app.services.live_diagnostics import require_diagnostic_target_available

        with pytest.raises(ValueError, match="held for reconciliation"):
            require_diagnostic_target_available(
                db,
                user_id=user.id,
                provider="postgres",
                resource_identity=resource_identity,
                legacy_resource_identity=diagnostic_target_identity_for("postgres", target),
            )

    with SessionLocal() as db:
        assert process_one(
            db,
            get_settings(),
            run_id=run_id,
            credential_resolver=lambda _db, _settings, *, provider, **_kwargs: (
                DEMO_CONNECTION_CREDENTIALS[provider]
            ),
        )

    transfer.assert_not_called()
    with SessionLocal() as db:
        blocked = db.get(PipelineRun, run_id)
        assert blocked is not None
        assert blocked.status == PipelineRunStatus.FAILED.value
        assert blocked.error_code == TransferErrorCode.DESTINATION_CONFLICT.value
        assert blocked.data_impact == DataImpact.UNCHANGED.value


def test_worker_does_not_claim_queued_run_when_owner_disabled(access_app, make_user) -> None:
    owner = make_user("disabled@example.gov")
    with SessionLocal() as db:
        user = db.get(User, owner.id)
        assert user is not None
        run = PipelineRun(user_id=user.id, definition_snapshot_json="{}")
        db.add(run)
        db.commit()
        user.status = "disabled"
        user.security_version += 1
        db.commit()
        assert not process_one(
            db,
            get_settings(),
            run_id=run.id,
            credential_resolver=lambda *args, **kwargs: pytest.fail(
                "Disabled owner requested credentials"
            ),
        )
        db.refresh(run)
        assert run.status == "queued"
        assert run.loaded_rows == 0
        assert run.lease_token is None
