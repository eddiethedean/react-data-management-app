"""PostgreSQL connector tests against an ephemeral testing.postgresql instance."""

from __future__ import annotations

import json
import logging
import os
from datetime import date
from decimal import Decimal
from typing import LiteralString

import polars as pl
import psycopg
import pytest
from psycopg import sql

from app.connectors import postgres as postgres_module
from app.connectors.base import AbortResult, ColumnSchema, LoadSession, ObjectSchema, TransferBatch
from app.connectors.csv_source import CsvSourceConnector
from app.connectors.errors import ConnectorError, TransferErrorCode
from app.connectors.locators import (
    CsvUploadLocator,
    PostgresAppendPolicy,
    PostgresReplacePolicy,
    PostgresUpsertPolicy,
    postgres_table,
)
from app.connectors.postgres import PostgresConnector, connect, drop_abandoned_staging
from app.services.column_casting import source_transfer_schema
from app.services.csv_uploads import inspect_csv
from tests.postgres_support import connector_settings

pytestmark = pytest.mark.postgres


def _schema(locator) -> ObjectSchema:
    return ObjectSchema(
        locator=locator,
        columns=(
            ColumnSchema(name="event_id", data_type="Int64"),
            ColumnSchema(name="unit_name", data_type="Utf8"),
            ColumnSchema(name="ready", data_type="Boolean"),
            ColumnSchema(name="score", data_type="Float64"),
            ColumnSchema(name="occurred", data_type="Date"),
        ),
        primary_key=("event_id", "unit_name"),
    )


def _frame() -> pl.DataFrame:
    return pl.DataFrame(
        {
            "event_id": [1, 2, None],
            "unit_name": ["Alpha", "Bravo", "Charlie"],
            "ready": [True, False, None],
            "score": [1.5, None, 3.25],
            "occurred": [date(2026, 1, 15), date(2026, 2, 1), None],
        }
    )


def _key_frame() -> pl.DataFrame:
    return pl.DataFrame(
        {
            "event_id": [1, 2],
            "unit_name": ["Alpha", "Bravo"],
            "ready": [True, False],
            "score": [1.5, 2.0],
            "occurred": [date(2026, 1, 15), date(2026, 2, 1)],
        }
    )


def _frame_with_primary_key() -> pl.DataFrame:
    return pl.DataFrame(
        {
            "event_id": [1, 2, 3],
            "unit_name": ["Alpha", "Bravo", "Charlie"],
            "ready": [True, False, None],
            "score": [1.5, None, 3.25],
            "occurred": [date(2026, 1, 15), date(2026, 2, 1), None],
        }
    )


def _fetchall(credentials, query: LiteralString, params=None) -> list:
    conn = connect(credentials, connector_settings())
    try:
        with conn.cursor() as cursor:
            cursor.execute(query, params)
            return list(cursor.fetchall())
    finally:
        conn.close()


def _execute(credentials, statement: LiteralString) -> None:
    conn = connect(credentials, connector_settings())
    try:
        with conn.cursor() as cursor:
            cursor.execute(statement)
        conn.commit()
    finally:
        conn.close()


def _load(
    credentials,
    locator,
    policy,
    frame: pl.DataFrame,
    run_id: str,
    schema: ObjectSchema | None = None,
):
    connector = PostgresConnector(connector_settings())
    session = connector.prepare_destination(
        credentials, locator, schema or _schema(locator), policy, run_id=run_id
    )
    connector.write_batch(
        session,
        TransferBatch(
            frame=frame,
            row_count=frame.height,
            byte_count=int(frame.estimated_size()),
            sequence=1,
        ),
    )
    return connector.finalize(session)


@pytest.mark.parametrize("mode", ["append", "replace"])
def test_postgres_existing_target_is_not_recreated_if_dropped_after_preflight(
    postgres_credentials, mode
) -> None:
    connector = PostgresConnector(connector_settings())
    locator = postgres_table("public", "removed_destination")
    schema = ObjectSchema(locator=locator, columns=(ColumnSchema(name="id", data_type="Int64"),))
    policy = (
        PostgresAppendPolicy(allow_create=False)
        if mode == "append"
        else PostgresReplacePolicy(allow_create=False)
    )
    _execute(postgres_credentials, "CREATE TABLE public.removed_destination (id BIGINT)")
    assert connector.preflight_destination(postgres_credentials, locator, schema, policy)
    _execute(postgres_credentials, "DROP TABLE public.removed_destination")
    with pytest.raises(ConnectorError) as readiness_error:
        connector.preflight_destination(postgres_credentials, locator, schema, policy)
    assert readiness_error.value.code == TransferErrorCode.DESTINATION_NOT_FOUND
    with pytest.raises(ConnectorError) as load_error:
        connector.prepare_destination(
            postgres_credentials, locator, schema, policy, run_id="dropped-target"
        )
    assert load_error.value.code == TransferErrorCode.DESTINATION_NOT_FOUND
    assert _fetchall(postgres_credentials, "SELECT to_regclass('public.removed_destination')") == [
        (None,)
    ]


@pytest.mark.parametrize("unsafe", [False, True])
def test_postgres_double_precision_to_real_checks_value_preservation(
    postgres_credentials, unsafe
) -> None:
    _execute(postgres_credentials, "CREATE TABLE public.float_source (value DOUBLE PRECISION)")
    _execute(postgres_credentials, "CREATE TABLE public.float_destination (value REAL)")
    _execute(
        postgres_credentials,
        "INSERT INTO public.float_source VALUES (16777217.0)"
        if unsafe
        else "INSERT INTO public.float_source VALUES (16777216.0), ('Infinity'), ('NaN'), (NULL)",
    )
    if unsafe:
        with pytest.raises(ConnectorError) as excinfo:
            _transfer(
                postgres_credentials,
                "float_source",
                "float_destination",
                PostgresAppendPolicy(),
                "float-rounding",
            )
        assert excinfo.value.code == TransferErrorCode.SCHEMA_DRIFT
        assert _fetchall(postgres_credentials, "SELECT value FROM public.float_destination") == []
    else:
        _transfer(
            postgres_credentials,
            "float_source",
            "float_destination",
            PostgresAppendPolicy(),
            "float-exact",
        )
        results = _fetchall(
            postgres_credentials, "SELECT value::text FROM public.float_destination ORDER BY value"
        )
        assert results == [("1.6777216e+07",), ("Infinity",), ("NaN",), (None,)]


def test_postgres_health_and_catalog(postgres_credentials) -> None:
    connector = PostgresConnector(connector_settings())
    health = connector.test_connection(postgres_credentials)
    assert health.status == "connected"
    assert "PostgreSQL" in health.server_identity
    namespaces = {item.name for item in connector.list_namespaces(postgres_credentials)}
    assert "public" in namespaces
    _execute(
        postgres_credentials,
        """
        CREATE TABLE public.readiness_events (
            event_id BIGINT PRIMARY KEY,
            unit_name TEXT,
            UNIQUE (unit_name)
        )
        """,
    )
    page = connector.list_objects(postgres_credentials, "public")
    names = [item.name for item in page.items]
    assert "readiness_events" in names
    locator = postgres_table("public", "readiness_events")
    inspected = connector.inspect_object(postgres_credentials, locator)
    assert inspected.primary_key == ("event_id",)
    assert inspected.unique_constraints == (("unit_name",),)
    assert {column.name for column in inspected.columns} == {"event_id", "unit_name"}


def test_postgres_inspect_missing_table(postgres_credentials) -> None:
    connector = PostgresConnector(connector_settings())
    with pytest.raises(ConnectorError) as excinfo:
        connector.inspect_object(postgres_credentials, postgres_table("public", "missing_table"))
    assert excinfo.value.code == TransferErrorCode.SOURCE_NOT_FOUND


def test_postgres_rejects_quoted_and_injected_identifiers(postgres_credentials) -> None:
    connector = PostgresConnector(connector_settings())
    with pytest.raises(ConnectorError) as injected:
        connector.list_objects(postgres_credentials, "public;drop")
    assert injected.value.code == TransferErrorCode.UNSUPPORTED_TYPE
    with pytest.raises(ConnectorError) as quoted:
        connector.list_objects(postgres_credentials, "odd-name")
    assert quoted.value.code == TransferErrorCode.UNSUPPORTED_TYPE


def test_postgres_extract_mixed_types_nulls_and_batches(postgres_credentials) -> None:
    _execute(
        postgres_credentials,
        """
        CREATE TABLE public.source_events (
            event_id BIGINT,
            unit_name TEXT,
            ready BOOLEAN,
            score DOUBLE PRECISION,
            occurred DATE
        )
        """,
    )
    conn = connect(postgres_credentials, connector_settings())
    try:
        with conn.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO public.source_events VALUES (%s, %s, %s, %s, %s)",
                [
                    (1, "Alpha", True, 1.5, date(2026, 1, 15)),
                    (2, "Bravo", False, None, date(2026, 2, 1)),
                    (None, "Charlie", None, 3.25, None),
                ],
            )
        conn.commit()
    finally:
        conn.close()

    connector = PostgresConnector(connector_settings())
    locator = postgres_table("public", "source_events")
    batches = list(connector.extract(postgres_credentials, locator, batch_rows=2, batch_bytes=1024))
    assert [batch.row_count for batch in batches] == [2, 1]
    combined = pl.concat([batch.frame for batch in batches])
    assert combined.height == 3
    assert combined["event_id"].null_count() == 1
    assert combined["unit_name"].to_list() == ["Alpha", "Bravo", "Charlie"]
    assert combined.to_dicts() == [
        {
            "event_id": 1,
            "unit_name": "Alpha",
            "ready": True,
            "score": 1.5,
            "occurred": date(2026, 1, 15),
        },
        {
            "event_id": 2,
            "unit_name": "Bravo",
            "ready": False,
            "score": None,
            "occurred": date(2026, 2, 1),
        },
        {
            "event_id": None,
            "unit_name": "Charlie",
            "ready": None,
            "score": 3.25,
            "occurred": None,
        },
    ]


def test_postgres_extract_preserves_special_text_values(postgres_credentials) -> None:
    _execute(postgres_credentials, "CREATE TABLE public.special_values (value TEXT)")
    values = [None, "", r"\N", 'a,"quoted"\nline']
    conn = connect(postgres_credentials, connector_settings())
    try:
        with conn.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO public.special_values VALUES (%s)", [(value,) for value in values]
            )
        conn.commit()
    finally:
        conn.close()

    batches = list(
        PostgresConnector(connector_settings()).extract(
            postgres_credentials,
            postgres_table("public", "special_values"),
            batch_rows=10,
            batch_bytes=10_000,
        )
    )

    assert pl.concat([batch.frame for batch in batches])["value"].to_list() == values


def test_postgres_extract_preserves_calendar_intervals_as_text(postgres_credentials) -> None:
    _execute(
        postgres_credentials,
        "CREATE TABLE public.calendar_intervals (value INTERVAL)",
    )
    _execute(
        postgres_credentials,
        "INSERT INTO public.calendar_intervals VALUES (INTERVAL '1 month'), (INTERVAL '2 days')",
    )

    connector = PostgresConnector(connector_settings())
    locator = postgres_table("public", "calendar_intervals")
    schema = connector.inspect_object(postgres_credentials, locator)
    batches = list(
        connector.extract(postgres_credentials, locator, batch_rows=10, batch_bytes=1024)
    )

    assert schema.columns[0].data_type == "interval"
    assert batches[0].frame.schema["value"] == pl.String
    assert batches[0].frame["value"].to_list() == ["P1M", "P2D"]


