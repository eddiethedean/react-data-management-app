"""Contract and state-fidelity coverage for the offline connection emulator."""

from __future__ import annotations

import polars as pl
import pytest

from app.connectors.base import ColumnSchema, ObjectSchema, TransferBatch
from app.connectors.errors import ConnectorError, TransferErrorCode
from app.connectors.fake import FakeCsvConnector
from app.connectors.locators import (
    CsvUploadLocator,
    FoundryDatasetFilesLocator,
    FoundryReplaceFilePolicy,
    FoundryUploadLocator,
    PostgresAppendPolicy,
    PostgresReplacePolicy,
    PostgresUpsertPolicy,
    postgres_table,
)
from app.connectors.mcscop import McscopConnector
from app.connectors.mss import MssConnector
from app.connectors.registry import (
    capabilities_for,
    catalog_browser_for,
    connection_tester_for,
    destination_writer_for,
    load_builtin_connectors,
    object_schema_inspector_for,
    row_counter_for,
    source_reader_for,
)
from app.services.demo import DEMO_CONNECTION_CREDENTIALS


def _batch(frame: pl.DataFrame, sequence: int = 1) -> TransferBatch:
    return TransferBatch(
        frame=frame,
        row_count=frame.height,
        byte_count=int(frame.estimated_size()),
        sequence=sequence,
    )


def _schema_for(frame: pl.DataFrame, locator) -> ObjectSchema:
    return ObjectSchema(
        locator=locator,
        columns=tuple(
            ColumnSchema(name=name, data_type=str(dtype), nullable=True)
            for name, dtype in frame.schema.items()
        ),
    )


def test_emulated_health_is_explicit_and_never_claims_network_latency() -> None:
    load_builtin_connectors(demo=True)
    postgres = connection_tester_for("postgres")
    health = postgres.test_connection(DEMO_CONNECTION_CREDENTIALS["postgres"])
    assert health.status == "connected"
    assert health.latency_ms == 0
    assert "Emulated connection only" in health.message
    assert "no network request" in health.message
    assert "emulator" in health.server_identity

    mss = connection_tester_for("mss")
    without_rid = dict(DEMO_CONNECTION_CREDENTIALS["mss"])
    without_rid.pop("dataset_rid")
    incomplete = mss.test_connection(without_rid)
    assert incomplete.status == "untested"
    assert incomplete.latency_ms == 0

    with pytest.raises(ConnectorError) as excinfo:
        postgres.test_connection({"host": "demo.invalid"})
    assert excinfo.value.code == TransferErrorCode.CREDENTIALS_MISSING


def test_emulated_foundry_capabilities_match_live_file_preview_limits() -> None:
    load_builtin_connectors(demo=True)
    for provider, live in (("mss", MssConnector), ("mcscop", McscopConnector)):
        emulated = capabilities_for(provider)
        assert emulated.source is live.capabilities.source
        assert emulated.destination is live.capabilities.destination
        assert emulated.write_modes == live.capabilities.write_modes
        assert emulated.schema_inspection is live.capabilities.schema_inspection is True
        assert emulated.exact_row_counts is live.capabilities.exact_row_counts is False
        assert emulated.verification_level == live.capabilities.verification_level
        assert emulated.limitations == live.capabilities.limitations


def test_emulated_foundry_honors_branch_batching_and_missing_files() -> None:
    load_builtin_connectors(demo=True)
    credentials = {**DEMO_CONNECTION_CREDENTIALS["mss"], "branch": "release"}
    browser = catalog_browser_for("mss")
    source = source_reader_for("mss")
    namespaces = browser.list_namespaces(credentials)
    assert [item.name for item in namespaces] == [credentials["dataset_rid"]]
    objects = browser.list_objects(connector_credentials := credentials, namespaces[0].name)
    assert objects.items
    for item in objects.items:
        assert isinstance(item.locator, FoundryDatasetFilesLocator)
        assert item.locator.branch == "release"

    source_locator = FoundryDatasetFilesLocator(
        dataset_rid=credentials["dataset_rid"],
        branch="release",
        file_paths=["mission_orders.parquet"],
    )
    inspected = source.inspect_object(connector_credentials, source_locator)
    assert [column.name for column in inspected.columns] == [
        "event_id",
        "unit_name",
        "ready",
        "score",
    ]
    assert inspected.estimated_rows is None
    assert capabilities_for("mss").exact_row_counts is False
    batches = list(
        source.extract(connector_credentials, source_locator, batch_rows=1, batch_bytes=1_024)
    )
    assert [batch.sequence for batch in batches] == [1, 2, 3]
    assert [batch.row_count for batch in batches] == [1, 1, 1]

    missing = source_locator.model_copy(update={"file_paths": ["missing.parquet"]})
    with pytest.raises(ConnectorError) as excinfo:
        list(source.extract(credentials, missing, batch_rows=10, batch_bytes=1_024))
    assert excinfo.value.code == TransferErrorCode.SOURCE_NOT_FOUND


