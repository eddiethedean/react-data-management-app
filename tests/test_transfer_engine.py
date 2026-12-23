"""Transfer-engine commit-boundary and reconciliation coverage."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from typing import Any, LiteralString, cast
from unittest.mock import Mock

import polars as pl
import pytest
from sqlalchemy import text

from app import worker
from app.config import Settings, get_settings
from app.connectors.base import (
    AbortResult,
    BatchWriteResult,
    ColumnSchema,
    ConnectionHealth,
    Credentials,
    DestinationManifest,
    DestinationWriter,
    LoadSession,
    ObjectSchema,
    ProviderCapabilities,
    SourceReader,
    TransferBatch,
)
from app.connectors.errors import ConnectorError, TransferErrorCode
from app.connectors.locators import (
    DefinitionSnapshot,
    FoundryDatasetFilesLocator,
    Locator,
    PostgresAppendPolicy,
    PostgresReplacePolicy,
    PostgresUpsertPolicy,
    WritePolicy,
    postgres_table,
)
from app.connectors.postgres import PostgresConnector
from app.connectors.postgres import connect as connect_postgres
from app.database import SessionLocal
from app.domain.feedback import DataImpact
from app.domain.pipelines.guardrails import GuardrailAction
from app.models import PipelineDefinition, PipelineRun
from app.services import transfer_engine
from app.services.pipeline_preflight import project_guardrail_schema, read_only_pipeline_preflight
from tests.postgres_support import connector_settings


@pytest.mark.parametrize(
    ("provider_type", "expected"),
    [
        ("timestamp without time zone", "timestamp"),
        ("Datetime(time_unit='us', time_zone=None)", "timestamp"),
        ("timestamp with time zone", "timestamptz"),
        ("Datetime(time_unit='us', time_zone='UTC')", "timestamptz"),
    ],
)
def test_normalized_source_type_matches_postgres_and_polars_timestamps(
    provider_type: str, expected: str
) -> None:
    assert transfer_engine._normalized_source_type(provider_type) == expected


def _settings(**values: object) -> Settings:
    values.setdefault("pipeline_spool_root", None)
    values.setdefault("api_token_active_key_id", "test")
    values.setdefault("api_token_key_ring", {"test": b"k" * 32})
    return cast(Settings, SimpleNamespace(**values))


def _run(run_id: str) -> PipelineRun:
    return cast(PipelineRun, SimpleNamespace(id=run_id, user_id="user-1"))


def _snapshot_with_policy(write_policy: WritePolicy) -> DefinitionSnapshot:
    return DefinitionSnapshot(
        name="reconciliation",
        source_provider="mss",
        destination_provider="postgres",
        source=FoundryDatasetFilesLocator(
            dataset_rid="ri.foundry.main.dataset.example",
            branch="master",
            file_paths=["source.parquet"],
        ),
        destination=postgres_table("public", "events"),
        write_policy=write_policy,
    )


def test_run_readiness_projects_saved_hash_and_remove_actions() -> None:
    schema = ObjectSchema(
        locator=postgres_table("ops", "events"),
        columns=(
            ColumnSchema(name="id", data_type="Int64"),
            ColumnSchema(name="ssn", data_type="Int64"),
            ColumnSchema(name="email", data_type="Int64"),
        ),
    )
    projected = project_guardrail_schema(
        schema,
        [
            GuardrailAction(detector="ssn", column="ssn", action="remove"),
            GuardrailAction(detector="foundry_metadata", column="email", action="hash"),
        ],
    )

    assert [(column.name, column.data_type) for column in projected.columns] == [
        ("id", "Int64"),
        ("email", "String"),
    ]
    assert projected.removed_columns == ("ssn",)


@pytest.mark.parametrize("detector", ["ssn", "foundry_metadata"])
@pytest.mark.parametrize("action", ["hash", "remove"])
def test_run_readiness_honors_saved_actions_without_a_current_match(detector, action) -> None:
    schema = ObjectSchema(
        locator=postgres_table("ops", "events"),
        columns=(
            ColumnSchema(name="id", data_type="Int64"),
            ColumnSchema(name="ssn", data_type="Int64"),
        ),
    )
    snapshot = _snapshot_with_policy(PostgresAppendPolicy()).model_copy(
        update={
            "guardrail_actions": [GuardrailAction(detector=detector, column="ssn", action=action)]
        }
    )
    catalog = Mock()
    catalog.preflight_source.return_value = schema
    catalog.scan_sensitive_content.return_value = []
    expected_columns = [("id", "Int64")]
    if action == "hash":
        expected_columns.append(("ssn", "String"))

    def accept_only_transformed_schema(provider, locator, source_schema, policy):
        if [
            (column.name, column.data_type) for column in source_schema.columns
        ] != expected_columns:
            raise ConnectorError(
                TransferErrorCode.SCHEMA_DRIFT,
                "Destination requires the saved guardrail projection.",
            )

    catalog.preflight_destination.side_effect = accept_only_transformed_schema
    read_only_pipeline_preflight(catalog, snapshot, None)
    catalog.preflight_destination.assert_called_once()
    # Full content scanning belongs to the worker's encrypted pre-write stage.
    catalog.scan_sensitive_content.assert_not_called()


class _Source:
    capabilities = ProviderCapabilities(
        provider="mss",
        label="MSS",
        technology="test",
        mark="MSS",
        source=True,
        destination=False,
        object_model="file",
        write_modes=(),
        namespaces_label="Dataset",
        objects_label="File",
    )

    def test_connection(self, credentials: Credentials) -> ConnectionHealth:
        return ConnectionHealth(status="connected", message="ok", latency_ms=0)

    def inspect_object(self, credentials: Credentials, locator: Locator) -> ObjectSchema:
        return ObjectSchema(locator=locator, columns=(ColumnSchema(name="id", data_type="Int64"),))

    def extract(
        self,
        credentials: Credentials,
        locator: Locator,
        *,
        batch_rows: int,
        batch_bytes: int,
    ) -> Iterator[TransferBatch]:
        frame = pl.DataFrame({"id": [1]})
        yield TransferBatch(
            frame=frame,
            row_count=1,
            byte_count=int(frame.estimated_size()),
            sequence=1,
        )


class _Destination:
    capabilities = ProviderCapabilities(
        provider="postgres",
        label="PostgreSQL",
        technology="test",
        mark="PG",
        source=False,
        destination=True,
        object_model="table",
        write_modes=("append",),
        namespaces_label="Schema",
        objects_label="Table",
    )

    def __init__(self) -> None:
        self.committed = False
        self.aborted = False

    def test_connection(self, credentials: Credentials) -> ConnectionHealth:
        return ConnectionHealth(status="connected", message="ok", latency_ms=0)

    def inspect_object(self, credentials: Credentials, locator: Locator) -> ObjectSchema:
        return ObjectSchema(locator=locator, columns=(ColumnSchema(name="id", data_type="Int64"),))

    def count_rows(self, credentials: Credentials, locator: Locator) -> int:
        return 1 if self.committed else 0

    def prepare_destination(
        self,
        credentials: Credentials,
        locator: Locator,
        schema: ObjectSchema,
        write_policy: WritePolicy,
        *,
        run_id: str,
    ) -> LoadSession:
        return LoadSession(locator=locator, write_policy=write_policy, columns=("id",))

    def write_batch(self, load_session: LoadSession, batch: TransferBatch) -> BatchWriteResult:
        return BatchWriteResult(
            rows_acknowledged=batch.row_count, bytes_acknowledged=batch.byte_count
        )

    def finalize(self, load_session: LoadSession) -> DestinationManifest:
        self.committed = True
        return DestinationManifest(locator=load_session.locator, rows=1, bytes=8)

    def abort(self, load_session: LoadSession) -> AbortResult:
        self.aborted = True
        return AbortResult.ROLLED_BACK


class _CapabilityDisabledSource(_Source):
    capabilities = replace(_Source.capabilities, source=False)


class _CapabilityDisabledDestination(_Destination):
    capabilities = replace(_Destination.capabilities, destination=False)


class _WriteOnlyDestination(_Destination):
    capabilities = replace(
        _Destination.capabilities,
        schema_inspection=False,
        exact_row_counts=False,
    )


class _EmptySource(_Source):
    def inspect_object(self, credentials: Credentials, locator: Locator) -> ObjectSchema:
        return ObjectSchema(locator=locator, columns=())

    def extract(
        self,
        credentials: Credentials,
        locator: Locator,
        *,
        batch_rows: int,
        batch_bytes: int,
    ) -> Iterator[TransferBatch]:
        yield from ()


class _EmptyDestination(_Destination):
    def finalize(self, load_session: LoadSession) -> DestinationManifest:
        self.committed = True
        return DestinationManifest(locator=load_session.locator, rows=0, bytes=0)


def test_append_reconciliation_downgrades_aggregate_delta_changed_by_concurrent_writer() -> None:
    destination = _Destination()

    level, error, facts = transfer_engine._reconcile_write_result(
        _snapshot_with_policy(PostgresAppendPolicy()),
        source_rows=5,
        manifest=DestinationManifest(locator=postgres_table("public", "events"), rows=5, bytes=0),
        destination_rows_before=10,
        destination_rows_after=16,
        destination=destination,
    )

    assert level == "provider_write_count"
    assert error is None
    assert facts["verification_limitation"] == "aggregate_count_changed_during_transfer"


def test_append_reconciliation_still_flags_a_short_manifest() -> None:
    level, error, facts = transfer_engine._reconcile_write_result(
        _snapshot_with_policy(PostgresAppendPolicy()),
        source_rows=5,
        manifest=DestinationManifest(locator=postgres_table("public", "events"), rows=4, bytes=0),
        destination_rows_before=10,
        destination_rows_after=14,
        destination=_Destination(),
    )

    assert level == "provider_write_count"
    assert error is not None
    assert facts["expected_rows"] == 5


def test_replace_reconciliation_requires_exact_final_table_count() -> None:
    snapshot = _snapshot_with_policy(PostgresReplacePolicy())
    manifest = DestinationManifest(locator=postgres_table("public", "events"), rows=2, bytes=0)

    exact_level, exact_error, _ = transfer_engine._reconcile_write_result(
        snapshot,
        source_rows=2,
        manifest=manifest,
        destination_rows_before=8,
        destination_rows_after=2,
        destination=_Destination(),
    )
    mismatch_level, mismatch_error, _ = transfer_engine._reconcile_write_result(
        snapshot,
        source_rows=2,
        manifest=manifest,
        destination_rows_before=8,
        destination_rows_after=3,
        destination=_Destination(),
    )

    assert exact_level == "exact"
    assert exact_error is None
    assert mismatch_level == "provider_write_count"
    assert mismatch_error is not None


def test_upsert_reconciliation_covers_ignored_and_updated_rows() -> None:
    snapshot = _snapshot_with_policy(PostgresUpsertPolicy(conflict_columns=["id"]))
    ignored_level, ignored_error, _ = transfer_engine._reconcile_write_result(
        snapshot,
        source_rows=4,
        manifest=DestinationManifest(locator=postgres_table("public", "events"), rows=2, bytes=0),
        destination_rows_before=10,
        destination_rows_after=12,
        destination=_Destination(),
    )
    updated_level, updated_error, _ = transfer_engine._reconcile_write_result(
        snapshot,
        source_rows=4,
        manifest=DestinationManifest(
            locator=postgres_table("public", "events"),
            rows=3,
            bytes=0,
            details={"expected_rows": "3"},
        ),
        destination_rows_before=10,
        destination_rows_after=12,
        destination=_Destination(),
    )

    assert ignored_level == "provider_write_count"
    assert ignored_error is None
    assert updated_level == "exact"
    assert updated_error is None


def test_kept_findings_are_resolved_without_a_transform() -> None:
    findings: list[dict[str, object]] = [
        {"detector": "ssn", "column": name, "count": 2, "review_key": "a" * 64}
        for name in ("order_id", "changed_id", "ssn", "other")
    ]
    effective, resolved = transfer_engine._effective_actions(
        findings,
        [
            GuardrailAction(detector="ssn", column="order_id", action="keep", review_key="a" * 64),
            GuardrailAction(
                detector="ssn", column="changed_id", action="keep", review_key="b" * 64
            ),
            GuardrailAction(detector="ssn", column="ssn", action="hash"),
        ],
    )

    assert effective == {"ssn": "hash"}
    assert [finding["action"] for finding in resolved] == ["keep", None, "hash", None]
    assert [bool(finding.get("review_changed")) for finding in resolved] == [
        False,
        True,
        False,
        False,
    ]

    schema = ObjectSchema(
        locator=postgres_table("ops", "events"),
        columns=(ColumnSchema(name="order_id", data_type="Int64"),),
    )
    kept = GuardrailAction(detector="ssn", column="order_id", action="keep", review_key="a" * 64)
    assert project_guardrail_schema(schema, [kept]).columns == schema.columns


@pytest.mark.parametrize(
    ("demo", "environment", "expected"),
    [(True, "development", [0.7]), (True, "test", []), (False, "production", [])],
)
def test_demo_stage_pause_uses_injected_sleeper(demo, environment, expected) -> None:
    calls: list[float] = []
    settings = _settings(is_demo_mode=demo, app_env=environment)

    transfer_engine._demo_stage_pause(settings, sleeper=calls.append)

    assert calls == expected


def test_destination_cleanup_does_not_log_exception_values(caplog) -> None:
    marker = "AUDIT_SYNTHETIC_PRIVATE_CELL"

    class FailingDestination:
        def abort(self, session) -> None:
            raise RuntimeError(marker)

    transfer_engine._abort_quietly(FailingDestination(), object())

    assert marker not in caplog.text
    assert "RuntimeError" in caplog.text


@pytest.mark.parametrize(("loaded", "result"), [(3, False), (0, AbortResult.UNCERTAIN)])
def test_failed_destination_abort_marks_cancelled_run_uncertain(
    monkeypatch, loaded, result
) -> None:
    captured: dict[str, object] = {}

    class UncertainDestination:
        def abort(self, session):
            return result

    monkeypatch.setattr(
        transfer_engine.pipeline_runs,
        "cancel_claimed_run",
        lambda *args, **kwargs: captured.update(kwargs),
    )
    transfer_engine._cancel_after_abort(
        object(),
        cast(PipelineRun, SimpleNamespace(loaded_rows=loaded)),
        lease_token="lease",
        destination=UncertainDestination(),
        session=object(),
    )

    assert str(captured["data_impact"]) == "uncertain"


def test_missing_abort_result_is_treated_as_uncertain() -> None:
    class LegacyDestination:
        def abort(self, session):
            return None

    assert transfer_engine._abort_quietly(LegacyDestination(), object()) == AbortResult.UNCERTAIN


def test_run_history_keeps_native_postgres_source_types(monkeypatch) -> None:
    class NativeSource(_Source):
        def inspect_object(self, credentials: Credentials, locator: Locator) -> ObjectSchema:
            return ObjectSchema(
                locator=locator,
                columns=(
                    ColumnSchema(name="id", data_type="uuid"),
                    ColumnSchema(name="price", data_type="money"),
                ),
            )

        def extract(
            self, credentials: Credentials, locator: Locator, *, batch_rows: int, batch_bytes: int
        ) -> Iterator[TransferBatch]:
            frame = pl.DataFrame({"id": ["6f1c1f0e"], "price": ["1.50"]})
            yield TransferBatch(frame, 1, int(frame.estimated_size()), 1)

    class CapturingDestination(_Destination):
        prepared: ObjectSchema | None = None

        def prepare_destination(
            self,
            credentials: Credentials,
            locator: Locator,
            schema: ObjectSchema,
            write_policy: WritePolicy,
            *,
            run_id: str,
        ) -> LoadSession:
            self.prepared = schema
            return LoadSession(locator=locator, write_policy=write_policy, columns=("id", "price"))

    destination = CapturingDestination()
    completed: dict[str, Any] = {}
    monkeypatch.setattr(transfer_engine, "route_allowed", lambda *_args: True)
    monkeypatch.setattr(transfer_engine, "writer_enabled", lambda provider, **kwargs: True)
    for name in (
        "heartbeat",
        "transition",
        "add_counters",
        "append_event",
        "record_guardrail_review",
    ):
        monkeypatch.setattr(transfer_engine.pipeline_runs, name, lambda *args, **kwargs: None)
    monkeypatch.setattr(
        transfer_engine.pipeline_runs,
        "complete_run",
        lambda *args, **kwargs: completed.update(kwargs),
    )
    transfer_engine.execute_transfer(
        Mock(),
        run=_run("native-types"),
        lease_token="lease",
        snapshot=_snapshot_with_policy(PostgresAppendPolicy()).model_copy(
            update={"source_provider": "postgres", "source": postgres_table("ops", "events")}
        ),
        source_credentials={},
        destination_credentials={},
        settings=_settings(
            is_demo_mode=True,
            app_env="test",
            pipeline_lease_seconds=120,
            pipeline_batch_rows=100,
            pipeline_batch_target_bytes=1_048_576,
            pipeline_max_run_seconds=60,
            pipeline_max_source_bytes=1_048_576,
            pipeline_max_spool_bytes=1_048_576,
        ),
        cancel_requested=lambda: False,
        source_resolver=lambda _provider: NativeSource(),
        destination_resolver=lambda _provider: destination,
    )

    def types(columns) -> list[str]:
        return [column["data_type"] for column in columns]

    assert types(completed["source_manifest"]["schema"]["columns"]) == ["uuid", "money"]
    assert destination.prepared is not None
    assert [column.data_type for column in destination.prepared.columns] == ["text", "money"]


@pytest.mark.postgres
def test_source_array_precision_change_during_the_scan_stops_the_run(
    postgres_credentials, monkeypatch
) -> None:
    def execute(statement: LiteralString) -> list[tuple[Any, ...]]:
        with connect_postgres(postgres_credentials, connector_settings()) as conn:
            cursor = conn.execute(statement)
            return cursor.fetchall() if cursor.description else []

    execute("CREATE TABLE public.rates_source (rates NUMERIC(10, 1)[])")
    execute("CREATE TABLE public.events (rates NUMERIC(10, 1)[])")

    class WidenedSource(PostgresConnector):
        def extract(self, *args, **kwargs) -> Iterator[TransferBatch]:
            execute("ALTER TABLE public.rates_source ALTER COLUMN rates TYPE NUMERIC(10, 2)[]")
            execute("INSERT INTO public.rates_source VALUES ('{1.55}')")
            return super().extract(*args, **kwargs)

    monkeypatch.setattr(transfer_engine, "route_allowed", lambda *_args: True)
    monkeypatch.setattr(transfer_engine, "writer_enabled", lambda provider, **kwargs: True)
    for name in ("heartbeat", "transition", "add_counters", "append_event", "complete_run"):
        monkeypatch.setattr(transfer_engine.pipeline_runs, name, lambda *args, **kwargs: None)
    monkeypatch.setattr(
        transfer_engine.pipeline_runs, "record_guardrail_review", lambda *args, **kwargs: None
    )

    with pytest.raises(ConnectorError, match="schema changed during the scan") as raised:
        transfer_engine.execute_transfer(
            Mock(),
            run=_run("6f1c1f0e-7f0a-4c55-9d8c-0a1b2c3d4e5f"),
            lease_token="lease",
            snapshot=_snapshot_with_policy(PostgresAppendPolicy()).model_copy(
                update={
                    "source_provider": "postgres",
                    "source": postgres_table("public", "rates_source"),
                }
            ),
            source_credentials=postgres_credentials,
            destination_credentials=postgres_credentials,
            settings=_settings(
                is_demo_mode=True,
                app_env="test",
                pipeline_lease_seconds=120,
                pipeline_batch_rows=100,
                pipeline_batch_target_bytes=1_048_576,
                pipeline_max_run_seconds=60,
                pipeline_max_source_bytes=1_048_576,
                pipeline_max_spool_bytes=1_048_576,
            ),
            cancel_requested=lambda: False,
            source_resolver=lambda _provider: WidenedSource(connector_settings()),
            destination_resolver=lambda _provider: PostgresConnector(connector_settings()),
        )

    assert raised.value.code == TransferErrorCode.SCHEMA_DRIFT
    assert execute("SELECT rates FROM public.events") == []


def test_polars_panic_rolls_back_the_open_destination(monkeypatch) -> None:
    class PanickingDestination(_Destination):
        def write_batch(self, load_session: LoadSession, batch: TransferBatch) -> BatchWriteResult:
            # Polars panics do not inherit from Exception.
            raise cast(Any, pl.exceptions.PanicException)("synthetic panic")

    destination = PanickingDestination()
    monkeypatch.setattr(transfer_engine, "route_allowed", lambda *_args: True)
    monkeypatch.setattr(transfer_engine, "writer_enabled", lambda provider, **kwargs: True)
    for name in (
        "heartbeat",
        "transition",
        "add_counters",
        "append_event",
        "record_guardrail_review",
    ):
        monkeypatch.setattr(transfer_engine.pipeline_runs, name, lambda *args, **kwargs: None)

    with pytest.raises(ConnectorError) as raised:
        transfer_engine.execute_transfer(
            Mock(),
            run=_run("panic-run"),
            lease_token="lease",
            snapshot=_snapshot_with_policy(PostgresAppendPolicy()),
            source_credentials={},
            destination_credentials={},
            settings=_settings(
                is_demo_mode=True,
                app_env="test",
                pipeline_lease_seconds=120,
                pipeline_batch_rows=100,
                pipeline_batch_target_bytes=1_048_576,
                pipeline_max_run_seconds=60,
                pipeline_max_source_bytes=1_048_576,
                pipeline_max_spool_bytes=1_048_576,
            ),
            cancel_requested=lambda: False,
            source_resolver=lambda _provider: _Source(),
            destination_resolver=lambda _provider: destination,
        )

    assert destination.aborted
    assert raised.value.data_impact == DataImpact.ROLLED_BACK


@pytest.mark.parametrize("acknowledged", [True, False])
def test_failure_at_destination_commit_requires_reconciliation(monkeypatch, acknowledged) -> None:
    source = _Source()
    destination = _Destination()
    monkeypatch.setattr(transfer_engine, "route_allowed", lambda *_args: True)
    monkeypatch.setattr(transfer_engine, "writer_enabled", lambda provider, **kwargs: True)
    monkeypatch.setattr(transfer_engine.pipeline_runs, "heartbeat", lambda *args, **kwargs: None)
    monkeypatch.setattr(transfer_engine.pipeline_runs, "transition", lambda *args, **kwargs: None)
    monkeypatch.setattr(transfer_engine.pipeline_runs, "add_counters", lambda *args, **kwargs: None)
    monkeypatch.setattr(transfer_engine.pipeline_runs, "append_event", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        transfer_engine.pipeline_runs, "record_guardrail_review", lambda *args, **kwargs: None
    )

    def fail_persistence(*args, **kwargs):
        raise RuntimeError("application database unavailable")

    if not acknowledged:
        original_finalize = destination.finalize

        def lose_acknowledgment(session):
            original_finalize(session)
            raise ConnectorError(TransferErrorCode.PUBLISH_UNCERTAIN, "Commit reply was lost.")

        monkeypatch.setattr(destination, "finalize", lose_acknowledgment)
    monkeypatch.setattr(transfer_engine.pipeline_runs, "complete_run", fail_persistence)
    snapshot = DefinitionSnapshot(
        name="commit boundary",
        source_provider="mss",
        destination_provider="postgres",
        source=FoundryDatasetFilesLocator(
            dataset_rid="ri.foundry.main.dataset.example",
            branch="master",
            file_paths=["source.parquet"],
        ),
        destination=postgres_table("public", "events"),
        write_policy=PostgresAppendPolicy(),
    )
    settings = _settings(
        is_demo_mode=False,
        app_env="test",
        pipeline_lease_seconds=120,
        pipeline_batch_rows=1_000,
        pipeline_batch_target_bytes=1_048_576,
        pipeline_max_run_seconds=60,
        pipeline_max_source_bytes=1_048_576,
        pipeline_max_spool_bytes=1_048_576,
    )

    with pytest.raises(ConnectorError) as excinfo:
        transfer_engine.execute_transfer(
            Mock(),
            run=_run("run-1"),
            lease_token="lease-1",
            snapshot=snapshot,
            source_credentials={},
            destination_credentials={},
            settings=settings,
            cancel_requested=lambda: False,
            source_resolver=lambda provider: source,
            destination_resolver=lambda provider: destination,
        )

    assert destination.committed is True
    assert destination.aborted is True
    assert excinfo.value.code == TransferErrorCode.PUBLISH_UNCERTAIN
    if not acknowledged:
        assert excinfo.value.data_impact == DataImpact.UNCERTAIN


def test_uncertain_destination_cleanup_promotes_original_failure_to_reconciliation(
    monkeypatch,
) -> None:
    source = _Source()

    class UncertainDestination(_Destination):
        def write_batch(self, load_session: LoadSession, batch: TransferBatch) -> BatchWriteResult:
            raise ConnectorError(
                TransferErrorCode.SCHEMA_DRIFT,
                "Synthetic staging failure.",
                retryable=False,
            )

        def abort(self, load_session: LoadSession) -> AbortResult:
            self.aborted = True
            return AbortResult.UNCERTAIN

    destination = UncertainDestination()
    monkeypatch.setattr(transfer_engine, "route_allowed", lambda *_args: True)
    monkeypatch.setattr(transfer_engine, "writer_enabled", lambda provider, **kwargs: True)
    monkeypatch.setattr(transfer_engine.pipeline_runs, "heartbeat", lambda *args, **kwargs: None)
    monkeypatch.setattr(transfer_engine.pipeline_runs, "transition", lambda *args, **kwargs: None)
    monkeypatch.setattr(transfer_engine.pipeline_runs, "add_counters", lambda *args, **kwargs: None)
    monkeypatch.setattr(transfer_engine.pipeline_runs, "append_event", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        transfer_engine.pipeline_runs, "record_guardrail_review", lambda *args, **kwargs: None
    )

    snapshot = DefinitionSnapshot(
        name="uncertain cleanup",
        source_provider="mss",
        destination_provider="postgres",
        source=FoundryDatasetFilesLocator(
            dataset_rid="ri.foundry.main.dataset.example",
            branch="master",
            file_paths=["source.parquet"],
        ),
        destination=postgres_table("public", "events"),
        write_policy=PostgresAppendPolicy(),
    )
    settings = _settings(
        is_demo_mode=False,
        app_env="test",
        pipeline_lease_seconds=120,
        pipeline_batch_rows=1_000,
        pipeline_batch_target_bytes=1_048_576,
        pipeline_max_run_seconds=60,
        pipeline_max_source_bytes=1_048_576,
        pipeline_max_spool_bytes=1_048_576,
    )

    with pytest.raises(ConnectorError) as excinfo:
        transfer_engine.execute_transfer(
            Mock(),
            run=_run("run-uncertain-cleanup"),
            lease_token="lease-1",
            snapshot=snapshot,
            source_credentials={},
            destination_credentials={},
            settings=settings,
            cancel_requested=lambda: False,
            source_resolver=lambda provider: source,
            destination_resolver=lambda provider: destination,
        )

    assert destination.aborted is True
    assert excinfo.value.code == TransferErrorCode.PUBLISH_UNCERTAIN


def test_execution_rechecks_route_policy_before_connector_access(monkeypatch) -> None:
    monkeypatch.setattr(transfer_engine, "route_allowed", lambda *_args: False)
    source_resolver = Mock(side_effect=AssertionError("source resolver must not run"))
    destination_resolver = Mock(side_effect=AssertionError("destination resolver must not run"))
    snapshot = DefinitionSnapshot(
        name="disabled route",
        source_provider="mss",
        destination_provider="postgres",
        source=FoundryDatasetFilesLocator(
            dataset_rid="ri.foundry.main.dataset.example",
            branch="master",
            file_paths=["source.parquet"],
        ),
        destination=postgres_table("public", "events"),
        write_policy=PostgresAppendPolicy(),
    )

    with pytest.raises(ConnectorError) as excinfo:
        transfer_engine.execute_transfer(
            Mock(),
            run=_run("run-disabled"),
            lease_token="lease-disabled",
            snapshot=snapshot,
            source_credentials={},
            destination_credentials={},
            settings=_settings(is_demo_mode=False),
            cancel_requested=lambda: False,
            source_resolver=source_resolver,
            destination_resolver=destination_resolver,
        )

    assert excinfo.value.code == TransferErrorCode.PERMISSION_DENIED
    source_resolver.assert_not_called()
    destination_resolver.assert_not_called()


@pytest.mark.parametrize("is_demo_mode", [False, True])
def test_execution_binds_default_writer_policy_to_supplied_settings(
    monkeypatch, is_demo_mode: bool
) -> None:
    source = _Source()
    destination = _Destination()
    supplied_settings = _settings(is_demo_mode=is_demo_mode)
    observed_settings: list[object] = []

    def writer_policy(provider: str, *, settings=None) -> bool:
        observed_settings.append(settings)
        return False

    monkeypatch.setattr(transfer_engine, "route_allowed", lambda *_args: True)
    monkeypatch.setattr(transfer_engine, "writer_enabled", writer_policy)

    snapshot = DefinitionSnapshot(
        name="settings-bound writer policy",
        source_provider="mss",
        destination_provider="postgres",
        source=FoundryDatasetFilesLocator(
            dataset_rid="ri.foundry.main.dataset.example",
            branch="master",
            file_paths=["source.parquet"],
        ),
        destination=postgres_table("public", "events"),
        write_policy=PostgresAppendPolicy(),
    )

    with pytest.raises(ConnectorError, match="not enabled"):
        transfer_engine.execute_transfer(
            Mock(),
            run=_run("run-settings-bound"),
            lease_token="lease-settings-bound",
            snapshot=snapshot,
            source_credentials={},
            destination_credentials={},
            settings=supplied_settings,
            cancel_requested=lambda: False,
            source_resolver=lambda provider: source,
            destination_resolver=lambda provider: destination,
        )

    assert len(observed_settings) == 1
    assert observed_settings[0] is supplied_settings


def test_execution_honors_injected_writer_policy_in_demo_mode(monkeypatch) -> None:
    source = _Source()
    destination = _Destination()
    writer_policy = Mock(return_value=False)
    state_operations = {
        name: Mock()
        for name in ("heartbeat", "transition", "add_counters", "append_event", "complete_run")
    }
    for name, operation in state_operations.items():
        monkeypatch.setattr(transfer_engine.pipeline_runs, name, operation)
    source_operations = {
        name: Mock(wraps=getattr(source, name))
        for name in ("test_connection", "inspect_object", "extract")
    }
    destination_operations = {
        name: Mock(wraps=getattr(destination, name))
        for name in (
            "test_connection",
            "inspect_object",
            "count_rows",
            "prepare_destination",
            "write_batch",
            "finalize",
            "abort",
        )
    }
    for name, operation in source_operations.items():
        setattr(source, name, operation)
    for name, operation in destination_operations.items():
        setattr(destination, name, operation)
    default_writer_policy = Mock(side_effect=AssertionError("default writer policy should not run"))
    monkeypatch.setattr(transfer_engine, "writer_enabled", default_writer_policy)
    db = Mock()
    snapshot = DefinitionSnapshot(
        name="injected demo policy",
        source_provider="mss",
        destination_provider="postgres",
        source=FoundryDatasetFilesLocator(
            dataset_rid="ri.foundry.main.dataset.example",
            branch="master",
            file_paths=["source.parquet"],
        ),
        destination=postgres_table("public", "events"),
        write_policy=PostgresAppendPolicy(),
    )
    settings = _settings(
        is_demo_mode=True,
        app_env="test",
        pipeline_lease_seconds=120,
        pipeline_batch_rows=1_000,
        pipeline_batch_target_bytes=1_048_576,
        pipeline_max_run_seconds=60,
        pipeline_max_source_bytes=1_048_576,
        pipeline_max_spool_bytes=1_048_576,
    )

    with pytest.raises(ConnectorError, match="not enabled") as excinfo:
        transfer_engine.execute_transfer(
            db,
            run=_run("run-injected-demo-policy"),
            lease_token="lease-injected-demo-policy",
            snapshot=snapshot,
            source_credentials={},
            destination_credentials={},
            settings=settings,
            cancel_requested=lambda: False,
            source_resolver=lambda provider: source,
            destination_resolver=lambda provider: destination,
            route_policy=lambda source_provider, destination_provider: True,
            writer_policy=writer_policy,
        )

    assert excinfo.value.code == TransferErrorCode.PERMISSION_DENIED
    assert excinfo.value.retryable is False
    writer_policy.assert_called_once_with("postgres")
    default_writer_policy.assert_not_called()
    db.commit.assert_not_called()
    for operation in state_operations.values():
        operation.assert_not_called()
    for operation in (*source_operations.values(), *destination_operations.values()):
        operation.assert_not_called()
    assert destination.committed is False


@pytest.mark.parametrize(
    "invalid_role",
    (
        "source",
        "destination",
        "reversed_source",
        "reversed_destination",
        "capability_disabled_source",
        "capability_disabled_destination",
    ),
)
def test_execution_rejects_invalid_injected_roles(monkeypatch, invalid_role: str) -> None:
    monkeypatch.setattr(transfer_engine, "route_allowed", lambda *_args: True)
    heartbeat = Mock()
    monkeypatch.setattr(transfer_engine.pipeline_runs, "heartbeat", heartbeat)
    snapshot = DefinitionSnapshot(
        name="invalid injected role",
        source_provider="mss",
        destination_provider="postgres",
        source=FoundryDatasetFilesLocator(
            dataset_rid="ri.foundry.main.dataset.example",
            branch="master",
            file_paths=["source.parquet"],
        ),
        destination=postgres_table("public", "events"),
        write_policy=PostgresAppendPolicy(),
    )

    source = (
        _CapabilityDisabledSource() if invalid_role == "capability_disabled_source" else _Source()
    )
    destination = (
        _CapabilityDisabledDestination()
        if invalid_role == "capability_disabled_destination"
        else _Destination()
    )
    source_resolver = cast(
        Callable[[str], SourceReader],
        (
            (lambda provider: object())
            if invalid_role == "source"
            else (lambda provider: destination)
            if invalid_role == "reversed_source"
            else (lambda provider: source)
        ),
    )
    destination_resolver = cast(
        Callable[[str], DestinationWriter],
        (
            (lambda provider: object())
            if invalid_role == "destination"
            else (lambda provider: source)
            if invalid_role == "reversed_destination"
            else (lambda provider: destination)
        ),
    )
    expected_message = (
        "destination writes"
        if invalid_role
        in {
            "destination",
            "reversed_destination",
            "capability_disabled_destination",
        }
        else "source extraction"
    )

    with pytest.raises(ConnectorError, match=expected_message) as excinfo:
        transfer_engine.execute_transfer(
            Mock(),
            run=_run("run-invalid-role"),
            lease_token="lease-invalid-role",
            snapshot=snapshot,
            source_credentials={},
            destination_credentials={},
            settings=_settings(is_demo_mode=False),
            cancel_requested=lambda: False,
            source_resolver=source_resolver,
            destination_resolver=destination_resolver,
        )

    assert excinfo.value.code == TransferErrorCode.INTERNAL_ERROR
    heartbeat.assert_not_called()


def test_write_only_destination_completes_without_optional_inspection(monkeypatch) -> None:
    source = _Source()
    destination = _WriteOnlyDestination()
    monkeypatch.setattr(transfer_engine, "route_allowed", lambda *_args: True)
    monkeypatch.setattr(
        transfer_engine,
        "writer_enabled",
        Mock(side_effect=AssertionError("default writer policy should not run")),
    )
    monkeypatch.setattr(transfer_engine.pipeline_runs, "heartbeat", lambda *args, **kwargs: None)
    monkeypatch.setattr(transfer_engine.pipeline_runs, "transition", lambda *args, **kwargs: None)
    monkeypatch.setattr(transfer_engine.pipeline_runs, "add_counters", lambda *args, **kwargs: None)
    monkeypatch.setattr(transfer_engine.pipeline_runs, "append_event", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        transfer_engine.pipeline_runs, "record_guardrail_review", lambda *args, **kwargs: None
    )
    completed: dict = {}
    monkeypatch.setattr(
        transfer_engine.pipeline_runs,
        "complete_run",
        lambda *args, **kwargs: completed.update(kwargs),
    )
    snapshot = DefinitionSnapshot(
        name="write-only destination",
        source_provider="mss",
        destination_provider="postgres",
        source=FoundryDatasetFilesLocator(
            dataset_rid="ri.foundry.main.dataset.example",
            branch="master",
            file_paths=["source.parquet"],
        ),
        destination=postgres_table("public", "events"),
        write_policy=PostgresAppendPolicy(),
    )

    transfer_engine.execute_transfer(
        Mock(),
        run=_run("run-write-only"),
        lease_token="lease-write-only",
        snapshot=snapshot,
        source_credentials={},
        destination_credentials={},
        settings=_settings(
            is_demo_mode=True,
            app_env="test",
            pipeline_lease_seconds=120,
            pipeline_batch_rows=1_000,
            pipeline_batch_target_bytes=1_048_576,
            pipeline_max_run_seconds=60,
            pipeline_max_source_bytes=1_048_576,
            pipeline_max_spool_bytes=1_048_576,
        ),
        cancel_requested=lambda: False,
        source_resolver=lambda provider: source,
        destination_resolver=lambda provider: destination,
        writer_policy=lambda provider: True,
    )

    assert destination.committed is True
    assert completed["destination_manifest"]["metadata"]["schema"]["provenance"] == "local_manifest"


def test_empty_source_schema_is_marked_unavailable(monkeypatch) -> None:
    source = _EmptySource()
    destination = _EmptyDestination()
    monkeypatch.setattr(transfer_engine, "route_allowed", lambda *_args: True)
    monkeypatch.setattr(transfer_engine, "writer_enabled", lambda provider, **kwargs: True)
    monkeypatch.setattr(transfer_engine.pipeline_runs, "heartbeat", lambda *args, **kwargs: None)
    monkeypatch.setattr(transfer_engine.pipeline_runs, "transition", lambda *args, **kwargs: None)
    monkeypatch.setattr(transfer_engine.pipeline_runs, "add_counters", lambda *args, **kwargs: None)
    monkeypatch.setattr(transfer_engine.pipeline_runs, "append_event", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        transfer_engine.pipeline_runs, "record_guardrail_review", lambda *args, **kwargs: None
    )
    completed: dict = {}
    monkeypatch.setattr(
        transfer_engine.pipeline_runs,
        "complete_run",
        lambda *args, **kwargs: completed.update(kwargs),
    )
    snapshot = DefinitionSnapshot(
        name="empty source schema",
        source_provider="mss",
        destination_provider="postgres",
        source=FoundryDatasetFilesLocator(
            dataset_rid="ri.foundry.main.dataset.example",
            branch="master",
            file_paths=["empty.parquet"],
        ),
        destination=postgres_table("public", "events"),
        write_policy=PostgresAppendPolicy(),
    )
    settings = _settings(
        is_demo_mode=False,
        app_env="test",
        pipeline_lease_seconds=120,
        pipeline_batch_rows=1_000,
        pipeline_batch_target_bytes=1_048_576,
        pipeline_max_run_seconds=60,
        pipeline_max_source_bytes=1_048_576,
        pipeline_max_spool_bytes=1_048_576,
    )

    transfer_engine.execute_transfer(
        Mock(),
        run=_run("run-empty-schema"),
        lease_token="lease-empty-schema",
        snapshot=snapshot,
        source_credentials={},
        destination_credentials={},
        settings=settings,
        cancel_requested=lambda: False,
        source_resolver=lambda provider: source,
        destination_resolver=lambda provider: destination,
    )

    source_metadata = completed["source_manifest"]["metadata"]
    assert source_metadata["schema"] == {"available": False, "provenance": "unavailable"}


def test_guardrail_outcome_stays_pending_when_destination_preparation_fails(monkeypatch) -> None:
    class SensitiveSource(_Source):
        def inspect_object(self, credentials: Credentials, locator: Locator) -> ObjectSchema:
            return ObjectSchema(
                locator=locator,
                columns=(
                    ColumnSchema(name="id", data_type="Int64"),
                    ColumnSchema(name="ssn", data_type="String", sensitivity_markers=("pii",)),
                ),
            )

        def extract(
            self,
            credentials: Credentials,
            locator: Locator,
            *,
            batch_rows: int,
            batch_bytes: int,
        ) -> Iterator[TransferBatch]:
            frame = pl.DataFrame({"id": [1], "ssn": ["123-45-6789"]})
            yield TransferBatch(frame, 1, int(frame.estimated_size()), 1)

    class FailingDestination(_Destination):
        def prepare_destination(
            self,
            credentials: Credentials,
            locator: Locator,
            schema: ObjectSchema,
            write_policy: WritePolicy,
            *,
            run_id: str,
        ) -> LoadSession:
            raise ConnectorError(
                TransferErrorCode.SCHEMA_DRIFT,
                "Synthetic destination preparation failure.",
                retryable=False,
            )

    monkeypatch.setattr(transfer_engine, "route_allowed", lambda *_args: True)
    monkeypatch.setattr(transfer_engine, "writer_enabled", lambda provider, **kwargs: True)
    for name in ("heartbeat", "transition", "add_counters", "append_event"):
        monkeypatch.setattr(transfer_engine.pipeline_runs, name, lambda *args, **kwargs: None)
    review: dict[str, Any] = {}
    monkeypatch.setattr(
        transfer_engine.pipeline_runs,
        "record_guardrail_review",
        lambda *args, **kwargs: review.update(kwargs["guardrail"]),
    )
    snapshot = DefinitionSnapshot(
        name="pending guardrail decision",
        source_provider="mss",
        destination_provider="postgres",
        source=FoundryDatasetFilesLocator(
            dataset_rid="ri.foundry.main.dataset.example",
            branch="master",
            file_paths=["source.parquet"],
        ),
        destination=postgres_table("public", "events"),
        write_policy=PostgresAppendPolicy(),
        guardrail_actions=[
            GuardrailAction(detector="foundry_metadata", column="ssn", action="remove")
        ],
    )
    settings = _settings(
        is_demo_mode=True,
        app_env="test",
        pipeline_lease_seconds=120,
        pipeline_batch_rows=100,
        pipeline_batch_target_bytes=1_048_576,
        pipeline_max_run_seconds=60,
        pipeline_max_source_bytes=1_048_576,
        pipeline_max_spool_bytes=1_048_576,
    )

    with pytest.raises(ConnectorError):
        transfer_engine.execute_transfer(
            Mock(),
            run=_run("pending-guardrail-run"),
            lease_token="lease",
            snapshot=snapshot,
            source_credentials={},
            destination_credentials={},
            settings=settings,
            cancel_requested=lambda: False,
            source_resolver=lambda _provider: SensitiveSource(),
            destination_resolver=lambda _provider: FailingDestination(),
        )

    assert review["outcome"] == "pending"
    finding = review["findings"][0]
    assert finding["action"] == "remove"
    assert finding["outcome"] == "selected"


@pytest.mark.parametrize("sensitive_column", ["ssn", " ssn "])
def test_successful_guardrail_run_records_original_source_schema_and_applied_action(
    monkeypatch,
    sensitive_column,
) -> None:
    class SensitiveSource(_Source):
        def inspect_object(self, credentials: Credentials, locator: Locator) -> ObjectSchema:
            return ObjectSchema(
                locator=locator,
                columns=(
                    ColumnSchema(name="id", data_type="Int64"),
                    ColumnSchema(
                        name=sensitive_column, data_type="Int64", sensitivity_markers=("pii",)
                    ),
                    ColumnSchema(name="alt_ssn", data_type="String", sensitivity_markers=("pii",)),
                ),
            )

        def extract(
            self,
            credentials: Credentials,
            locator: Locator,
            *,
            batch_rows: int,
            batch_bytes: int,
        ) -> Iterator[TransferBatch]:
            frame = pl.DataFrame(
                {"id": [1], sensitive_column: [123456789], "alt_ssn": ["removed-value"]}
            )
            yield TransferBatch(frame, 1, int(frame.estimated_size()), 1)

    class CapturingDestination(_Destination):
        def __init__(self) -> None:
            super().__init__()
            self.output_columns: tuple[str, ...] = ()
            self.output_schema: ObjectSchema | None = None

        def prepare_destination(
            self,
            credentials: Credentials,
            locator: Locator,
            schema: ObjectSchema,
            write_policy: WritePolicy,
            *,
            run_id: str,
        ) -> LoadSession:
            self.output_schema = schema
            return super().prepare_destination(
                credentials, locator, schema, write_policy, run_id=run_id
            )

        def write_batch(self, load_session: LoadSession, batch: TransferBatch) -> BatchWriteResult:
            self.output_columns = tuple(batch.frame.columns)
            assert batch.frame[sensitive_column].dtype == pl.String
            assert batch.frame[sensitive_column][0] != "123456789"
            return super().write_batch(load_session, batch)

    monkeypatch.setattr(transfer_engine, "route_allowed", lambda *_args: True)
    monkeypatch.setattr(transfer_engine, "writer_enabled", lambda provider, **kwargs: True)
    monkeypatch.setattr(transfer_engine, "_guardrail_hmac_key", lambda *_args: b"test-key")
    for name in ("heartbeat", "transition", "add_counters", "append_event"):
        monkeypatch.setattr(transfer_engine.pipeline_runs, name, lambda *args, **kwargs: None)
    monkeypatch.setattr(
        transfer_engine.pipeline_runs, "record_guardrail_review", lambda *args, **kwargs: None
    )
    completed: dict[str, Any] = {}
    monkeypatch.setattr(
        transfer_engine.pipeline_runs,
        "complete_run",
        lambda *args, **kwargs: completed.update(kwargs),
    )
    snapshot = DefinitionSnapshot(
        name="successful guardrail run",
        source_provider="mss",
        destination_provider="postgres",
        source=FoundryDatasetFilesLocator(
            dataset_rid="ri.foundry.main.dataset.example",
            branch="master",
            file_paths=["source.parquet"],
        ),
        destination=postgres_table("public", "events"),
        write_policy=PostgresAppendPolicy(column_type_overrides={"id": "text"}),
        guardrail_actions=[
            GuardrailAction(detector="foundry_metadata", column=sensitive_column, action="hash"),
            GuardrailAction(detector="foundry_metadata", column="alt_ssn", action="remove"),
        ],
    )
    destination = CapturingDestination()
    transfer_engine.execute_transfer(
        Mock(),
        run=_run("successful-guardrail-run"),
        lease_token="lease",
        snapshot=snapshot,
        source_credentials={},
        destination_credentials={},
        settings=_settings(
            is_demo_mode=True,
            app_env="test",
            pipeline_lease_seconds=120,
            pipeline_batch_rows=100,
            pipeline_batch_target_bytes=1_048_576,
            pipeline_max_run_seconds=60,
            pipeline_max_source_bytes=1_048_576,
            pipeline_max_spool_bytes=1_048_576,
        ),
        cancel_requested=lambda: False,
        source_resolver=lambda _provider: SensitiveSource(),
        destination_resolver=lambda _provider: destination,
    )

    source_columns = completed["source_manifest"]["schema"]["columns"]
    assert [(column["name"], column["data_type"]) for column in source_columns] == [
        ("id", "Int64"),
        (sensitive_column, "Int64"),
        ("alt_ssn", "String"),
    ]
    assert destination.output_columns == ("id", sensitive_column)
    assert destination.output_schema is not None
    assert [(column.name, column.data_type) for column in destination.output_schema.columns] == [
        ("id", "String"),
        (sensitive_column, "String"),
    ]
    assert completed["guardrail"]["outcome"] == "applied"
    assert completed["guardrail"]["findings"][0]["outcome"] == "applied"


def test_saved_guardrail_action_stays_applied_when_current_scan_has_no_match(monkeypatch) -> None:
    class CapturingDestination(_Destination):
        def __init__(self) -> None:
            super().__init__()
            self.output_columns: tuple[str, ...] = ()

        def write_batch(self, load_session: LoadSession, batch: TransferBatch) -> BatchWriteResult:
            self.output_columns = tuple(batch.frame.columns)
            return super().write_batch(load_session, batch)

    monkeypatch.setattr(transfer_engine, "route_allowed", lambda *_args: True)
    monkeypatch.setattr(transfer_engine, "writer_enabled", lambda provider, **kwargs: True)
    for name in ("heartbeat", "transition", "add_counters", "append_event"):
        monkeypatch.setattr(transfer_engine.pipeline_runs, name, lambda *args, **kwargs: None)
    monkeypatch.setattr(
        transfer_engine.pipeline_runs, "record_guardrail_review", lambda *args, **kwargs: None
    )
    completed: dict[str, Any] = {}
    monkeypatch.setattr(
        transfer_engine.pipeline_runs,
        "complete_run",
        lambda *args, **kwargs: completed.update(kwargs),
    )
    destination = CapturingDestination()
    snapshot = _snapshot_with_policy(PostgresAppendPolicy()).model_copy(
        update={
            "guardrail_actions": [GuardrailAction(detector="ssn", column="ssn", action="remove")]
        }
    )

    class SourceWithoutCurrentFinding(_Source):
        def inspect_object(self, credentials: Credentials, locator: Locator) -> ObjectSchema:
            return ObjectSchema(
                locator=locator,
                columns=(
                    ColumnSchema(name="id", data_type="Int64"),
                    ColumnSchema(name="ssn", data_type="Int64"),
                ),
            )

        def extract(
            self,
            credentials: Credentials,
            locator: Locator,
            *,
            batch_rows: int,
            batch_bytes: int,
        ) -> Iterator[TransferBatch]:
            frame = pl.DataFrame({"id": [1], "ssn": [7]})
            yield TransferBatch(frame, 1, int(frame.estimated_size()), 1)

    transfer_engine.execute_transfer(
        Mock(),
        run=_run("saved-guardrail-run"),
        lease_token="lease",
        snapshot=snapshot,
        source_credentials={},
        destination_credentials={},
        settings=_settings(
            is_demo_mode=True,
            app_env="test",
            pipeline_lease_seconds=120,
            pipeline_batch_rows=100,
            pipeline_batch_target_bytes=1_048_576,
            pipeline_max_run_seconds=60,
            pipeline_max_source_bytes=1_048_576,
            pipeline_max_spool_bytes=1_048_576,
        ),
        cancel_requested=lambda: False,
        source_resolver=lambda _provider: SourceWithoutCurrentFinding(),
        destination_resolver=lambda _provider: destination,
    )

    assert destination.output_columns == ("id",)
    assert completed["guardrail"]["outcome"] == "applied"
    finding = completed["guardrail"]["findings"][0]
    assert finding["source"] == "Saved decision"
    assert finding["action"] == "remove"
    assert finding["outcome"] == "applied"


def test_upsert_policy_requires_a_current_destination_key_and_source_columns() -> None:
    locator = postgres_table("public", "events")
    destination_schema = ObjectSchema(
        locator=locator,
        columns=(
            ColumnSchema(name="event_id", data_type="Int64"),
            ColumnSchema(name="unit_name", data_type="Utf8"),
        ),
        primary_key=("event_id",),
        unique_constraints=(("unit_name",),),
    )
    source_schema = ObjectSchema(locator=locator, columns=destination_schema.columns)
    snapshot = DefinitionSnapshot(
        name="unique-key upsert",
        source_provider="mss",
        destination_provider="postgres",
        source=FoundryDatasetFilesLocator(
            dataset_rid="ri.foundry.main.dataset.example",
            branch="master",
            file_paths=["source.parquet"],
        ),
        destination=locator,
        write_policy=PostgresUpsertPolicy(conflict_columns=["unit_name"]),
    )

    assert (
        transfer_engine._validate_upsert_policy(
            Mock(), {}, snapshot, source_schema, destination_schema
        )
        is destination_schema
    )

    stale_snapshot = snapshot.model_copy(
        update={"write_policy": PostgresUpsertPolicy(conflict_columns=["missing_key"])}
    )
    with pytest.raises(ConnectorError) as stale:
        transfer_engine._validate_upsert_policy(
            Mock(), {}, stale_snapshot, source_schema, destination_schema
        )
    assert stale.value.code == TransferErrorCode.SCHEMA_DRIFT

    incomplete_source = ObjectSchema(
        locator=locator,
        columns=(ColumnSchema(name="event_id", data_type="Int64"),),
    )
    with pytest.raises(ConnectorError) as missing:
        transfer_engine._validate_upsert_policy(
            Mock(), {}, snapshot, incomplete_source, destination_schema
        )
    assert missing.value.code == TransferErrorCode.SCHEMA_DRIFT


def test_destination_inspection_is_optional_except_for_upsert() -> None:
    destination = SimpleNamespace()
    locator = postgres_table("public", "events")

    assert transfer_engine._destination_row_count(destination, {}, locator) is None
    assert transfer_engine._inspect_destination_schema(destination, {}, locator) is None

    snapshot = DefinitionSnapshot(
        name="write-only upsert",
        source_provider="mss",
        destination_provider="postgres",
        source=FoundryDatasetFilesLocator(
            dataset_rid="ri.foundry.main.dataset.example",
            branch="master",
            file_paths=["source.parquet"],
        ),
        destination=locator,
        write_policy=PostgresUpsertPolicy(conflict_columns=["event_id"]),
    )
    source_schema = ObjectSchema(
        locator=locator,
        columns=(ColumnSchema(name="event_id", data_type="Int64"),),
    )
    with pytest.raises(ConnectorError, match="schema inspection") as excinfo:
        transfer_engine._validate_upsert_policy(
            destination, {}, snapshot, source_schema, destination_schema=None
        )
    assert excinfo.value.code == TransferErrorCode.SCHEMA_DRIFT


def test_destination_schema_and_row_count_capabilities_are_independent() -> None:
    locator = postgres_table("public", "events")
    schema = ObjectSchema(
        locator=locator,
        columns=(ColumnSchema(name="event_id", data_type="Int64"),),
        primary_key=("event_id",),
    )
    schema_only = SimpleNamespace(
        capabilities=SimpleNamespace(schema_inspection=True, exact_row_counts=False),
        inspect_object=lambda credentials, value: schema,
    )
    count_only = SimpleNamespace(
        capabilities=SimpleNamespace(schema_inspection=False, exact_row_counts=True),
        count_rows=lambda credentials, value: 7,
    )

    assert transfer_engine._inspect_destination_schema(schema_only, {}, locator) == schema
    assert transfer_engine._destination_row_count(schema_only, {}, locator) is None
    assert transfer_engine._inspect_destination_schema(count_only, {}, locator) is None
    assert transfer_engine._destination_row_count(count_only, {}, locator) == 7

    snapshot = DefinitionSnapshot(
        name="schema-only upsert",
        source_provider="mss",
        destination_provider="postgres",
        source=FoundryDatasetFilesLocator(
            dataset_rid="ri.foundry.main.dataset.example",
            branch="master",
            file_paths=["source.parquet"],
        ),
        destination=locator,
        write_policy=PostgresUpsertPolicy(conflict_columns=["event_id"]),
    )
    assert (
        transfer_engine._validate_upsert_policy(
            schema_only, {}, snapshot, schema, destination_schema=None
        )
        == schema
    )


def test_empty_destination_schema_is_marked_unavailable() -> None:
    locator = postgres_table("public", "empty")
    empty = ObjectSchema(locator=locator, columns=())

    selected, available, provenance = transfer_engine._destination_schema_projection(None, empty)

    assert selected == empty
    assert available is False
    assert provenance == "unavailable"


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        (TransferErrorCode.PERMISSION_DENIED, "source_permission_denied"),
        (TransferErrorCode.SENSITIVE_DATA_GUARDRAIL_BLOCKED, "sensitive_data_guardrail_blocked"),
        (TransferErrorCode.SOURCE_LIMIT_EXCEEDED, "source_limit_exceeded"),
        (TransferErrorCode.RUN_TIMEOUT, "run_timeout"),
        (TransferErrorCode.PROVIDER_UNAVAILABLE, "source_unavailable"),
    ],
)
def test_read_only_preflight_stops_before_destination_on_source_failure(code, reason) -> None:
    from app.services.pipeline_preflight import PipelineReadinessError

    catalog = Mock()
    catalog.preflight_source.side_effect = ConnectorError(code, "synthetic detail not for UI")
    with pytest.raises(PipelineReadinessError) as rejected:
        read_only_pipeline_preflight(catalog, _snapshot_with_policy(PostgresAppendPolicy()), None)
    assert rejected.value.reason_code == reason
    assert "synthetic detail" not in str(rejected.value.field_errors)
    assert any("Foundry MSS source" in key for key in rejected.value.field_errors)
    catalog.preflight_destination.assert_not_called()


@pytest.mark.parametrize(
    ("code", "detail", "reason"),
    [
        (TransferErrorCode.PERMISSION_DENIED, "permission", "destination_permission_denied"),
        (TransferErrorCode.DESTINATION_CONFLICT, "conflict", "invalid_upsert_key"),
        (TransferErrorCode.UNSUPPORTED_TYPE, "type", "unsupported_conversion"),
        (TransferErrorCode.SCHEMA_DRIFT, "decimal precision", "destination_precision"),
        (TransferErrorCode.SCHEMA_DRIFT, "drift", "destination_schema_incompatible"),
        (TransferErrorCode.PROVIDER_UNAVAILABLE, "provider", "destination_unavailable"),
    ],
)
def test_read_only_preflight_returns_destination_failure_for_review(code, detail, reason) -> None:
    from app.services.pipeline_preflight import PipelineReadinessError

    catalog = Mock()
    schema = ObjectSchema(
        locator=postgres_table("public", "source"),
        columns=(ColumnSchema(name="id", data_type="Int64"),),
    )
    catalog.preflight_destination.side_effect = ConnectorError(code, detail)
    with pytest.raises(PipelineReadinessError) as rejected:
        read_only_pipeline_preflight(catalog, _snapshot_with_policy(PostgresAppendPolicy()), schema)
    assert rejected.value.reason_code == reason
    assert "PostgreSQL destination public.events" in rejected.value.field_errors
    catalog.preflight_source.assert_not_called()
    catalog.preflight_destination.assert_called_once()


def test_final_batch_allows_lease_renewal_and_honors_cancellation(access_app, make_user) -> None:
    owner = make_user("cancellation@example.gov")
    snapshot = _snapshot_with_policy(PostgresAppendPolicy())
    with SessionLocal() as db:
        pipeline = PipelineDefinition(
            user_id=owner.id,
            name=snapshot.name,
            source_provider="mss",
            source_dataset="ri.foundry.main.dataset.example",
            destination_provider="postgres",
            write_mode="append",
        )
        run = PipelineRun(
            pipeline=pipeline, user_id=owner.id, definition_snapshot_json=snapshot.model_dump_json()
        )
        db.add(run)
        db.commit()
        claimed = transfer_engine.pipeline_runs.claim_run(
            db, worker_id="worker", lease_seconds=120, run_id=run.id
        )
        assert claimed is not None
        run, token = claimed

        class CancellingDestination(_Destination):
            cancelled = False

            def write_batch(
                self, load_session: LoadSession, batch: TransferBatch
            ) -> BatchWriteResult:
                with SessionLocal() as heartbeat:
                    heartbeat.execute(text("PRAGMA busy_timeout=200"))
                    assert transfer_engine.pipeline_runs.renew_lease(
                        heartbeat, run_id=run.id, lease_token=token, lease_seconds=120
                    )
                self.cancelled = True
                return super().write_batch(load_session, batch)

        destination = CancellingDestination()
        transfer_engine.execute_transfer(
            db,
            run=run,
            lease_token=token,
            snapshot=snapshot,
            source_credentials={},
            destination_credentials={},
            settings=get_settings(),
            cancel_requested=lambda: destination.cancelled,
            source_resolver=lambda _: _Source(),
            destination_resolver=lambda _: destination,
            route_policy=lambda *_: True,
            writer_policy=lambda _: True,
        )
        db.refresh(run)
        assert destination.cancelled and destination.aborted
        assert not destination.committed
        assert run.status == "cancelled"
        assert run.lease_token is None


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("source_sql", "target_sql", "value", "error"),
    [
        pytest.param(
            "CREATE TABLE incoming (value timestamp)",
            "CREATE TABLE events (value timestamp)",
            datetime(2026, 10, 22, 12, 30, 45),
            None,
            id="native-timestamp",
        ),
        pytest.param(
            "CREATE TABLE incoming (value timestamptz)",
            "CREATE TABLE events (value timestamp)",
            "2026-09-17 08:00:00-04",
            TransferErrorCode.SCHEMA_DRIFT,
            id="timezone-loss",
        ),
        pytest.param(
            "CREATE TABLE incoming (value bigint)",
            "CREATE TABLE events (value real)",
            1_000_000_001,
            TransferErrorCode.SCHEMA_DRIFT,
            id="real-rounding",
        ),
        pytest.param(
            "CREATE TABLE incoming (value bigint)",
            "CREATE TABLE events (value double precision)",
            9_007_199_254_740_993,
            TransferErrorCode.SCHEMA_DRIFT,
            id="double-rounding",
        ),
        pytest.param(
            "CREATE TABLE incoming (value text)",
            "CREATE TABLE events (value integer)",
            "SYNTHETIC_PRIVATE_CELL",
            TransferErrorCode.SCHEMA_DRIFT,
            id="invalid-copy",
        ),
    ],
)
def test_postgres_worker_preserves_values_or_rejects_transfer(
    access_app,
    make_user,
    postgres_credentials,
    monkeypatch,
    caplog,
    source_sql,
    target_sql,
    value,
    error,
) -> None:
    owner = make_user("transfer@example.gov")
    settings = connector_settings()
    with connect_postgres(postgres_credentials, settings) as conn:
        conn.execute(source_sql)
        conn.execute(target_sql)
        conn.execute("INSERT INTO incoming VALUES (%s)", (value,))

    snapshot = _snapshot_with_policy(PostgresAppendPolicy()).model_copy(
        update={"source_provider": "postgres", "source": postgres_table("public", "incoming")}
    )
    monkeypatch.setattr(worker, "source_reader_for", lambda _: PostgresConnector(settings))
    monkeypatch.setattr(worker, "destination_writer_for", lambda _: PostgresConnector(settings))
    with SessionLocal() as db:
        run = PipelineRun(user_id=owner.id, definition_snapshot_json=snapshot.model_dump_json())
        db.add(run)
        db.commit()
        assert worker.process_one(
            db,
            get_settings(),
            run_id=run.id,
            credential_resolver=lambda *args, **kwargs: postgres_credentials,
        )
        db.refresh(run)
        assert run.error_code == error, run.error_summary
        if error is None:
            assert run.status == "succeeded"
            assert run.loaded_rows == 1
        else:
            assert run.status == "failed"
            assert json.loads(run.verification_json or "{}").get("verification_level") != "exact"
            if value == "SYNTHETIC_PRIVATE_CELL":
                assert "22P02" in (run.error_summary or "")
            assert str(value) not in caplog.text
            assert str(value) not in (run.error_summary or "")
    with connect_postgres(postgres_credentials, settings) as conn:
        assert conn.execute("SELECT value FROM events").fetchall() == (
            [(value,)] if error is None else []
        )