def test_postgres_types_without_a_polars_dtype_round_trip_as_text(postgres_credentials) -> None:
    columns = """
        id INTEGER PRIMARY KEY, uid UUID, doc JSON, docb JSONB, tags TEXT[], nums INTEGER[],
        host INET, net CIDR, span INT4RANGE, spot POINT, bits BIT(3), mood public.mood,
        price MONEY, fixed CHARACTER(4)
    """
    _execute(postgres_credentials, "CREATE TYPE public.mood AS ENUM ('calm', 'busy')")
    conn = connect(postgres_credentials, connector_settings())
    try:
        for table in ("native_source", "native_destination"):
            conn.execute(
                sql.SQL("CREATE TABLE public.{} ({})").format(
                    sql.Identifier(table),
                    sql.SQL(columns),  # pyright: ignore[reportArgumentType]
                )
            )
        conn.execute(
            """
            INSERT INTO public.native_source VALUES
            (1, '6f1c1f0e-7f0a-4c55-9d8c-0a1b2c3d4e5f', '{"a": 1}', '{"b": [1, 2]}',
             '{x,"y,z"}', '{1,2}', '10.0.0.1', '10.0.0.0/8', '[1,3)', '(1,2)', '101', 'busy',
             1234.5, 'ab'),
            (2, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL)
            """
        )
        conn.commit()
    finally:
        conn.close()

    connector = PostgresConnector(connector_settings())
    source = postgres_table("public", "native_source")
    schema = connector.inspect_object(postgres_credentials, source)
    frame = pl.concat(
        [
            batch.frame
            for batch in connector.extract(
                postgres_credentials, source, batch_rows=10, batch_bytes=100_000
            )
        ]
    )
    assert set(frame.dtypes[1:]) == {pl.String}
    assert frame["tags"].to_list() == ['{x,"y,z"}', None]
    assert frame["price"].to_list() == ["1234.50", None]
    assert frame["fixed"].to_list() == ["ab  ", None]

    # Existing typed columns parse the text; new tables store it as TEXT.
    transfer_schema = source_transfer_schema(schema)
    assert {column.data_type for column in transfer_schema.columns} == {
        "integer",
        "text",
        "character",
        "money",
    }
    for table in ("native_destination", "created_destination"):
        destination = postgres_table("public", table)
        if table == "native_destination":
            connector.preflight_destination(
                postgres_credentials, destination, transfer_schema, PostgresAppendPolicy()
            )
        manifest = _load(
            postgres_credentials,
            destination,
            PostgresAppendPolicy(),
            frame,
            f"native-{table}",
            schema=transfer_schema,
        )
        assert manifest.rows == 2
    assert _fetchall(
        postgres_credentials, "SELECT * FROM public.native_source ORDER BY id"
    ) == _fetchall(postgres_credentials, "SELECT * FROM public.native_destination ORDER BY id")
    assert _fetchall(
        postgres_credentials,
        "SELECT DISTINCT data_type FROM information_schema.columns "
        "WHERE table_name = 'created_destination' ORDER BY data_type",
    ) == [("bigint",), ("numeric",), ("text",)]


def _transfer(credentials, source: str, destination: str, policy, run_id: str):
    connector = PostgresConnector(connector_settings())
    locator = postgres_table("public", source)
    schema = source_transfer_schema(connector.inspect_object(credentials, locator))
    frame = pl.concat(
        [
            batch.frame
            for batch in connector.extract(credentials, locator, batch_rows=10, batch_bytes=100_000)
        ]
    )
    target = postgres_table("public", destination)
    connector.preflight_destination(credentials, target, schema, policy)
    return _load(credentials, target, policy, frame, run_id, schema=schema)


_WRAPPED_TYPES: tuple[LiteralString, ...] = (
    "CREATE DOMAIN public.tenth AS NUMERIC(10, 1)",
    "CREATE DOMAIN public.nested_tenth AS public.tenth",
    "CREATE DOMAIN public.tenths AS NUMERIC(10, 1)[]",
    "CREATE DOMAIN public.nested_tenths AS public.tenths",
    "CREATE DOMAIN public.local_times AS TIMESTAMP[]",
    "CREATE DOMAIN public.local_time AS TIMESTAMP",
    "CREATE DOMAIN public.nested_local_time AS public.local_time",
    "CREATE DOMAIN public.zoned_times AS TIMESTAMPTZ[]",
    "CREATE TYPE public.precise_quote AS (amount NUMERIC(10, 2))",
    "CREATE TYPE public.rounded_quote AS (amount NUMERIC(10, 1))",
    "CREATE TYPE public.open_quote AS (amount NUMERIC)",
    "CREATE DOMAIN public.hundredth AS NUMERIC(10, 2)",
    "CREATE TYPE public.precise_range AS RANGE (subtype = public.hundredth)",
    "CREATE TYPE public.rounded_range AS RANGE (subtype = public.tenth)",
)


def _use_monetary_locale(credentials, locale: LiteralString) -> None:
    try:
        _execute(credentials, f"ALTER DATABASE test SET lc_monetary = '{locale}'")
    except psycopg.Error:
        if os.environ.get("CI"):
            raise
        pytest.skip(f"The {locale} locale is not installed")


@pytest.mark.parametrize(
    "policy",
    [
        PostgresAppendPolicy(),
        PostgresUpsertPolicy(conflict_columns=["id"], action="update"),
        PostgresReplacePolicy(),
    ],
    ids=["append", "upsert", "replace"],
)
def test_postgres_money_is_exact_with_a_decimal_comma_destination(
    postgres_credentials, policy
) -> None:
    for table in ("money_source", "money_destination"):
        _execute(
            postgres_credentials,
            f"CREATE TABLE public.{table} "
            "(id INTEGER PRIMARY KEY, price MONEY DEFAULT 1, tiers MONEY[] DEFAULT '{}')",
        )
    _execute(
        postgres_credentials,
        "INSERT INTO public.money_source VALUES (1, 1234.5, '{1234.5,NULL}'), "
        "(2, -0.01, '{}'), (3, NULL, NULL)",
    )
    _use_monetary_locale(postgres_credentials, "de_DE.UTF-8")

    _transfer(postgres_credentials, "money_source", "money_destination", policy, "money-locale")

    assert _fetchall(
        postgres_credentials,
        "SELECT price::numeric, tiers::numeric[] FROM public.money_destination ORDER BY id",
    ) == [
        (Decimal("1234.50"), [Decimal("1234.50"), None]),
        (Decimal("-0.01"), []),
        (None, None),
    ]


@pytest.mark.parametrize(
    ("destination_type", "column", "value", "native_types"),
    [
        ("MONEY", ColumnSchema(name="price", data_type="money"), "1234.50", ()),
        (
            "MONEY[]",
            ColumnSchema(name="price", data_type="text"),
            "{1234.50}",
            (("price", "money[]"),),
        ),
    ],
)
def test_postgres_money_rejects_a_destination_locale_that_would_round(
    postgres_credentials, destination_type: LiteralString, column, value: str, native_types
) -> None:
    _execute(
        postgres_credentials, f"CREATE TABLE public.money_destination (price {destination_type})"
    )
    _use_monetary_locale(postgres_credentials, "ja_JP.UTF-8")
    locator = postgres_table("public", "money_destination")

    with pytest.raises(ConnectorError, match="without rounding") as raised:
        _load(
            postgres_credentials,
            locator,
            PostgresAppendPolicy(),
            pl.DataFrame({"price": [value]}),
            "money-round",
            schema=ObjectSchema(
                locator=locator, columns=(column,), native_column_types=native_types
            ),
        )
    assert raised.value.code == TransferErrorCode.SCHEMA_DRIFT


@pytest.mark.parametrize(
    ("source_types", "destination_types"),
    [
        (("MONEY", "MONEY[]"), ("public.price", "public.prices")),
        (("public.price", "public.prices"), ("MONEY", "MONEY[]")),
        (("public.nested_price", "public.price[]"), ("public.nested_price", "public.price[]")),
        (("public.nested_price", "public.nested_prices"), ("MONEY", "public.nested_prices")),
    ],
)
def test_postgres_money_domains_are_exact_with_a_decimal_comma_locale(
    postgres_credentials,
    source_types: tuple[LiteralString, LiteralString],
    destination_types: tuple[LiteralString, LiteralString],
) -> None:
    definitions: tuple[LiteralString, ...] = (
        "CREATE DOMAIN public.price AS MONEY",
        "CREATE DOMAIN public.nested_price AS public.price",
        "CREATE DOMAIN public.prices AS MONEY[]",
        "CREATE DOMAIN public.nested_prices AS public.prices",
        f"CREATE TABLE public.money_source (price {source_types[0]}, tiers {source_types[1]})",
        "INSERT INTO public.money_source VALUES (1234.5::money, ARRAY[1234.5::money, NULL])",
        f"CREATE TABLE public.money_destination "
        f"(price {destination_types[0]}, tiers {destination_types[1]})",
    )
    for definition in definitions:
        _execute(postgres_credentials, definition)
    _use_monetary_locale(postgres_credentials, "de_DE.UTF-8")

    _transfer(
        postgres_credentials,
        "money_source",
        "money_destination",
        PostgresAppendPolicy(),
        "money-domain",
    )

    assert _fetchall(
        postgres_credentials,
        "SELECT price::numeric, tiers::numeric[] FROM public.money_destination",
    ) == [(Decimal("1234.50"), [Decimal("1234.50"), None])]


@pytest.mark.parametrize(
    ("source_type", "destination_type", "value"),
    [
        ("NUMERIC(10, 2)", "public.nested_tenth", "1.55"),
        ("TIMESTAMPTZ", "public.nested_local_time", "2024-01-01 10:00+05"),
    ],
)
def test_postgres_scalar_values_cannot_change_in_a_domain_over_a_domain(
    postgres_credentials,
    source_type: LiteralString,
    destination_type: LiteralString,
    value: LiteralString,
) -> None:
    for definition in _WRAPPED_TYPES:
        _execute(postgres_credentials, definition)
    _execute(postgres_credentials, f"CREATE TABLE public.typed_source (value {source_type})")
    _execute(postgres_credentials, f"INSERT INTO public.typed_source VALUES ('{value}')")
    _execute(
        postgres_credentials, f"CREATE TABLE public.typed_destination (value {destination_type})"
    )

    with pytest.raises(ConnectorError) as raised:
        _transfer(
            postgres_credentials,
            "typed_source",
            "typed_destination",
            PostgresAppendPolicy(),
            "nested-domain",
        )
    assert raised.value.code == TransferErrorCode.SCHEMA_DRIFT


@pytest.mark.parametrize("column_type", ["public.quote", "public.quote[]", "public.price_range"])
def test_postgres_rejects_money_nested_in_other_types(
    postgres_credentials, column_type: LiteralString
) -> None:
    _execute(postgres_credentials, "CREATE TYPE public.quote AS (label TEXT, price MONEY)")
    _execute(postgres_credentials, "CREATE TYPE public.price_range AS RANGE (subtype = MONEY)")
    _execute(postgres_credentials, f"CREATE TABLE public.nested_money (quote {column_type})")

    with pytest.raises(ConnectorError, match="cannot be transferred safely: quote") as raised:
        list(
            PostgresConnector(connector_settings()).extract(
                postgres_credentials,
                postgres_table("public", "nested_money"),
                batch_rows=10,
                batch_bytes=1024,
            )
        )
    assert raised.value.code == TransferErrorCode.UNSUPPORTED_TYPE


