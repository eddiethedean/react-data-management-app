"""PostgreSQL to Databricks transfers executed by Spark and Delta Lake in Docker.

This replaces the scripted SQL cursor with a real engine. It does not cover the connector's Thrift
protocol, authentication, Unity Catalog, or a Databricks SQL warehouse. See
docs/providers/databricks.md.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import polars as pl
import pytest

from app.config import get_settings
from app.connectors.base import AbortResult, ColumnSchema, ObjectSchema, TransferBatch
from app.connectors.databricks import DatabricksConnector, databricks_workspace_id
from app.connectors.errors import ConnectorError, TransferErrorCode
from app.connectors.locators import (
    DatabricksAppendPolicy,
    DatabricksCreatePolicy,
    DatabricksReplacePolicy,
    DatabricksTableLocator,
    postgres_table,
)
from app.connectors.postgres import PostgresConnector
from app.connectors.postgres import connect as connect_postgres
from app.services.column_casting import source_transfer_schema
from tests.databricks_spark_support import run_databricks_spark, spark_sql_connect
from tests.postgres_support import connector_settings

pytestmark = [pytest.mark.databricks_docker, pytest.mark.postgres]

HOST = "dbc-12345678.cloud.databricks.com"
WORKSPACE_URL = f"https://{HOST}"
GENERATION = "2026-10-15T12:00:00.000000"
# Open-source Spark only accepts Delta tables by three-part name in its built-in catalog.
CATALOG = "spark_catalog"

SOURCE_COLUMNS = (
    "id INTEGER, small SMALLINT, big BIGINT, label TEXT, ready BOOLEAN, score REAL, "
    "weight DOUBLE PRECISION, day DATE, occurred TIMESTAMP, seen TIMESTAMPTZ, payload BYTEA, "
    "amount NUMERIC(10,2), uid UUID, doc JSONB, tags TEXT[], stay DATERANGE, price MONEY, "
    "tiers MONEY[]"
)
ROWS: list[tuple[Any, ...]] = [
    (
        7,
        -3,
        2**60,
        "it's `quoted` ? \\ é",
        True,
        1.5,
        0.1,
        date(2026, 10, 21),
        datetime(2026, 10, 21, 12, 30, 0, 123456),
        datetime(2026, 10, 21, 12, 30, tzinfo=UTC),
        b"\x00\xffpayload",
        Decimal("123.45"),
        "6f1c1f0e-7f0a-4c55-9d8c-0a1b2c3d4e5f",
        '{"a": 1}',
        '{x,"y,z"}',
        "[2026-10-21,2026-10-22)",
        "1234.50",
        "{1234.50,NULL}",
    ),
    (8, *(None,) * 9, b"", *(None,) * 7),
]


@pytest.fixture(scope="module")
def spark_endpoint() -> Iterator[str]:
    with run_databricks_spark() as endpoint:
        connection = spark_sql_connect(endpoint)()
        try:
            for schema in ("analytics", "staging"):
                connection.cursor().execute(f"CREATE SCHEMA {CATALOG}.{schema}")
        finally:
            connection.close()
        yield endpoint


@pytest.fixture
def source_rows(postgres_credentials) -> dict[str, str]:
    connection = connect_postgres(postgres_credentials, connector_settings())
    try:
        with connection.cursor() as cursor:
            cursor.execute(f"CREATE TABLE public.docker_source ({SOURCE_COLUMNS})")
            cursor.executemany(
                "INSERT INTO public.docker_source VALUES "
                "(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,"
                "%s::numeric::money,%s::numeric[]::money[])",
                ROWS,
            )
        connection.commit()
    finally:
        connection.close()
    return postgres_credentials


def _destination(endpoint: str) -> DatabricksConnector:
    warehouse = SimpleNamespace(state="RUNNING", enable_serverless_compute=False)
    workspace = SimpleNamespace(warehouses=SimpleNamespace(get=lambda **_: warehouse))
    return DatabricksConnector(
        get_settings().model_copy(
            update={
                "pipeline_enable_databricks": True,
                "pipeline_enable_databricks_writer": True,
                "pipeline_allowed_https_hosts": HOST,
                "pipeline_databricks_staging_schema": f"{CATALOG}.staging",
                "pipeline_databricks_startup_contract_verified": True,
                "pipeline_databricks_metadata_visibility_verified": True,
            }
        ),
        workspace_client_factory=lambda **_: workspace,
        sql_connect=spark_sql_connect(endpoint),
    )


def _credentials() -> dict[str, Any]:
    return {
        "workspace_url": WORKSPACE_URL,
        "token": "synthetic-api-token",
        "compute_kind": "warehouse",
        "compute_id": "warehouse-1",
        "http_path": "sql/1.0/warehouses/warehouse-1",
        "startup_policy": "manual",
        "connection_generation": GENERATION,
        "_publication_event": lambda *_args, **_kwargs: None,
    }


def _target(table: str) -> DatabricksTableLocator:
    return DatabricksTableLocator(
        workspace_id=databricks_workspace_id(WORKSPACE_URL),
        catalog=CATALOG,
        schema="analytics",
        table=table,
        connection_generation=GENERATION,
    )


def test_postgres_types_survive_create_append_and_replace(spark_endpoint, source_rows) -> None:
    source = PostgresConnector(connector_settings())
    source_locator = postgres_table("public", "docker_source")
    schema = source_transfer_schema(source.inspect_object(source_rows, source_locator))
    destination = _destination(spark_endpoint)
    credentials = _credentials()
    target = _target("orders")

    for policy, copies in (
        (DatabricksCreatePolicy(), 1),
        (DatabricksAppendPolicy(), 2),
        (DatabricksReplacePolicy(), 1),
    ):
        run_id = str(uuid.uuid4())
        submitted_at_ms = int(time.time() * 1000)
        session = destination.prepare_destination(
            credentials, target, schema, policy, run_id=run_id
        )
        for batch in source.extract(
            source_rows, source_locator, batch_rows=100, batch_bytes=10_000
        ):
            destination.write_batch(session, batch)
        manifest = destination.finalize(session)

        assert manifest.rows == len(ROWS)
        assert manifest.details["staging_cleanup_pending"] == "false"
        stored = [
            row
            for batch in destination.extract(
                credentials, target, batch_rows=100, batch_bytes=10_000
            )
            for row in batch.frame.iter_rows()
        ]
        assert sorted(stored, key=lambda row: row[0]) == [
            row for row in ROWS for _ in range(copies)
        ]
        # The run marker in Delta history is how an uncertain publication is confirmed.
        assert (
            destination.reconcile_publication(
                credentials, target, submission_id=run_id, submitted_at_ms=submitted_at_ms
            )
            == "committed"
        )

    inspected = destination.inspect_object(credentials, target)
    assert {column.name: column.data_type for column in inspected.columns} == {
        "id": "Int32",
        "small": "Int16",
        "big": "Int64",
        "label": "String",
        "ready": "Boolean",
        "score": "Float32",
        "weight": "Float64",
        "day": "Date",
        "occurred": "Datetime(time_unit='us', time_zone=None)",
        "seen": "Datetime(time_unit='us', time_zone='UTC')",
        "payload": "Binary",
        "amount": "Decimal(precision=10, scale=2)",
        **dict.fromkeys(("uid", "doc", "tags", "stay", "price", "tiers"), "String"),
    }


def _numbers(count: int, label: str | None = "x") -> tuple[ObjectSchema, TransferBatch]:
    frame = pl.DataFrame(
        {"id": range(count), "label": [label] * count},
        schema={"id": pl.Int32, "label": pl.String},
    )
    schema = ObjectSchema(
        locator=postgres_table("public", "numbers"),
        columns=tuple(ColumnSchema(name, str(dtype)) for name, dtype in frame.schema.items()),
    )
    return schema, TransferBatch(frame, count, int(frame.estimated_size()), 1)


def test_a_batch_loads_with_one_staging_commit(spark_endpoint) -> None:
    destination = _destination(spark_endpoint)
    schema, batch = _numbers(20_000)
    session = destination.prepare_destination(
        _credentials(),
        _target("numbers"),
        schema,
        DatabricksCreatePolicy(),
        run_id=str(uuid.uuid4()),
    )
    destination.write_batch(session, batch)

    cursor = spark_sql_connect(spark_endpoint)().cursor()
    cursor.execute(f"DESCRIBE HISTORY {CATALOG}.staging.{session.staging_name}")
    assert len(cursor.fetchall()) == 2  # CREATE TABLE and one INSERT
    destination.finalize(session)
    cursor.execute(f"SELECT count(*), sum(id) FROM {CATALOG}.analytics.numbers")
    assert cursor.fetchall() == [(20_000, sum(range(20_000)))]


def test_a_staged_value_that_does_not_fit_stops_the_load(spark_endpoint) -> None:
    destination = _destination(spark_endpoint)
    schema, _batch = _numbers(1)
    session = destination.prepare_destination(
        _credentials(),
        _target("overflow"),
        schema,
        DatabricksCreatePolicy(),
        run_id=str(uuid.uuid4()),
    )
    frame = pl.DataFrame({"id": [2**40], "label": ["x"]})
    with pytest.raises(ConnectorError):
        destination.write_batch(session, TransferBatch(frame, 1, 8, 1))
    cursor = spark_sql_connect(spark_endpoint)().cursor()
    cursor.execute(f"SELECT count(*) FROM {CATALOG}.staging.{session.staging_name}")
    assert cursor.fetchall() == [(0,)]
    assert destination.abort(session) is AbortResult.ROLLED_BACK


def test_a_constraint_violation_is_a_definite_failure(spark_endpoint) -> None:
    cursor = spark_sql_connect(spark_endpoint)().cursor()
    cursor.execute(
        f"CREATE TABLE {CATALOG}.analytics.strict (id INT, label STRING NOT NULL) USING DELTA"
    )
    destination = _destination(spark_endpoint)
    schema, batch = _numbers(3, label=None)
    events: list[str] = []
    credentials = {**_credentials(), "_publication_event": lambda event, **_: events.append(event)}
    session = destination.prepare_destination(
        credentials, _target("strict"), schema, DatabricksAppendPolicy(), run_id=str(uuid.uuid4())
    )
    destination.write_batch(session, batch)

    with pytest.raises(ConnectorError) as rejected:
        destination.finalize(session)

    assert rejected.value.code is TransferErrorCode.DESTINATION_CONFLICT
    assert destination.abort(session) is AbortResult.ROLLED_BACK
    assert events[-2:] == ["publish_rejected", "abort_confirmed"]
    cursor.execute(f"SELECT count(*) FROM {CATALOG}.analytics.strict")
    assert cursor.fetchall() == [(0,)]