def test_emulated_postgres_commits_persist_and_write_modes_are_realistic() -> None:
    load_builtin_connectors(demo=True)
    credentials = DEMO_CONNECTION_CREDENTIALS["postgres"]
    locator = postgres_table("public", "readiness_events")
    destination = destination_writer_for("postgres")
    schema = object_schema_inspector_for("postgres").inspect_object(credentials, locator)
    assert row_counter_for("postgres").count_rows(credentials, locator) == 3
    assert schema.primary_key == ("event_id",)

    appended = pl.DataFrame(
        {
            "event_id": [4, 5],
            "unit_name": ["Unit-4", "Unit-5"],
            "ready": [True, False],
            "score": [88.0, 77.0],
        }
    )
    session = destination.prepare_destination(
        credentials, locator, schema, PostgresAppendPolicy(), run_id="append-run"
    )
    assert destination.write_batch(session, _batch(appended)).rows_acknowledged == 2
    assert destination.finalize(session).rows == 2
    assert row_counter_for("postgres").count_rows(credentials, locator) == 5

    upserted = pl.DataFrame(
        {
            "event_id": [1, 6],
            "unit_name": ["Ignored", "Unit-6"],
            "ready": [False, True],
            "score": [0.0, 66.0],
        }
    )
    upsert = PostgresUpsertPolicy(conflict_columns=["event_id"], action="ignore")
    session = destination.prepare_destination(
        credentials, locator, schema, upsert, run_id="upsert-run"
    )
    destination.write_batch(session, _batch(upserted))
    assert destination.finalize(session).rows == 1
    assert row_counter_for("postgres").count_rows(credentials, locator) == 6

    session = destination.prepare_destination(
        credentials, locator, schema, PostgresAppendPolicy(), run_id="abort-run"
    )
    destination.write_batch(session, _batch(appended))
    destination.abort(session)
    assert row_counter_for("postgres").count_rows(credentials, locator) == 6

    duplicate = pl.DataFrame(
        {
            "event_id": [6],
            "unit_name": ["Duplicate"],
            "ready": [True],
            "score": [1.0],
        }
    )
    session = destination.prepare_destination(
        credentials, locator, schema, PostgresAppendPolicy(), run_id="constraint-run"
    )
    destination.write_batch(session, _batch(duplicate))
    with pytest.raises(ConnectorError) as conflict:
        destination.finalize(session)
    assert conflict.value.code == TransferErrorCode.DESTINATION_CONFLICT
    assert row_counter_for("postgres").count_rows(credentials, locator) == 6

    isolated = {**credentials, "database": "another_demo_database"}
    assert row_counter_for("postgres").count_rows(isolated, locator) == 3


def test_emulated_new_postgres_table_keeps_selected_and_generated_keys() -> None:
    load_builtin_connectors(demo=True)
    credentials = DEMO_CONNECTION_CREDENTIALS["postgres"]
    writer = destination_writer_for("postgres")
    inspector = object_schema_inspector_for("postgres")
    reader = source_reader_for("postgres")
    frame = pl.DataFrame({"event_id": [10, 11], "unit_name": ["A", "B"]})

    generated = postgres_table("public", "generated_key_qa")
    schema = _schema_for(frame, generated)
    session = writer.prepare_destination(
        credentials,
        generated,
        schema,
        PostgresReplacePolicy(schema_policy="recreate", auto_increment_primary_key="id"),
        run_id="generated-key-create",
    )
    writer.write_batch(session, _batch(frame))
    assert writer.finalize(session).rows == 2
    assert inspector.inspect_object(credentials, generated).primary_key == ("id",)
    assert [
        row["id"]
        for batch in reader.extract(credentials, generated, batch_rows=100, batch_bytes=4096)
        for row in batch.frame.to_dicts()
    ] == [1, 2]

    session = writer.prepare_destination(
        credentials, generated, schema, PostgresAppendPolicy(), run_id="generated-key-append"
    )
    writer.write_batch(session, _batch(pl.DataFrame({"event_id": [12], "unit_name": ["C"]})))
    assert writer.finalize(session).rows == 1
    assert [
        row["id"]
        for batch in reader.extract(credentials, generated, batch_rows=100, batch_bytes=4096)
        for row in batch.frame.to_dicts()
    ] == [1, 2, 3]

    selected = postgres_table("public", "selected_key_qa")
    session = writer.prepare_destination(
        credentials,
        selected,
        _schema_for(frame, selected),
        PostgresReplacePolicy(schema_policy="recreate", primary_key_columns=["event_id"]),
        run_id="selected-key-create",
    )
    writer.write_batch(session, _batch(frame))
    writer.finalize(session)
    assert inspector.inspect_object(credentials, selected).primary_key == ("event_id",)

    session = writer.prepare_destination(
        credentials,
        selected,
        _schema_for(frame, selected),
        PostgresAppendPolicy(),
        run_id="selected-key-duplicate",
    )
    writer.write_batch(session, _batch(pl.DataFrame({"event_id": [10], "unit_name": ["Again"]})))
    with pytest.raises(ConnectorError) as conflict:
        writer.finalize(session)
    assert conflict.value.code == TransferErrorCode.DESTINATION_CONFLICT