@pytest.mark.parametrize(
    ("source_type", "destination_type", "value", "allowed"),
    [
        ("NUMERIC(10, 2)[]", "NUMERIC(10, 1)[]", "{1.55}", False),
        ("TIMESTAMPTZ[]", "TIMESTAMP[]", "{2024-01-01 10:00+05}", False),
        ("TSTZRANGE", "TSRANGE", "[2024-01-01 10:00+05,2024-01-02 10:00+05)", False),
        ("DOUBLE PRECISION[]", "REAL[]", "{0.123456789}", False),
        ("JSONB", "NUMERIC(10, 1)", "1.55", False),
        ("NUMERIC(10, 2)[]", "NUMERIC(10, 2)[]", "{1.55}", True),
        ("NUMERIC(10, 2)[]", "NUMERIC[]", "{1.55}", True),
        ("TIMESTAMPTZ(3)[]", "TIMESTAMPTZ[]", "{2024-01-01 10:00+05}", True),
        ("INTEGER[]", "BIGINT[]", "{1}", True),
        ("NUMERIC(10, 2)[]", "TEXT", "{1.55}", True),
        # Domains, and domains over domains, behave as the types beneath them.
        ("NUMERIC(10, 2)[]", "public.tenths", "{1.55}", False),
        ("NUMERIC(10, 2)[]", "public.nested_tenths", "{1.55}", False),
        ("NUMERIC(10, 2)[]", "public.tenth[]", "{1.55}", False),
        ("TIMESTAMPTZ[]", "public.local_times", "{2024-01-01 10:00+05}", False),
        ("public.tenths", "public.nested_tenths", "{1.5}", True),
        ("public.tenths", "NUMERIC(10, 1)[]", "{1.5}", True),
        ("public.zoned_times", "public.zoned_times", "{2024-01-01 10:00+05}", True),
        # Composites and custom ranges are compared by their members.
        ("public.precise_quote", "public.rounded_quote", "(1.55)", False),
        ("public.rounded_quote", "public.precise_quote", "(1.5)", False),
        ("public.precise_quote", "public.precise_quote", "(1.55)", True),
        ("public.precise_quote", "public.open_quote", "(1.55)", True),
        ("public.precise_range", "public.rounded_range", "[1.55,2.55)", False),
        ("public.precise_range", "public.precise_range", "[1.55,2.55)", True),
        ("TSRANGE", "DATERANGE", '["2024-01-01 10:00","2024-01-02 10:00")', False),
    ],
)
def test_postgres_text_carried_values_cannot_change_in_an_existing_column(
    postgres_credentials,
    source_type: LiteralString,
    destination_type: LiteralString,
    value: str,
    allowed: bool,
) -> None:
    for definition in _WRAPPED_TYPES:
        _execute(postgres_credentials, definition)
    _execute(postgres_credentials, f"CREATE TABLE public.typed_source (value {source_type})")
    _execute(
        postgres_credentials, f"CREATE TABLE public.typed_destination (value {destination_type})"
    )
    conn = connect(postgres_credentials, connector_settings())
    try:
        conn.execute(
            sql.SQL("INSERT INTO public.typed_source VALUES ({})").format(sql.Literal(value))
        )
        conn.commit()
    finally:
        conn.close()

    def transfer() -> None:
        _transfer(
            postgres_credentials,
            "typed_source",
            "typed_destination",
            PostgresAppendPolicy(),
            "typed-text",
        )

    if allowed:
        transfer()
        assert _fetchall(
            postgres_credentials,
            "SELECT s.value::text = d.value::text "
            "FROM public.typed_source s, public.typed_destination d",
        ) == [(True,)]
        return
    with pytest.raises(ConnectorError, match="Use the same type or a text column") as raised:
        transfer()
    assert raised.value.code == TransferErrorCode.SCHEMA_DRIFT
    assert "Destination column value" in raised.value.field_errors


_RATES_SCHEMA = ObjectSchema(
    locator=postgres_table("public", "rates_source"),
    columns=(ColumnSchema(name="rates", data_type="text"),),
    native_column_types=(("rates", "numeric(10,2)[]"),),
)


def test_postgres_destination_columns_cannot_change_after_validation(
    postgres_credentials, monkeypatch
) -> None:
    _execute(postgres_credentials, "CREATE TABLE public.rates (rates NUMERIC(10, 2)[])")

    def narrow_destination() -> None:
        conn = connect(postgres_credentials, connector_settings())
        try:
            conn.execute("SET lock_timeout = '200ms'")
            with pytest.raises(psycopg.errors.LockNotAvailable):
                conn.execute("ALTER TABLE public.rates ALTER COLUMN rates TYPE NUMERIC(10, 1)[]")
        finally:
            conn.close()

    validate = postgres_module._validate_destination_column_casts

    def validate_then_narrow(cursor, locator, source_schema) -> None:
        validate(cursor, locator, source_schema)
        narrow_destination()

    monkeypatch.setattr(postgres_module, "_validate_destination_column_casts", validate_then_narrow)
    connector = PostgresConnector(connector_settings())
    session = connector.prepare_destination(
        postgres_credentials,
        postgres_table("public", "rates"),
        _RATES_SCHEMA,
        PostgresAppendPolicy(),
        run_id="locked-schema",
    )
    frame = pl.DataFrame({"rates": ["{1.55}"]})
    connector.write_batch(session, TransferBatch(frame, 1, 6, 1))
    narrow_destination()
    connector.finalize(session)

    assert _fetchall(postgres_credentials, "SELECT rates::text FROM public.rates") == [("{1.55}",)]


def test_postgres_validates_a_destination_created_by_another_session(
    postgres_credentials, monkeypatch
) -> None:
    lock = postgres_module._lock_existing_destination
    calls = []

    def create_after_first_check(cursor, locator, **options) -> bool:
        exists = lock(cursor, locator, **options)
        if not calls:
            _execute(postgres_credentials, "CREATE TABLE public.rates (rates NUMERIC(10, 1)[])")
        calls.append(exists)
        return exists

    monkeypatch.setattr(postgres_module, "_lock_existing_destination", create_after_first_check)

    with pytest.raises(ConnectorError, match="Use the same type or a text column"):
        _load(
            postgres_credentials,
            postgres_table("public", "rates"),
            PostgresAppendPolicy(),
            pl.DataFrame({"rates": ["{1.55}"]}),
            "created-elsewhere",
            schema=_RATES_SCHEMA,
        )
    assert calls == [False, True]
    assert _fetchall(postgres_credentials, "SELECT * FROM public.rates") == []


def test_postgres_nested_dates_and_floats_ignore_server_format_settings(
    postgres_credentials,
) -> None:
    for table in ("format_source", "format_destination"):
        _execute(
            postgres_credentials,
            f"CREATE TABLE public.{table} (stay DATERANGE, days DATE[], spot POINT)",
        )
    _execute(
        postgres_credentials,
        "INSERT INTO public.format_source VALUES "
        "('[2024-02-03,2024-03-04)', '{2024-02-03}', '(0.1,0.30000000000000004)')",
    )
    _execute(postgres_credentials, "ALTER DATABASE test SET datestyle = 'SQL, DMY'")
    _execute(postgres_credentials, "ALTER DATABASE test SET extra_float_digits = 0")
    connector = PostgresConnector(connector_settings())
    source = postgres_table("public", "format_source")
    schema = source_transfer_schema(connector.inspect_object(postgres_credentials, source))
    frame = next(
        connector.extract(postgres_credentials, source, batch_rows=10, batch_bytes=10_000)
    ).frame

    _execute(postgres_credentials, "ALTER DATABASE test SET datestyle = 'SQL, MDY'")
    _load(
        postgres_credentials,
        postgres_table("public", "format_destination"),
        PostgresAppendPolicy(),
        frame,
        "format-settings",
        schema=schema,
    )

    assert _fetchall(
        postgres_credentials,
        "SELECT lower(stay) = DATE '2024-02-03', upper(stay) = DATE '2024-03-04', "
        "days[1] = DATE '2024-02-03', spot[1] = 0.30000000000000004::float8 "
        "FROM public.format_destination",
    ) == [(True, True, True, True)]


@pytest.mark.parametrize(
    ("column_type", "value", "message"),
    [
        ("NUMERIC(10, 2)", "NaN", "Source column amount contains NaN"),
        ("DATE", "infinity", "date or time value"),
        ("TIMESTAMP", "-infinity", "date or time value"),
        ("TIME", "24:00", "date or time value"),
    ],
)
def test_postgres_extract_rejects_values_that_polars_cannot_hold(
    postgres_credentials, column_type: LiteralString, value: str, message: str
) -> None:
    conn = connect(postgres_credentials, connector_settings())
    try:
        conn.execute(
            sql.SQL("CREATE TABLE public.special_source (amount {})").format(sql.SQL(column_type))
        )
        conn.execute(
            sql.SQL("INSERT INTO public.special_source VALUES (NULL), ({})").format(
                sql.Literal(value)
            )
        )
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(ConnectorError, match=message) as raised:
        list(
            PostgresConnector(connector_settings()).extract(
                postgres_credentials,
                postgres_table("public", "special_source"),
                batch_rows=10,
                batch_bytes=1024,
            )
        )
    assert raised.value.code == TransferErrorCode.UNSUPPORTED_TYPE
    assert raised.value.retryable is False


@pytest.mark.parametrize(
    ("precision", "scale", "value"),
    [
        (29, 9, Decimal("12345678901234567890.123456789")),
        (40, 39, Decimal("1e-39")),
        (50, 10, Decimal("1234567890123456789012345678901234567890.1234567890")),
        (38, 38, Decimal("1e-38")),
    ],
)
def test_postgres_decimal_round_trip_preserves_values(
    postgres_credentials, precision: int, scale: int, value: Decimal
) -> None:
    conn = connect(postgres_credentials, connector_settings())
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                sql.SQL("CREATE TABLE public.decimal_source (amount NUMERIC({}, {}))").format(
                    sql.Literal(precision), sql.Literal(scale)
                )
            )
            cursor.executemany("INSERT INTO public.decimal_source VALUES (%s)", [(value,), (None,)])
        conn.commit()
    finally:
        conn.close()

    source = PostgresConnector(connector_settings())
    locator = postgres_table("public", "decimal_source")
    schema = source.inspect_object(postgres_credentials, locator)
    batches = list(source.extract(postgres_credentials, locator, batch_rows=1, batch_bytes=10_000))
    frame = pl.concat([batch.frame for batch in batches])
    assert frame["amount"].dtype == (
        pl.String if precision > 38 else pl.Decimal(precision=precision, scale=scale)
    )
    assert [Decimal(item) if item is not None else None for item in frame["amount"]] == [
        value,
        None,
    ]

    manifest = _load(
        postgres_credentials,
        postgres_table("public", "decimal_destination"),
        PostgresAppendPolicy(),
        frame,
        "decimal-round-trip",
        schema=schema,
    )
    assert manifest.rows == 2
    assert _fetchall(
        postgres_credentials,
        "SELECT amount FROM public.decimal_destination ORDER BY amount NULLS LAST",
    ) == [(value,), (None,)]


def test_postgres_creates_timestamp_for_parameterized_polars_datetime(
    postgres_credentials,
) -> None:
    frame = pl.DataFrame({"occurred": [date(2026, 9, 17)]}).with_columns(
        pl.col("occurred").cast(pl.Datetime("us"))
    )
    locator = postgres_table("public", "datetime_destination")
    schema = ObjectSchema(
        locator=locator,
        columns=(ColumnSchema(name="occurred", data_type=str(frame.schema["occurred"])),),
    )
    connector = PostgresConnector(connector_settings())
    session = connector.prepare_destination(
        postgres_credentials,
        locator,
        schema,
        PostgresAppendPolicy(),
        run_id="parameterized-datetime",
    )
    connector.write_batch(
        session,
        TransferBatch(
            frame=frame,
            row_count=frame.height,
            byte_count=int(frame.estimated_size()),
            sequence=1,
        ),
    )
    connector.finalize(session)

    assert _fetchall(
        postgres_credentials,
        """
        SELECT data_type
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'datetime_destination'
        """,
    ) == [("timestamp without time zone",)]


def test_postgres_preserves_timezone_aware_timestamps(postgres_credentials) -> None:
    _execute(postgres_credentials, "CREATE TABLE public.timezone_source (occurred TIMESTAMPTZ)")
    _execute(
        postgres_credentials,
        "INSERT INTO public.timezone_source VALUES ('2026-09-17 08:00:00-04')",
    )
    connector = PostgresConnector(connector_settings())
    source_locator = postgres_table("public", "timezone_source")
    source_schema = connector.inspect_object(postgres_credentials, source_locator)
    batch = next(
        connector.extract(
            postgres_credentials,
            source_locator,
            batch_rows=100,
            batch_bytes=10_000,
        )
    )

    destination_locator = postgres_table("public", "timezone_destination")
    session = connector.prepare_destination(
        postgres_credentials,
        destination_locator,
        source_schema,
        PostgresAppendPolicy(),
        run_id="timezone-destination",
    )
    connector.write_batch(session, batch)
    connector.finalize(session)

    assert batch.frame.schema["occurred"] == pl.Datetime("us", time_zone="UTC")
    assert _fetchall(
        postgres_credentials,
        "SELECT data_type FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = 'timezone_destination'",
    ) == [("timestamp with time zone",)]
    assert (
        _fetchall(
            postgres_credentials,
            "SELECT EXTRACT(EPOCH FROM destination.occurred), "
            "EXTRACT(EPOCH FROM source.occurred) "
            "FROM public.timezone_destination AS destination, "
            "public.timezone_source AS source",
        )[0][0]
        == _fetchall(
            postgres_credentials,
            "SELECT EXTRACT(EPOCH FROM source.occurred) FROM public.timezone_source AS source",
        )[0][0]
    )


@pytest.mark.parametrize("write_mode", ["append", "upsert"])
@pytest.mark.parametrize("phase", ["preflight", "prepare"])
def test_postgres_rejects_timezone_aware_source_into_existing_naive_timestamp(
    postgres_credentials, write_mode: str, phase: str
) -> None:
    _execute(
        postgres_credentials,
        "CREATE TABLE public.timezone_mismatch_source "
        "(id INTEGER PRIMARY KEY, occurred TIMESTAMPTZ)",
    )
    _execute(
        postgres_credentials,
        "CREATE TABLE public.timezone_mismatch_target (id INTEGER PRIMARY KEY, occurred TIMESTAMP)",
    )
    connector = PostgresConnector(connector_settings())
    source_schema = connector.inspect_object(
        postgres_credentials, postgres_table("public", "timezone_mismatch_source")
    )
    policy = (
        PostgresAppendPolicy()
        if write_mode == "append"
        else PostgresUpsertPolicy(conflict_columns=["id"], action="update")
    )

    with pytest.raises(ConnectorError, match="must both preserve or both omit time zone") as exc:
        if phase == "preflight":
            connector.preflight_destination(
                postgres_credentials,
                postgres_table("public", "timezone_mismatch_target"),
                source_schema,
                policy,
            )
        else:
            connector.prepare_destination(
                postgres_credentials,
                postgres_table("public", "timezone_mismatch_target"),
                source_schema,
                policy,
                run_id=f"timezone-mismatch-{write_mode}",
            )

    assert exc.value.code == TransferErrorCode.SCHEMA_DRIFT


def test_postgres_real_source_creates_real_destination(postgres_credentials) -> None:
    _execute(postgres_credentials, "CREATE TABLE public.real_source (score REAL)")
    _execute(postgres_credentials, "INSERT INTO public.real_source VALUES (1.25)")
    connector = PostgresConnector(connector_settings())
    source_locator = postgres_table("public", "real_source")
    source_schema = connector.inspect_object(postgres_credentials, source_locator)
    destination_locator = postgres_table("public", "real_destination")
    session = connector.prepare_destination(
        postgres_credentials,
        destination_locator,
        source_schema,
        PostgresAppendPolicy(),
        run_id="real-destination",
    )
    for batch in connector.extract(
        postgres_credentials, source_locator, batch_rows=100, batch_bytes=10_000
    ):
        connector.write_batch(session, batch)
    connector.finalize(session)

    assert _fetchall(
        postgres_credentials,
        "SELECT pg_typeof(score)::text, score FROM public.real_destination",
    ) == [("real", 1.25)]


@pytest.mark.parametrize(
    ("target_type", "value"),
    [
        ("REAL", 1_000_000_001),
        ("DOUBLE PRECISION", 9_007_199_254_740_993),
    ],
)
def test_postgres_rejects_integer_values_rounded_by_float_destinations(
    postgres_credentials, target_type: str, value: int
) -> None:
    locator = postgres_table("public", "integer_float_target")
    if target_type == "REAL":
        _execute(
            postgres_credentials,
            "CREATE TABLE public.integer_float_target (value REAL)",
        )
    else:
        _execute(
            postgres_credentials,
            "CREATE TABLE public.integer_float_target (value DOUBLE PRECISION)",
        )
    _execute(postgres_credentials, "INSERT INTO public.integer_float_target VALUES (7)")
    schema = ObjectSchema(
        locator=locator,
        columns=(ColumnSchema(name="value", data_type="Int64"),),
    )
    frame = pl.DataFrame({"value": [value]}, schema={"value": pl.Int64})
    connector = PostgresConnector(connector_settings())
    session = connector.prepare_destination(
        postgres_credentials,
        locator,
        schema,
        PostgresAppendPolicy(),
        run_id="integer-float-loss",
    )

    with pytest.raises(
        ConnectorError, match="cannot store every source integer exactly"
    ) as excinfo:
        connector.write_batch(
            session,
            TransferBatch(
                frame=frame,
                row_count=frame.height,
                byte_count=int(frame.estimated_size()),
                sequence=1,
            ),
        )

    assert excinfo.value.code == TransferErrorCode.SCHEMA_DRIFT
    assert "Destination column value" in excinfo.value.field_errors
    assert connector.abort(session) == AbortResult.ROLLED_BACK
    assert _fetchall(postgres_credentials, "SELECT value FROM public.integer_float_target") == [
        (7.0,)
    ]
    assert (
        _fetchall(
            postgres_credentials,
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_name = %s",
            (session.staging_name,),
        )
        == []
    )


@pytest.mark.parametrize(
    ("target_type", "values"),
    [
        ("REAL", [2**24, 2**24 + 2, -(2**24 + 2), None]),
        ("DOUBLE PRECISION", [2**53, 2**53 + 2, -(2**53 + 2), None]),
    ],
)
def test_postgres_allows_exact_integer_values_in_float_destinations(
    postgres_credentials, target_type: str, values: list[int | None]
) -> None:
    locator = postgres_table("public", "integer_float_exact_target")
    if target_type == "REAL":
        _execute(
            postgres_credentials,
            "CREATE TABLE public.integer_float_exact_target (value REAL)",
        )
    else:
        _execute(
            postgres_credentials,
            "CREATE TABLE public.integer_float_exact_target (value DOUBLE PRECISION)",
        )
    schema = ObjectSchema(
        locator=locator,
        columns=(ColumnSchema(name="value", data_type="Int64", nullable=True),),
    )
    frame = pl.DataFrame({"value": values}, schema={"value": pl.Int64})
    connector = PostgresConnector(connector_settings())
    session = connector.prepare_destination(
        postgres_credentials,
        locator,
        schema,
        PostgresAppendPolicy(),
        run_id="integer-float-exact",
    )
    connector.write_batch(
        session,
        TransferBatch(
            frame=frame,
            row_count=frame.height,
            byte_count=int(frame.estimated_size()),
            sequence=1,
        ),
    )
    connector.finalize(session)

    actual = [
        row[0]
        for row in _fetchall(
            postgres_credentials, "SELECT value FROM public.integer_float_exact_target"
        )
    ]
    assert [Decimal.from_float(value) if value is not None else None for value in actual] == [
        Decimal(value) if value is not None else None for value in values
    ]


@pytest.mark.parametrize(
    ("source_sql", "target_sql", "reason"),
    [
        pytest.param(
            "CREATE TABLE incoming (value TIMETZ)",
            "CREATE TABLE outgoing (value TIME)",
            "cannot preserve the source time zone",
            id="timezone",
        ),
        pytest.param(
            "CREATE TABLE incoming (value NUMERIC)",
            "CREATE TABLE outgoing (value NUMERIC(10, 2))",
            "cannot safely store",
            id="unbounded-decimal",
        ),
    ],
)
def test_postgres_preflight_rejects_lossy_types(
    postgres_credentials, source_sql, target_sql, reason
) -> None:
    _execute(postgres_credentials, source_sql)
    _execute(postgres_credentials, target_sql)
    connector = PostgresConnector(connector_settings())
    source_schema = connector.inspect_object(
        postgres_credentials, postgres_table("public", "incoming")
    )
    with pytest.raises(ConnectorError, match=reason):
        connector.preflight_destination(
            postgres_credentials,
            postgres_table("public", "outgoing"),
            source_schema,
            PostgresAppendPolicy(),
        )


def test_postgres_bytea_source_round_trips_into_a_new_destination(postgres_credentials) -> None:
    source_values = [b"", b"\x00", b"\\", bytes(range(256))]
    connection = connect(postgres_credentials, connector_settings())
    try:
        with connection.cursor() as cursor:
            cursor.execute("CREATE TABLE public.bytea_source (id INTEGER, payload BYTEA)")
            cursor.executemany(
                "INSERT INTO public.bytea_source VALUES (%s, %s)",
                list(enumerate(source_values)),
            )
        connection.commit()
    finally:
        connection.close()

    connector = PostgresConnector(connector_settings())
    source_locator = postgres_table("public", "bytea_source")
    source_schema = connector.inspect_object(postgres_credentials, source_locator)
    batch = next(
        connector.extract(
            postgres_credentials,
            source_locator,
            batch_rows=100,
            batch_bytes=10_000,
        )
    )
    destination_locator = postgres_table("public", "bytea_destination")
    session = connector.prepare_destination(
        postgres_credentials,
        destination_locator,
        source_schema,
        PostgresAppendPolicy(),
        run_id="bytea-destination",
    )
    connector.write_batch(session, batch)
    manifest = connector.finalize(session)

    assert manifest.rows == len(source_values)
    assert _fetchall(
        postgres_credentials,
        """
        SELECT data_type
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'bytea_destination'
          AND column_name = 'payload'
        """,
    ) == [("bytea",)]
    assert _fetchall(
        postgres_credentials,
        "SELECT id, payload FROM public.bytea_destination ORDER BY id",
    ) == list(enumerate(source_values))