@pytest.mark.parametrize(
    ("source_type", "target_type", "unsafe_value", "exact_value"),
    [
        (pl.Float64, pl.Float32, 16_777_217.0, 16_777_216.0),
        (pl.Int64, pl.Float64, 9_007_199_254_740_993, 9_007_199_254_740_992),
    ],
)
def test_emulated_postgres_rejects_rounding_before_committing_any_rows(
    source_type, target_type, unsafe_value, exact_value
) -> None:
    load_builtin_connectors(demo=True)
    credentials = DEMO_CONNECTION_CREDENTIALS["postgres"]
    writer = destination_writer_for("postgres")
    reader = source_reader_for("postgres")
    target = postgres_table("public", "rounding_qa")

    initial = pl.DataFrame({"value": pl.Series([3], dtype=target_type)})
    create = writer.prepare_destination(
        credentials,
        target,
        _schema_for(initial, target),
        PostgresAppendPolicy(allow_create=True),
        run_id="float-seed",
    )
    writer.write_batch(create, _batch(initial))
    writer.finalize(create)

    exact = pl.DataFrame({"value": pl.Series([exact_value], dtype=source_type)})
    unsafe = pl.DataFrame({"value": pl.Series([unsafe_value], dtype=source_type)})
    policy = PostgresAppendPolicy(allow_create=False)
    session = writer.prepare_destination(
        credentials, target, _schema_for(exact, target), policy, run_id="float-loss"
    )
    writer.write_batch(session, _batch(exact, sequence=1))
    writer.write_batch(session, _batch(unsafe, sequence=2))
    with pytest.raises(ConnectorError) as failure:
        writer.finalize(session)
    assert failure.value.code == TransferErrorCode.SCHEMA_DRIFT
    assert "Destination column value" in failure.value.field_errors
    assert [
        row
        for batch in reader.extract(credentials, target, batch_rows=10, batch_bytes=4096)
        for row in batch.frame.rows()
    ] == [(3.0,)]

    session = writer.prepare_destination(
        credentials, target, _schema_for(exact, target), policy, run_id="float-exact"
    )
    writer.write_batch(session, _batch(exact))
    assert writer.finalize(session).rows == 1
    assert [
        row
        for batch in reader.extract(credentials, target, batch_rows=10, batch_bytes=4096)
        for row in batch.frame.rows()
    ] == [(3.0,), (float(exact_value),)]


def test_emulated_foundry_upload_is_visible_to_later_connector_instances() -> None:
    load_builtin_connectors(demo=True)
    credentials = {**DEMO_CONNECTION_CREDENTIALS["mss"], "branch": "release"}
    locator = FoundryUploadLocator(
        dataset_rid=credentials["dataset_rid"],
        branch="release",
        file_name="emulated-output.parquet",
    )
    frame = pl.DataFrame({"event_id": [10, 11], "unit_name": ["A", "B"]})
    destination = destination_writer_for("mss")
    session = destination.prepare_destination(
        credentials,
        locator,
        _schema_for(frame, locator),
        FoundryReplaceFilePolicy(),
        run_id="foundry-run",
    )
    destination.write_batch(session, _batch(frame))
    manifest = destination.finalize(session)
    assert manifest.rows == 2
    assert manifest.bytes > 0
    assert manifest.remote_id == "emulated-output.parquet"

    browser = catalog_browser_for("mss")
    later = source_reader_for("mss")
    listed = browser.list_objects(credentials, credentials["dataset_rid"])
    assert "emulated-output.parquet" in {item.name for item in listed.items}
    source = FoundryDatasetFilesLocator(
        dataset_rid=credentials["dataset_rid"],
        branch="release",
        file_paths=["emulated-output.parquet"],
    )
    extracted = list(later.extract(credentials, source, batch_rows=10, batch_bytes=4_096))
    assert sum(batch.row_count for batch in extracted) == 2


def test_emulated_csv_never_substitutes_synthetic_data() -> None:
    connector = FakeCsvConnector()
    locator = CsvUploadLocator(
        upload_id="11111111-1111-1111-1111-111111111111",
        checksum_sha256="a" * 64,
    )
    with pytest.raises(ConnectorError) as excinfo:
        connector.inspect_object({}, locator)
    assert excinfo.value.code == TransferErrorCode.SOURCE_NOT_FOUND


def test_emulated_destination_rejects_false_batch_acknowledgements() -> None:
    load_builtin_connectors(demo=True)
    credentials = DEMO_CONNECTION_CREDENTIALS["postgres"]
    locator = postgres_table("public", "mission_orders")
    connector = destination_writer_for("postgres")
    schema = object_schema_inspector_for("postgres").inspect_object(credentials, locator)
    session = connector.prepare_destination(
        credentials, locator, schema, PostgresAppendPolicy(), run_id="bad-batch"
    )
    frame = pl.DataFrame(
        {"event_id": [4], "unit_name": ["Unit-4"], "ready": [True], "score": [4.0]}
    )
    dishonest = TransferBatch(frame=frame, row_count=2, byte_count=1, sequence=1)
    with pytest.raises(ConnectorError) as excinfo:
        connector.write_batch(session, dishonest)
    assert excinfo.value.code == TransferErrorCode.PARTIAL_WRITE
    connector.abort(session)