def test_postgres_skips_generated_destination_columns(postgres_credentials) -> None:
    _execute(
        postgres_credentials,
        """
        CREATE TABLE public.generated_destination (
            id INTEGER,
            doubled INTEGER GENERATED ALWAYS AS (id * 2) STORED
        )
        """,
    )
    locator = postgres_table("public", "generated_destination")
    schema = ObjectSchema(
        locator=locator,
        columns=(
            ColumnSchema(name="id", data_type="Int32"),
            ColumnSchema(name="doubled", data_type="Int32"),
        ),
    )
    connector = PostgresConnector(connector_settings())
    session = connector.prepare_destination(
        postgres_credentials,
        locator,
        schema,
        PostgresAppendPolicy(),
        run_id="generated-destination",
    )
    connector.write_batch(
        session,
        TransferBatch(
            frame=pl.DataFrame({"id": [3], "doubled": [6]}),
            row_count=1,
            byte_count=16,
            sequence=1,
        ),
    )
    manifest = connector.finalize(session)

    assert manifest.rows == 1
    assert _fetchall(
        postgres_credentials,
        "SELECT id, doubled FROM public.generated_destination",
    ) == [(3, 6)]


@pytest.mark.parametrize(
    ("column_definition", "sequence_kind"),
    [
        ("SERIAL", "serial"),
        ("BIGSERIAL", "bigserial"),
        ("INTEGER GENERATED ALWAYS AS IDENTITY", "identity-always"),
    ],
)
def test_postgres_advances_owned_sequences_after_explicit_import(
    postgres_credentials, column_definition: LiteralString, sequence_kind: str
) -> None:
    locator = postgres_table("public", "serial_sequence_destination")
    _execute(
        postgres_credentials,
        f"CREATE TABLE public.serial_sequence_destination ("
        f"id {column_definition} PRIMARY KEY, label TEXT)",
    )
    schema = ObjectSchema(
        locator=locator,
        columns=(
            ColumnSchema(name="id", data_type="Int64"),
            ColumnSchema(name="label", data_type="Utf8"),
        ),
    )
    frame = pl.DataFrame({"id": [41, 42], "label": ["first", "second"]})
    connector = PostgresConnector(connector_settings())

    connector.preflight_destination(postgres_credentials, locator, schema, PostgresAppendPolicy())
    manifest = _load(
        postgres_credentials,
        locator,
        PostgresAppendPolicy(),
        frame,
        run_id=f"sequence-{sequence_kind}",
        schema=schema,
    )
    _execute(
        postgres_credentials,
        "INSERT INTO public.serial_sequence_destination (label) VALUES ('generated')",
    )

    assert manifest.rows == 2
    assert _fetchall(
        postgres_credentials,
        "SELECT id, label FROM public.serial_sequence_destination ORDER BY id",
    ) == [(41, "first"), (42, "second"), (43, "generated")]


def test_postgres_skips_generated_numeric_columns_during_decimal_validation(
    postgres_credentials,
) -> None:
    _execute(
        postgres_credentials,
        "CREATE TABLE public.generated_numeric_source (id INTEGER, amount NUMERIC)",
    )
    _execute(
        postgres_credentials,
        "INSERT INTO public.generated_numeric_source VALUES (3, 6)",
    )
    _execute(
        postgres_credentials,
        "CREATE TABLE public.generated_numeric_target ("
        "id INTEGER, amount NUMERIC(10, 2) GENERATED ALWAYS AS (id * 2) STORED)",
    )
    connector = PostgresConnector(connector_settings())
    source_locator = postgres_table("public", "generated_numeric_source")
    target_locator = postgres_table("public", "generated_numeric_target")
    source_schema = connector.inspect_object(postgres_credentials, source_locator)

    connector.preflight_destination(
        postgres_credentials, target_locator, source_schema, PostgresAppendPolicy()
    )
    session = connector.prepare_destination(
        postgres_credentials,
        target_locator,
        source_schema,
        PostgresAppendPolicy(),
        run_id="generated-numeric-destination",
    )
    for batch in connector.extract(
        postgres_credentials, source_locator, batch_rows=100, batch_bytes=10_000
    ):
        connector.write_batch(session, batch)
    connector.finalize(session)

    assert _fetchall(
        postgres_credentials,
        "SELECT id, amount FROM public.generated_numeric_target",
    ) == [(3, Decimal("6.00"))]


def test_csv_decimal_values_round_trip_to_postgres_numeric(postgres_credentials) -> None:
    content = b"amount,rate\n9007199254740993.01,1\n1,2.5\n-2.50,3.25\n"
    inspection = inspect_csv("precise.csv", content)
    credentials = {
        "content": content,
        "delimiter": inspection.delimiter,
        "columns": json.dumps([column.name for column in inspection.columns]),
        "column_types": json.dumps([column.inferred_type for column in inspection.columns]),
        "column_decimal_specs": json.dumps(
            [
                {"precision": column.decimal_precision, "scale": column.decimal_scale}
                for column in inspection.columns
            ]
        ),
    }
    source_locator = CsvUploadLocator(
        upload_id="00000000-0000-0000-0000-000000000001",
        checksum_sha256="0" * 64,
    )
    source = CsvSourceConnector()
    source_schema = source.inspect_object(credentials, source_locator)
    batches = list(source.extract(credentials, source_locator, batch_rows=1_000, batch_bytes=1_024))
    destination_locator = postgres_table("public", "precise_csv_decimals")
    destination_schema = ObjectSchema(
        locator=destination_locator,
        columns=source_schema.columns,
    )
    destination = PostgresConnector(connector_settings())
    session = destination.prepare_destination(
        postgres_credentials,
        destination_locator,
        destination_schema,
        PostgresAppendPolicy(),
        run_id="csv-decimal-round-trip",
    )
    try:
        for batch in batches:
            destination.write_batch(session, batch)
        manifest = destination.finalize(session)
    except Exception:
        destination.abort(session)
        raise

    assert manifest.rows == 3
    assert _fetchall(
        postgres_credentials,
        "SELECT amount, rate, pg_typeof(amount)::text "
        "FROM public.precise_csv_decimals ORDER BY amount",
    ) == [
        (Decimal("-2.50"), Decimal("3.25"), "numeric"),
        (Decimal("1.00"), Decimal("2.50"), "numeric"),
        (Decimal("9007199254740993.01"), Decimal("1.00"), "numeric"),
    ]


def test_csv_decimal_append_rejects_existing_numeric_scale_that_would_round(
    postgres_credentials,
) -> None:
    _execute(
        postgres_credentials,
        "CREATE TABLE public.csv_decimal_scale_guard (amount NUMERIC(10, 2))",
    )
    _execute(
        postgres_credentials,
        "INSERT INTO public.csv_decimal_scale_guard VALUES (8.88)",
    )
    content = b'amount\n"1.2345 "\n'
    inspection = inspect_csv("scale.csv", content)
    credentials = {
        "content": content,
        "delimiter": inspection.delimiter,
        "columns": json.dumps([column.name for column in inspection.columns]),
        "column_types": json.dumps([column.inferred_type for column in inspection.columns]),
        "column_decimal_specs": json.dumps(
            [
                {"precision": column.decimal_precision, "scale": column.decimal_scale}
                for column in inspection.columns
            ]
        ),
    }
    source = CsvSourceConnector()
    source_locator = CsvUploadLocator(
        upload_id="00000000-0000-0000-0000-000000000001",
        checksum_sha256="0" * 64,
    )
    source_schema = source.inspect_object(credentials, source_locator)
    destination_locator = postgres_table("public", "csv_decimal_scale_guard")
    destination = PostgresConnector(connector_settings())

    with pytest.raises(ConnectorError) as excinfo:
        destination.prepare_destination(
            postgres_credentials,
            destination_locator,
            source_schema,
            PostgresAppendPolicy(),
            run_id="csv-decimal-scale-guard",
        )

    assert excinfo.value.code == TransferErrorCode.SCHEMA_DRIFT
    assert "without rounding" in str(excinfo.value)
    assert _fetchall(
        postgres_credentials,
        "SELECT amount FROM public.csv_decimal_scale_guard",
    ) == [(Decimal("8.88"),)]


def test_postgres_extract_uses_repeatable_read_snapshot(postgres_credentials, monkeypatch) -> None:
    assert _fetchall(postgres_credentials, "SHOW default_transaction_isolation") == [
        ("read committed",)
    ]
    _execute(
        postgres_credentials,
        "CREATE TABLE public.snapshot_events (event_id BIGINT, unit_name TEXT)",
    )
    _execute(
        postgres_credentials,
        "INSERT INTO public.snapshot_events VALUES (1, 'Alpha'), (2, 'Bravo')",
    )

    original_connect = connect
    captured = {}

    def capture_connection(credentials, settings):
        connection = original_connect(credentials, settings)
        captured["connection"] = connection
        return connection

    monkeypatch.setattr("app.connectors.postgres.connect", capture_connection)
    connector = PostgresConnector(connector_settings())
    iterator = connector.extract(
        postgres_credentials,
        postgres_table("public", "snapshot_events"),
        batch_rows=1,
        batch_bytes=1024,
    )
    first = next(iterator)
    with captured["connection"].cursor() as cursor:
        cursor.execute("SHOW transaction_isolation")
        assert cursor.fetchone()[0] == "repeatable read"
    remaining = list(iterator)

    assert [first.row_count, *[batch.row_count for batch in remaining]] == [1, 1]


def test_postgres_append_creates_schema_and_staging(postgres_credentials) -> None:
    locator = postgres_table("ops", "events")
    manifest = _load(
        postgres_credentials,
        locator,
        PostgresAppendPolicy(),
        _frame_with_primary_key(),
        "append-1",
    )
    assert manifest.rows == 3
    rows = _fetchall(
        postgres_credentials, "SELECT event_id, unit_name FROM ops.events ORDER BY unit_name"
    )
    assert [row[1] for row in rows] == ["Alpha", "Bravo", "Charlie"]
    leftover = _fetchall(
        postgres_credentials,
        "SELECT table_name FROM information_schema.tables WHERE table_name LIKE 'dm_stage_%'",
    )
    assert leftover == []


@pytest.mark.parametrize(
    ("mode", "policy", "source_rows", "expected_rows"),
    [
        (
            "append",
            PostgresAppendPolicy(),
            [(2, "updated row"), (3, "new row")],
            [(1, "prior row"), (2, "updated row"), (3, "new row")],
        ),
        (
            "upsert",
            PostgresUpsertPolicy(conflict_columns=["id"], action="update"),
            [(1, "updated row"), (2, "new row")],
            [(1, "updated row"), (2, "new row")],
        ),
        (
            "compatible-replace",
            PostgresReplacePolicy(schema_policy="require_compatible"),
            [(1, "updated row"), (2, "new row")],
            [(1, "updated row"), (2, "new row")],
        ),
        (
            "recreate",
            PostgresReplacePolicy(schema_policy="recreate"),
            [(1, "updated row"), (2, "new row")],
            [(1, "updated row"), (2, "new row")],
        ),
    ],
    ids=["append", "upsert", "compatible-replace", "recreate"],
)
def test_postgres_remove_action_matches_existing_target_write_mode(
    postgres_credentials, mode, policy, source_rows, expected_rows
) -> None:
    locator = postgres_table("ops", "guardrail_remove")
    _execute(postgres_credentials, "CREATE SCHEMA IF NOT EXISTS ops")
    _execute(
        postgres_credentials,
        "CREATE TABLE ops.guardrail_remove (id INTEGER PRIMARY KEY, ssn TEXT, note TEXT NOT NULL)",
    )
    _execute(
        postgres_credentials,
        "INSERT INTO ops.guardrail_remove (id, ssn, note) VALUES (1, 'SYNTHETIC-SSN', 'prior row')",
    )
    schema = ObjectSchema(
        locator=locator,
        columns=(
            ColumnSchema(name="id", data_type="Int32", nullable=False),
            ColumnSchema(name="note", data_type="String", nullable=False),
        ),
        primary_key=("id",),
        removed_columns=("ssn",),
    )
    _load(
        postgres_credentials,
        locator,
        policy,
        pl.DataFrame(
            {"id": [row[0] for row in source_rows], "note": [row[1] for row in source_rows]}
        ),
        f"remove-existing-sensitive-column-{mode}",
        schema=schema,
    )

    columns = _fetchall(
        postgres_credentials,
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'ops' AND table_name = 'guardrail_remove' "
        "ORDER BY ordinal_position",
    )
    rows = _fetchall(
        postgres_credentials,
        "SELECT id, note FROM ops.guardrail_remove ORDER BY id, note",
    )
    assert columns == [("id",), ("note",)]
    assert rows == expected_rows


def test_postgres_remove_action_rolls_back_with_aborted_transfer(postgres_credentials) -> None:
    locator = postgres_table("ops", "guardrail_remove_abort")
    _execute(postgres_credentials, "CREATE SCHEMA IF NOT EXISTS ops")
    _execute(
        postgres_credentials,
        "CREATE TABLE ops.guardrail_remove_abort (id INTEGER PRIMARY KEY, ssn TEXT)",
    )
    _execute(
        postgres_credentials,
        "INSERT INTO ops.guardrail_remove_abort (id, ssn) VALUES (1, 'SYNTHETIC-SSN')",
    )
    schema = ObjectSchema(
        locator=locator,
        columns=(ColumnSchema(name="id", data_type="Int32", nullable=False),),
        primary_key=("id",),
        removed_columns=("ssn",),
    )
    connector = PostgresConnector(connector_settings())
    session = connector.prepare_destination(
        postgres_credentials,
        locator,
        schema,
        PostgresAppendPolicy(),
        run_id="remove-existing-sensitive-column-abort",
    )

    connector.abort(session)

    columns = _fetchall(
        postgres_credentials,
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'ops' AND table_name = 'guardrail_remove_abort' "
        "ORDER BY ordinal_position",
    )
    rows = _fetchall(
        postgres_credentials,
        "SELECT id, ssn FROM ops.guardrail_remove_abort ORDER BY id",
    )
    assert columns == [("id",), ("ssn",)]
    assert rows == [(1, "SYNTHETIC-SSN")]


def test_postgres_remove_action_cannot_drop_existing_unique_keys(postgres_credentials) -> None:
    locator = postgres_table("ops", "guardrail_key_remove")
    _execute(postgres_credentials, "CREATE SCHEMA IF NOT EXISTS ops")
    _execute(
        postgres_credentials,
        "CREATE TABLE ops.guardrail_key_remove (ssn TEXT PRIMARY KEY, label TEXT)",
    )
    source_schema = ObjectSchema(
        locator=locator,
        columns=(
            ColumnSchema(name="ssn", data_type="String"),
            ColumnSchema(name="label", data_type="String"),
        ),
        primary_key=("ssn",),
        removed_columns=("ssn",),
    )
    connector = PostgresConnector(connector_settings())

    with pytest.raises(ConnectorError, match="required destination key"):
        connector.preflight_destination(
            postgres_credentials, locator, source_schema, PostgresAppendPolicy()
        )
    with pytest.raises(ConnectorError, match="required destination key"):
        connector.prepare_destination(
            postgres_credentials,
            locator,
            ObjectSchema(
                locator=locator,
                columns=(ColumnSchema(name="label", data_type="String"),),
                removed_columns=("ssn",),
            ),
            PostgresAppendPolicy(),
            run_id="guardrail-key-remove",
        )

    primary_key = _fetchall(
        postgres_credentials,
        "SELECT column_name FROM information_schema.key_column_usage "
        "WHERE table_schema = 'ops' AND table_name = 'guardrail_key_remove' "
        "AND constraint_name = 'guardrail_key_remove_pkey'",
    )
    assert primary_key == [("ssn",)]


@pytest.mark.parametrize(
    "index_definition",
    [
        "CREATE UNIQUE INDEX guardrail_dependency ON ops.guardrail_expression (lower(ssn))",
        "CREATE UNIQUE INDEX guardrail_dependency ON ops.guardrail_expression (label) WHERE ssn IS NOT NULL",
        "CREATE UNIQUE INDEX guardrail_dependency ON ops.guardrail_expression (ssn)",
    ],
    ids=["expression", "predicate", "column"],
)
def test_postgres_remove_protects_unique_index_dependencies(
    postgres_credentials, index_definition
) -> None:
    locator = postgres_table("ops", "guardrail_expression")
    _execute(postgres_credentials, "CREATE SCHEMA IF NOT EXISTS ops")
    _execute(
        postgres_credentials,
        "CREATE TABLE ops.guardrail_expression (id INTEGER PRIMARY KEY, ssn TEXT, label TEXT)",
    )
    _execute(postgres_credentials, index_definition)
    _execute(
        postgres_credentials,
        "INSERT INTO ops.guardrail_expression VALUES (1, 'synthetic-private', 'prior row')",
    )
    schema = ObjectSchema(
        locator=locator,
        columns=(
            ColumnSchema(name="id", data_type="Int32"),
            ColumnSchema(name="label", data_type="String"),
        ),
        removed_columns=("ssn",),
    )
    connector = PostgresConnector(connector_settings())
    with pytest.raises(ConnectorError, match="required destination key") as preflight:
        connector.preflight_destination(
            postgres_credentials, locator, schema, PostgresAppendPolicy()
        )
    assert "Destination column ssn" in preflight.value.field_errors

    # Preparation must repeat the protection even when preflight was bypassed
    # or the index was created after the route was submitted.
    with pytest.raises(ConnectorError, match="required destination key"):
        connector.prepare_destination(
            postgres_credentials,
            locator,
            schema,
            PostgresAppendPolicy(),
            run_id="guardrail-expression-remove",
        )
    assert _fetchall(
        postgres_credentials,
        "SELECT id, ssn, label FROM ops.guardrail_expression",
    ) == [(1, "synthetic-private", "prior row")]
    assert _fetchall(
        postgres_credentials,
        "SELECT indexname FROM pg_indexes WHERE schemaname = 'ops' "
        "AND tablename = 'guardrail_expression' AND indexname = 'guardrail_dependency'",
    ) == [("guardrail_dependency",)]


@pytest.mark.parametrize("topology", ["partition", "subpartition", "inheritance"])
@pytest.mark.parametrize(
    "index_definition",
    [
        "CREATE UNIQUE INDEX descendant_guardrail_key ON guardrail_children.guardrail_leaf (lower(ssn))",
        "CREATE UNIQUE INDEX descendant_guardrail_key ON guardrail_children.guardrail_leaf (label) WHERE ssn IS NOT NULL",
        "CREATE UNIQUE INDEX descendant_guardrail_key ON guardrail_children.guardrail_leaf (ssn)",
    ],
    ids=["expression", "predicate", "column"],
)
def test_postgres_remove_protects_descendant_unique_indexes(
    postgres_credentials, topology, index_definition
) -> None:
    locator = postgres_table("public", "guardrail_parent")
    _execute(postgres_credentials, "CREATE SCHEMA guardrail_children")
    if topology == "inheritance":
        _execute(
            postgres_credentials,
            "CREATE TABLE public.guardrail_parent (id INTEGER, ssn TEXT, label TEXT)",
        )
        # Inheritance permits different physical column positions. Protection
        # must use each descendant's identifiers rather than the parent's offsets.
        _execute(
            postgres_credentials,
            "CREATE TABLE guardrail_children.guardrail_leaf (ssn TEXT, label TEXT, id INTEGER)",
        )
        _execute(
            postgres_credentials,
            "ALTER TABLE guardrail_children.guardrail_leaf INHERIT public.guardrail_parent",
        )
    else:
        _execute(
            postgres_credentials,
            "CREATE TABLE public.guardrail_parent (id INTEGER, ssn TEXT, label TEXT) "
            "PARTITION BY RANGE (id)",
        )
        if topology == "subpartition":
            _execute(
                postgres_credentials,
                "CREATE TABLE guardrail_children.guardrail_middle PARTITION OF "
                "public.guardrail_parent FOR VALUES FROM (0) TO (100) PARTITION BY RANGE (id)",
            )
            _execute(
                postgres_credentials,
                "CREATE TABLE guardrail_children.guardrail_leaf PARTITION OF "
                "guardrail_children.guardrail_middle FOR VALUES FROM (0) TO (100)",
            )
        else:
            _execute(
                postgres_credentials,
                "CREATE TABLE guardrail_children.guardrail_leaf PARTITION OF "
                "public.guardrail_parent FOR VALUES FROM (0) TO (100)",
            )
    _execute(postgres_credentials, index_definition)
    _execute(
        postgres_credentials,
        "INSERT INTO guardrail_children.guardrail_leaf (id, ssn, label) "
        "VALUES (1, 'synthetic-private', 'prior row')",
    )
    schema = ObjectSchema(
        locator=locator,
        columns=(
            ColumnSchema(name="id", data_type="Int32"),
            ColumnSchema(name="label", data_type="String"),
        ),
        removed_columns=("ssn",),
    )
    connector = PostgresConnector(connector_settings())
    with pytest.raises(ConnectorError, match="required destination key") as preflight:
        connector.preflight_destination(
            postgres_credentials, locator, schema, PostgresAppendPolicy()
        )
    assert "Destination column ssn" in preflight.value.field_errors
    with pytest.raises(ConnectorError, match="required destination key"):
        connector.prepare_destination(
            postgres_credentials,
            locator,
            schema,
            PostgresAppendPolicy(),
            run_id="descendant-guardrail-remove",
        )
    assert _fetchall(
        postgres_credentials,
        "SELECT id, ssn, label FROM guardrail_children.guardrail_leaf",
    ) == [(1, "synthetic-private", "prior row")]
    assert _fetchall(
        postgres_credentials,
        "SELECT indexname FROM pg_indexes WHERE schemaname = 'guardrail_children' "
        "AND tablename = 'guardrail_leaf' AND indexname = 'descendant_guardrail_key'",
    ) == [("descendant_guardrail_key",)]


def test_postgres_remove_preserves_unrelated_partition_unique_index(postgres_credentials) -> None:
    locator = postgres_table("public", "guardrail_parent")
    _execute(
        postgres_credentials,
        "CREATE TABLE public.guardrail_parent (id INTEGER, ssn TEXT, label TEXT) "
        "PARTITION BY RANGE (id)",
    )
    _execute(
        postgres_credentials,
        "CREATE TABLE public.guardrail_leaf PARTITION OF public.guardrail_parent "
        "FOR VALUES FROM (0) TO (100)",
    )
    _execute(
        postgres_credentials,
        "CREATE UNIQUE INDEX unrelated_guardrail_key ON public.guardrail_leaf (lower(label))",
    )
    _execute(
        postgres_credentials,
        "INSERT INTO public.guardrail_parent VALUES (1, 'synthetic-private', 'prior row')",
    )
    schema = ObjectSchema(
        locator=locator,
        columns=(
            ColumnSchema(name="id", data_type="Int32"),
            ColumnSchema(name="label", data_type="String"),
        ),
        removed_columns=("ssn",),
    )
    PostgresConnector(connector_settings()).preflight_destination(
        postgres_credentials, locator, schema, PostgresAppendPolicy()
    )
    _load(
        postgres_credentials,
        locator,
        PostgresAppendPolicy(),
        pl.DataFrame({"id": [2], "label": ["new row"]}),
        "unrelated-partition-guardrail-remove",
        schema=schema,
    )
    assert _fetchall(
        postgres_credentials,
        "SELECT id, label FROM public.guardrail_parent ORDER BY id",
    ) == [(1, "prior row"), (2, "new row")]
    assert (
        _fetchall(
            postgres_credentials,
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = 'guardrail_leaf' AND column_name = 'ssn'",
        )
        == []
    )
    assert _fetchall(
        postgres_credentials,
        "SELECT indexname FROM pg_indexes WHERE schemaname = 'public' "
        "AND tablename = 'guardrail_leaf' AND indexname = 'unrelated_guardrail_key'",
    ) == [("unrelated_guardrail_key",)]


@pytest.mark.parametrize("topology", ["table", "partition", "subpartition"])
@pytest.mark.parametrize("finish", ["commit", "abort"])
def test_postgres_remove_serializes_concurrent_index_creation(
    postgres_credentials, monkeypatch, topology, finish
) -> None:
    import app.connectors.postgres as postgres

    locator = postgres_table("public", "guardrail_lock_parent")
    if topology == "table":
        _execute(
            postgres_credentials,
            "CREATE TABLE public.guardrail_lock_parent (id INTEGER, ssn TEXT, label TEXT)",
        )
        index_target = "public.guardrail_lock_parent"
    else:
        _execute(
            postgres_credentials,
            "CREATE TABLE public.guardrail_lock_parent (id INTEGER, ssn TEXT, label TEXT) "
            "PARTITION BY RANGE (id)",
        )
        if topology == "subpartition":
            _execute(
                postgres_credentials,
                "CREATE TABLE public.guardrail_lock_middle PARTITION OF public.guardrail_lock_parent "
                "FOR VALUES FROM (0) TO (100) PARTITION BY RANGE (id)",
            )
            _execute(
                postgres_credentials,
                "CREATE TABLE public.guardrail_lock_leaf PARTITION OF public.guardrail_lock_middle "
                "FOR VALUES FROM (0) TO (100)",
            )
        else:
            _execute(
                postgres_credentials,
                "CREATE TABLE public.guardrail_lock_leaf PARTITION OF public.guardrail_lock_parent "
                "FOR VALUES FROM (0) TO (100)",
            )
        index_target = "public.guardrail_lock_leaf"
    _execute(
        postgres_credentials,
        "INSERT INTO public.guardrail_lock_parent VALUES (1, 'synthetic-private', 'prior row')",
    )
    original_check = postgres._reject_removed_destination_keys
    attempted = []

    def check_with_concurrent_ddl(cursor, target, removed_columns):
        original_check(cursor, target, removed_columns)
        # A separate transaction tries to add the exact dependency just checked.
        # The timeout avoids relying on thread scheduling or arbitrary sleeps.
        with connect(postgres_credentials, connector_settings()) as concurrent:
            concurrent.execute("SET lock_timeout = '200ms'")
            with pytest.raises(psycopg.errors.LockNotAvailable):
                concurrent.execute(
                    f"CREATE UNIQUE INDEX racing_guardrail_key ON {index_target} (lower(ssn))"
                )
            concurrent.rollback()
        attempted.append(True)

    monkeypatch.setattr(postgres, "_reject_removed_destination_keys", check_with_concurrent_ddl)
    connector = PostgresConnector(connector_settings())
    schema = ObjectSchema(
        locator=locator,
        columns=(
            ColumnSchema(name="id", data_type="Int32"),
            ColumnSchema(name="label", data_type="String"),
        ),
        removed_columns=("ssn",),
    )
    session = connector.prepare_destination(
        postgres_credentials, locator, schema, PostgresAppendPolicy(), run_id="guardrail-lock"
    )
    try:
        assert attempted
        frame = pl.DataFrame({"id": [2], "label": ["new row"]})
        connector.write_batch(
            session,
            TransferBatch(
                frame=frame, row_count=1, byte_count=int(frame.estimated_size()), sequence=1
            ),
        )
        # Protection must survive preparation and every batch until completion.
        with connect(postgres_credentials, connector_settings()) as concurrent:
            concurrent.execute("SET lock_timeout = '200ms'")
            with pytest.raises(psycopg.errors.LockNotAvailable):
                concurrent.execute(
                    f"CREATE UNIQUE INDEX pending_guardrail_key ON {index_target} (lower(label))"
                )
            concurrent.rollback()
        if finish == "commit":
            connector.finalize(session)
        else:
            connector.abort(session)
    finally:
        connector.abort(session)

    # Both completion paths release the lock; rollback restores the source
    # column and commit preserves only the intended transformed schema.
    with connect(postgres_credentials, connector_settings()) as concurrent:
        concurrent.execute("SET lock_timeout = '1s'")
        concurrent.execute(
            f"CREATE UNIQUE INDEX completed_guardrail_key ON {index_target} (lower(label))"
        )
    rows = _fetchall(
        postgres_credentials,
        "SELECT id, label FROM public.guardrail_lock_parent ORDER BY id",
    )
    assert rows == (
        [(1, "prior row"), (2, "new row")] if finish == "commit" else [(1, "prior row")]
    )
    columns = _fetchall(
        postgres_credentials,
        "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' "
        "AND table_name = 'guardrail_lock_parent' AND column_name = 'ssn'",
    )
    assert columns == ([] if finish == "commit" else [("ssn",)])


def test_postgres_remove_checks_target_created_during_preparation(
    postgres_credentials, monkeypatch
) -> None:
    locator = postgres_table("public", "guardrail_created_late")
    original_execute = psycopg.Cursor.execute
    created = []

    def execute_with_concurrent_target(
        cursor, query: LiteralString | bytes | sql.SQL | sql.Composed, params=None, **kwargs
    ):
        rendered = (
            query.as_string(cursor.connection) if isinstance(query, sql.Composable) else query
        )
        if (
            not created
            and isinstance(rendered, str)
            and rendered.startswith('CREATE TABLE IF NOT EXISTS "public"."guardrail_created_late"')
        ):
            # The existence query saw no target, but a different transaction
            # creates one just before CREATE IF NOT EXISTS reaches PostgreSQL.
            created.append(True)
            with connect(postgres_credentials, connector_settings()) as concurrent:
                concurrent.execute("SET lock_timeout = '1s'")
                concurrent.execute(
                    "CREATE TABLE public.guardrail_created_late (id INTEGER, ssn TEXT, label TEXT)"
                )
                concurrent.execute(
                    "CREATE UNIQUE INDEX late_guardrail_key ON public.guardrail_created_late (lower(ssn))"
                )
                concurrent.execute(
                    "INSERT INTO public.guardrail_created_late VALUES (1, 'synthetic-private', 'prior row')"
                )
        return original_execute(cursor, query, params, **kwargs)

    monkeypatch.setattr(psycopg.Cursor, "execute", execute_with_concurrent_target)
    schema = ObjectSchema(
        locator=locator,
        columns=(
            ColumnSchema(name="id", data_type="Int32"),
            ColumnSchema(name="label", data_type="String"),
        ),
        removed_columns=("ssn",),
    )
    with pytest.raises(ConnectorError, match="required destination key"):
        PostgresConnector(connector_settings()).prepare_destination(
            postgres_credentials,
            locator,
            schema,
            PostgresAppendPolicy(),
            run_id="guardrail-created-late",
        )
    assert created
    assert _fetchall(
        postgres_credentials,
        "SELECT id, ssn, label FROM public.guardrail_created_late",
    ) == [(1, "synthetic-private", "prior row")]
    assert _fetchall(
        postgres_credentials,
        "SELECT indexname FROM pg_indexes WHERE schemaname = 'public' "
        "AND tablename = 'guardrail_created_late' AND indexname = 'late_guardrail_key'",
    ) == [("late_guardrail_key",)]


def test_postgres_copy_errors_are_sanitized(postgres_credentials) -> None:
    marker = "AUDIT_SYNTHETIC_PRIVATE_CELL"
    _execute(postgres_credentials, "CREATE TABLE public.log_dest (id INTEGER)")
    connector = PostgresConnector(connector_settings())
    locator = postgres_table("public", "log_dest")
    schema = ObjectSchema(
        locator=locator,
        columns=(ColumnSchema(name="id", data_type="String"),),
    )
    session = connector.prepare_destination(
        postgres_credentials, locator, schema, PostgresAppendPolicy(), run_id="safe-copy-error"
    )
    try:
        with pytest.raises(ConnectorError) as excinfo:
            connector.write_batch(
                session,
                TransferBatch(
                    frame=pl.DataFrame({"id": [marker]}),
                    row_count=1,
                    byte_count=len(marker),
                    sequence=1,
                ),
            )
    finally:
        connector.abort(session)

    assert marker not in str(excinfo.value)
    assert excinfo.value.code == TransferErrorCode.SCHEMA_DRIFT
    assert "22P02" in str(excinfo.value)


def test_postgres_abort_does_not_log_source_error_context(caplog) -> None:
    marker = "AUDIT_SYNTHETIC_PRIVATE_CELL"

    class FailingRollbackConnection:
        def rollback(self) -> None:
            raise RuntimeError("rollback failed")

        def close(self) -> None:
            return None

    connector = PostgresConnector(connector_settings())
    connector._load_conn = FailingRollbackConnection()  # type: ignore[assignment]
    with caplog.at_level(logging.WARNING, logger="app.connectors.postgres"):
        try:
            raise ValueError(marker)
        except ValueError:
            connector.abort(
                LoadSession(
                    locator=postgres_table("public", "log_dest"),
                    write_policy=PostgresAppendPolicy(),
                    staging_name="dm_stage_test",
                    columns=("id",),
                )
            )

    assert marker not in caplog.text
    assert "RuntimeError" in caplog.text


def test_postgres_upsert_composite_key_update_and_ignore(postgres_credentials) -> None:
    _execute(
        postgres_credentials,
        """
        CREATE TABLE public.keyed_events (
            event_id BIGINT NOT NULL,
            unit_name TEXT NOT NULL,
            ready BOOLEAN,
            score DOUBLE PRECISION,
            occurred DATE,
            PRIMARY KEY (event_id, unit_name)
        )
        """,
    )
    locator = postgres_table("public", "keyed_events")
    first = _key_frame()
    _load(postgres_credentials, locator, PostgresAppendPolicy(), first, "upsert-seed")

    updated = first.with_columns(pl.lit(9.9).alias("score"))
    ignored = _load(
        postgres_credentials,
        locator,
        PostgresUpsertPolicy(conflict_columns=["event_id", "unit_name"], action="ignore"),
        updated,
        "upsert-ignore",
    )
    assert ignored.rows == 0
    scores = _fetchall(
        postgres_credentials, "SELECT score FROM public.keyed_events ORDER BY event_id"
    )
    assert [row[0] for row in scores] == [1.5, 2.0]

    replaced = _load(
        postgres_credentials,
        locator,
        PostgresUpsertPolicy(conflict_columns=["event_id", "unit_name"], action="update"),
        updated,
        "upsert-update",
    )
    assert replaced.rows == 2
    scores = _fetchall(
        postgres_credentials, "SELECT score FROM public.keyed_events ORDER BY event_id"
    )
    assert [row[0] for row in scores] == [9.9, 9.9]


def test_postgres_upsert_avoids_user_sequence_column_collision(postgres_credentials) -> None:
    _execute(
        postgres_credentials,
        "CREATE TABLE public.sequence_destination (id INTEGER PRIMARY KEY, dm_row_number INTEGER)",
    )
    locator = postgres_table("public", "sequence_destination")
    schema = ObjectSchema(
        locator=locator,
        columns=(
            ColumnSchema(name="id", data_type="Int32"),
            ColumnSchema(name="dm_row_number", data_type="Int32"),
        ),
    )
    connector = PostgresConnector(connector_settings())
    session = connector.prepare_destination(
        postgres_credentials,
        locator,
        schema,
        PostgresUpsertPolicy(conflict_columns=["id"], action="update"),
        run_id="sequence-collision",
    )

    assert session.metadata["staging_sequence"] != "dm_row_number"
    connector.write_batch(
        session,
        TransferBatch(
            frame=pl.DataFrame({"id": [1], "dm_row_number": [2]}),
            row_count=1,
            byte_count=16,
            sequence=1,
        ),
    )
    connector.finalize(session)

    assert _fetchall(
        postgres_credentials,
        "SELECT id, dm_row_number FROM public.sequence_destination",
    ) == [(1, 2)]


def test_postgres_upsert_preserves_rows_with_nullable_unique_keys(postgres_credentials) -> None:
    _execute(
        postgres_credentials,
        "CREATE TABLE public.nullable_keys (id INTEGER UNIQUE, value TEXT)",
    )
    locator = postgres_table("public", "nullable_keys")
    schema = ObjectSchema(
        locator=locator,
        columns=(
            ColumnSchema(name="id", data_type="Int32"),
            ColumnSchema(name="value", data_type="String"),
        ),
    )
    frame = pl.DataFrame(
        {"id": [None, None], "value": ["first", "second"]},
        schema={"id": pl.Int32, "value": pl.String},
    )

    manifest = _load(
        postgres_credentials,
        locator,
        PostgresUpsertPolicy(conflict_columns=["id"], action="ignore"),
        frame,
        "nullable-upsert",
        schema=schema,
    )

    assert manifest.rows == 2
    assert _fetchall(
        postgres_credentials,
        "SELECT id, value FROM public.nullable_keys ORDER BY value",
    ) == [(None, "first"), (None, "second")]


def test_postgres_replace_recreate_drops_prior_schema(postgres_credentials) -> None:
    locator = postgres_table("public", "replaced_events")
    _execute(
        postgres_credentials,
        "CREATE TABLE public.replaced_events (event_id BIGINT, legacy_only TEXT)",
    )
    slim = pl.DataFrame({"event_id": [99], "replacement_only": ["new"]})
    replacement_schema = ObjectSchema(
        locator=locator,
        columns=(
            ColumnSchema(name="event_id", data_type="Int64"),
            ColumnSchema(name="replacement_only", data_type="String"),
        ),
    )
    manifest = _load(
        postgres_credentials,
        locator,
        PostgresReplacePolicy(schema_policy="recreate"),
        slim,
        "replace-1",
        schema=replacement_schema,
    )
    assert manifest.rows == 1
    rows = _fetchall(
        postgres_credentials, "SELECT event_id, replacement_only FROM public.replaced_events"
    )
    assert rows == [(99, "new")]
    assert _fetchall(
        postgres_credentials,
        """
        SELECT column_name, data_type
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'replaced_events'
        ORDER BY ordinal_position
        """,
    ) == [("event_id", "bigint"), ("replacement_only", "text")]


def test_postgres_replace_abort_preserves_live_table(postgres_credentials) -> None:
    locator = postgres_table("public", "preserved_events")
    _load(postgres_credentials, locator, PostgresAppendPolicy(), _key_frame(), "preserve-seed")
    connector = PostgresConnector(connector_settings())
    session = connector.prepare_destination(
        postgres_credentials,
        locator,
        _schema(locator),
        PostgresReplacePolicy(schema_policy="recreate"),
        run_id="preserve-replacement",
    )
    connector.write_batch(
        session,
        TransferBatch(
            frame=_frame_with_primary_key(),
            row_count=3,
            byte_count=int(_frame_with_primary_key().estimated_size()),
            sequence=1,
        ),
    )
    connector.abort(session)

    rows = _fetchall(
        postgres_credentials,
        "SELECT event_id, unit_name FROM public.preserved_events ORDER BY event_id",
    )
    assert rows == [(1, "Alpha"), (2, "Bravo")]


def test_postgres_abort_rolls_back_staging_and_janitor_drops_legacy_tables(
    postgres_credentials,
) -> None:
    locator = postgres_table("public", "janitor_events")
    connector = PostgresConnector(connector_settings())
    session = connector.prepare_destination(
        postgres_credentials, locator, _schema(locator), PostgresAppendPolicy(), run_id="abort-me"
    )
    staging = session.staging_name
    present = _fetchall(
        postgres_credentials,
        "SELECT table_name FROM information_schema.tables WHERE table_name = %s",
        (staging,),
    )
    # Staging DDL is intentionally uncommitted, so other sessions cannot see
    # or accumulate it if the worker crashes.
    assert present == []
    connector.abort(session)
    gone = _fetchall(
        postgres_credentials,
        "SELECT table_name FROM information_schema.tables WHERE table_name = %s",
        (staging,),
    )
    assert gone == []

    _execute(postgres_credentials, "CREATE TABLE public.dm_stage_orphan (id INT)")
    _execute(
        postgres_credentials,
        "CREATE TABLE public.dmxstage_customer_data (id INT)",
    )
    _execute(
        postgres_credentials,
        "INSERT INTO public.dmxstage_customer_data VALUES (42)",
    )
    dropped = drop_abandoned_staging(postgres_credentials, keep=set())
    assert dropped >= 1
    leftover = _fetchall(
        postgres_credentials,
        "SELECT table_name FROM information_schema.tables WHERE table_name = 'dm_stage_orphan'",
    )
    assert leftover == []
    preserved = _fetchall(
        postgres_credentials,
        "SELECT id FROM public.dmxstage_customer_data",
    )
    assert preserved == [(42,)]


def test_postgres_unavailable_port_maps_error(postgres_credentials) -> None:
    connector = PostgresConnector(connector_settings())
    bad = {**postgres_credentials, "port": "1"}
    with pytest.raises(ConnectorError) as excinfo:
        connector.test_connection(bad)
    assert excinfo.value.code in {
        TransferErrorCode.PROVIDER_UNAVAILABLE,
        TransferErrorCode.CONNECTION_TIMEOUT,
    }


class _CursorStub:
    rowcount = 1

    def __init__(self, *, fail_execute: bool = False) -> None:
        self.fail_execute = fail_execute

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, *_args, **_kwargs) -> None:
        if self.fail_execute:
            raise psycopg.ProgrammingError("forced DDL failure")

    def fetchone(self):
        return ("123456",)


class _ConnectionStub:
    def __init__(self, *, fail_execute: bool = False, fail_commit: bool = False) -> None:
        self.fail_execute = fail_execute
        self.fail_commit = fail_commit
        self.rolled_back = False
        self.closed = False

    def cursor(self):
        return _CursorStub(fail_execute=self.fail_execute)

    def rollback(self) -> None:
        self.rolled_back = True

    def commit(self) -> None:
        if self.fail_commit:
            raise psycopg.OperationalError("commit acknowledgement lost")

    def close(self) -> None:
        self.closed = True


def test_postgres_prepare_failure_rolls_back_and_closes(monkeypatch) -> None:
    connection = _ConnectionStub(fail_execute=True)
    monkeypatch.setattr("app.connectors.postgres.connect", lambda *_args, **_kwargs: connection)
    connector = PostgresConnector(connector_settings())
    locator = postgres_table("public", "events")

    with pytest.raises(psycopg.ProgrammingError):
        connector.prepare_destination(
            {}, locator, _schema(locator), PostgresAppendPolicy(), run_id="prepare-failure"
        )

    assert connection.rolled_back is True
    assert connection.closed is True
    assert connector._load_conn is None


def test_postgres_commit_acknowledgement_loss_requires_reconciliation() -> None:
    connection = _ConnectionStub(fail_commit=True)
    connector = PostgresConnector(connector_settings())
    connector._load_conn = connection  # type: ignore[assignment]
    locator = postgres_table("public", "events")
    session = LoadSession(
        locator=locator,
        write_policy=PostgresAppendPolicy(),
        staging_name="dm_stage_commit",
        columns=("event_id",),
    )

    with pytest.raises(ConnectorError) as excinfo:
        connector.finalize(session)

    assert excinfo.value.code == TransferErrorCode.PUBLISH_UNCERTAIN
    assert connection.closed is True
    assert connector._load_conn is None


def test_postgres_copy_preserves_null_marker_and_mixed_case_identifier(
    postgres_credentials,
) -> None:
    locator = postgres_table("public", "CamelTable")
    frame = pl.DataFrame({"id": [1, 2, 3], "value": [r"\N", None, ""]})
    schema = ObjectSchema(
        locator=locator,
        columns=(
            ColumnSchema(name="id", data_type="Int64"),
            ColumnSchema(name="value", data_type="String"),
        ),
    )
    manifest = _load(
        postgres_credentials, locator, PostgresAppendPolicy(), frame, "copy-text", schema
    )
    assert manifest.rows == 3
    inspected = PostgresConnector(connector_settings()).inspect_object(
        postgres_credentials, locator
    )
    assert [column.name for column in inspected.columns] == ["id", "value"]
    assert _fetchall(postgres_credentials, 'SELECT value FROM "CamelTable" ORDER BY id') == [
        (r"\N",),
        (None,),
        ("",),
    ]


def test_postgres_unique_constraints_are_scoped_to_table(postgres_credentials) -> None:
    _execute(
        postgres_credentials,
        "CREATE TABLE parent(id int, code text, CONSTRAINT shared_name UNIQUE(id))",
    )
    _execute(
        postgres_credentials,
        "CREATE TABLE child(code int, CONSTRAINT shared_name FOREIGN KEY(code) REFERENCES parent(id))",
    )
    inspected = PostgresConnector(connector_settings()).inspect_object(
        postgres_credentials, postgres_table("public", "parent")
    )
    assert inspected.unique_constraints == (("id",),)


def test_postgres_extract_preserves_integer_after_inference_window(postgres_credentials) -> None:
    _execute(postgres_credentials, "CREATE TABLE late(value int)")
    _execute(postgres_credentials, "INSERT INTO late SELECT NULL FROM generate_series(1,100)")
    _execute(postgres_credentials, "INSERT INTO late VALUES(42)")
    (batch,) = PostgresConnector(connector_settings()).extract(
        postgres_credentials, postgres_table("public", "late"), batch_rows=1000, batch_bytes=100_000
    )
    assert batch.frame["value"].dtype.is_integer()
    assert batch.frame["value"].to_list() == [None] * 100 + [42]


def test_postgres_upsert_ignore_counts_repeated_incoming_key_once(postgres_credentials) -> None:
    _execute(postgres_credentials, "CREATE TABLE dupes(id bigint PRIMARY KEY, value text)")
    locator = postgres_table("public", "dupes")
    schema = ObjectSchema(
        locator=locator,
        columns=(
            ColumnSchema(name="id", data_type="Int64"),
            ColumnSchema(name="value", data_type="String"),
        ),
    )
    manifest = _load(
        postgres_credentials,
        locator,
        PostgresUpsertPolicy(conflict_columns=["id"], action="ignore"),
        pl.DataFrame({"id": [1, 1], "value": ["a", "a"]}),
        "ignore-duplicates",
        schema,
    )
    assert manifest.rows == 1
    assert _fetchall(postgres_credentials, "SELECT id,value FROM dupes") == [(1, "a")]
