"""CSV source connector and remaining connector-port coverage."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, time
from decimal import Decimal

import polars as pl
import pytest

from app.connectors.base import AbortResult, bounded_frame_batches, map_http_status
from app.connectors.csv_source import CsvSourceConnector
from app.connectors.errors import ConnectorError, TransferErrorCode
from app.connectors.fake import FakeCsvConnector
from app.connectors.foundry import normalize_foundry_base
from app.connectors.locators import CsvUploadLocator
from app.connectors.registry import route_allowed
from app.services.csv_uploads import inspect_csv


def test_csv_source_inspects_and_extracts_batches() -> None:
    connector = CsvSourceConnector()
    locator = CsvUploadLocator(
        upload_id="11111111-1111-1111-1111-111111111111", checksum_sha256="a" * 64
    )
    credentials = {"content": "event_id,unit_name\n1,Alpha\n2,Bravo\n3,Charlie\n"}
    assert connector.test_connection(credentials).status == "connected"
    assert connector.list_namespaces(credentials)[0].name == "uploaded"
    assert connector.list_objects(credentials, "uploaded").items == ()
    inspected = connector.inspect_object(credentials, locator)
    assert inspected.estimated_rows == 3
    batches = list(connector.extract(credentials, locator, batch_rows=2, batch_bytes=1024))
    assert len(batches) == 2
    assert [batch.row_count for batch in batches] == [2, 1]
    assert pl.concat([batch.frame for batch in batches]).rows() == [
        (1, "Alpha"),
        (2, "Bravo"),
        (3, "Charlie"),
    ]
    with pytest.raises(ConnectorError, match="CSV cannot be a destination"):
        connector.prepare_destination(credentials, locator, inspected, None, run_id="x")  # type: ignore[arg-type]
    with pytest.raises(ConnectorError, match="CSV cannot be a destination"):
        connector.write_batch(None, batches[0])  # type: ignore[arg-type]
    with pytest.raises(ConnectorError, match="CSV cannot be a destination"):
        connector.finalize(None)  # type: ignore[arg-type]
    assert connector.abort(None) == AbortResult.ROLLED_BACK  # type: ignore[arg-type]


@pytest.mark.parametrize("connector_type", [CsvSourceConnector, FakeCsvConnector])
def test_csv_source_rejects_missing_content(connector_type) -> None:
    connector = connector_type()
    locator = CsvUploadLocator(
        upload_id="11111111-1111-1111-1111-111111111111", checksum_sha256="b" * 64
    )
    with pytest.raises(ConnectorError) as excinfo:
        connector.inspect_object({}, locator)
    assert excinfo.value.code == TransferErrorCode.SOURCE_NOT_FOUND


def test_csv_source_reuses_inspection_delimiter_and_normalized_headers() -> None:
    connector = CsvSourceConnector()
    locator = CsvUploadLocator(
        upload_id="11111111-1111-1111-1111-111111111111", checksum_sha256="c" * 64
    )
    credentials = {
        "content": " id ; value\n001;ok\n002;still text\n",
        "delimiter": ";",
        "columns": json.dumps(["id", "value"]),
        "column_types": json.dumps(["text", "text"]),
    }
    frame = connector.inspect_object(credentials, locator)
    assert [column.name for column in frame.columns] == ["id", "value"]
    assert frame.columns[0].data_type == "String"
    batches = list(connector.extract(credentials, locator, batch_rows=100, batch_bytes=10_000))
    assert batches[0].frame["id"].to_list() == ["001", "002"]


def test_csv_header_validation_preserves_tab_delimiters_and_multiline_cells() -> None:
    content = b'id\tnote\n1\t"line one\nline two"\n2\tplain\n'
    inspection = inspect_csv("notes.csv", content)
    assert inspection.delimiter == "\t"
    assert [column.name for column in inspection.columns] == ["id", "note"]
    assert inspection.row_count == 2
    connector = CsvSourceConnector()
    locator = CsvUploadLocator(
        upload_id="11111111-1111-1111-1111-111111111111", checksum_sha256="d" * 64
    )
    batches = list(
        connector.extract(
            {"content": content.decode(), "delimiter": inspection.delimiter},
            locator,
            batch_rows=100,
            batch_bytes=10_000,
        )
    )
    assert batches[0].frame["note"].to_list() == ["line one\nline two", "plain"]


def test_csv_source_preserves_sniffer_skip_initial_space() -> None:
    content = b'id, note\n1, "Alpha,Beta"\n2, "Gamma,Delta"\n'
    inspection = inspect_csv("quoted.csv", content)
    assert inspection.skip_initial_space is True
    credentials = {
        "content": content.decode(),
        "delimiter": inspection.delimiter,
        "quote_char": inspection.quote_char,
        "skip_initial_space": str(inspection.skip_initial_space).lower(),
        "columns": json.dumps([column.name for column in inspection.columns]),
        "column_types": json.dumps([column.inferred_type for column in inspection.columns]),
    }
    locator = CsvUploadLocator(
        upload_id="11111111-1111-1111-1111-111111111111", checksum_sha256="e" * 64
    )

    batches = list(
        CsvSourceConnector().extract(credentials, locator, batch_rows=100, batch_bytes=10_000)
    )

    assert batches[0].frame["note"].to_list() == ["Alpha,Beta", "Gamma,Delta"]


def test_csv_source_uses_profiled_types_instead_of_reinferring_them() -> None:
    content = (
        b"ready,service_date,observed_at,shift_time,amount,code\n"
        b"true,2026-09-23,2026-09-23T10:05:30Z,08:30:15,1e3,0012\n"
        b"false,2026-09-24,2026-09-24T11:05:30+02:00,10:45:00,2.5e2,0013\n"
    )
    inspection = inspect_csv("source.csv", content)
    assert [column.inferred_type for column in inspection.columns] == [
        "boolean",
        "date",
        "datetime",
        "time",
        "decimal",
        "text",
    ]
    assert inspection.columns[2].timezone_aware is True
    locator = CsvUploadLocator(
        upload_id="11111111-1111-1111-1111-111111111111", checksum_sha256="c" * 64
    )
    credentials = {
        "content": content,
        "columns": json.dumps([column.name for column in inspection.columns]),
        "column_types": json.dumps([column.inferred_type for column in inspection.columns]),
        "column_timezones": json.dumps([column.timezone_aware for column in inspection.columns]),
        "column_decimal_specs": json.dumps(
            [
                {"precision": column.decimal_precision, "scale": column.decimal_scale}
                for column in inspection.columns
            ]
        ),
    }
    (batch,) = CsvSourceConnector().extract(
        credentials, locator, batch_rows=100, batch_bytes=10_000
    )
    frame = batch.frame
    assert frame.schema == {
        "ready": pl.Boolean,
        "service_date": pl.Date,
        "observed_at": pl.Datetime("us", time_zone="UTC"),
        "shift_time": pl.Time,
        "amount": pl.Decimal(precision=4, scale=0),
        "code": pl.String,
    }
    assert frame.rows() == [
        (
            True,
            date(2026, 9, 23),
            datetime(2026, 9, 23, 10, 5, 30, tzinfo=UTC),
            time(8, 30, 15),
            Decimal("1000"),
            "0012",
        ),
        (
            False,
            date(2026, 9, 24),
            datetime(2026, 9, 24, 9, 5, 30, tzinfo=UTC),
            time(10, 45),
            Decimal("250"),
            "0013",
        ),
    ]


def test_csv_inference_keeps_mixed_naive_and_zoned_timestamps_as_text() -> None:
    inspection = inspect_csv(
        "mixed.csv",
        b"observed_at\n2026-09-23T10:05:30\n2026-09-24T11:05:30Z\n",
    )
    assert inspection.columns[0].inferred_type == "text"


@pytest.mark.parametrize("value", ["１２", "١٢.٣", "2026-W43-4"])
def test_csv_profile_keeps_values_outside_extraction_grammar_as_text(value: str) -> None:
    content = f'value,label\n"{value}",ok\n'.encode()
    inspection = inspect_csv("boundary.csv", content)

    assert inspection.columns[0].inferred_type == "text"
    credentials = {
        "content": content,
        "columns": json.dumps([column.name for column in inspection.columns]),
        "column_types": json.dumps([column.inferred_type for column in inspection.columns]),
    }
    locator = CsvUploadLocator(
        upload_id="11111111-1111-1111-1111-111111111111", checksum_sha256="f" * 64
    )
    batches = list(
        CsvSourceConnector().extract(credentials, locator, batch_rows=100, batch_bytes=10_000)
    )

    assert batches[0].frame["value"].to_list() == [value]
    assert batches[0].frame["value"].dtype == pl.String


@pytest.mark.parametrize(
    ("value", "nanoseconds"),
    [
        ("00:00", 0),
        ("12:34", 45_240_000_000_000),
        ("23:59:59", 86_399_000_000_000),
        ("12:34:56.123456789", 45_296_123_456_789),
        ("T12:34:56", 45_296_000_000_000),
        ("12:34:56,123", 45_296_123_000_000),
        ("12:34.5", 45_240_500_000_000),
        (" T12:34:56 ", 45_296_000_000_000),
    ],
)
def test_csv_profile_and_extraction_preserve_supported_times(value: str, nanoseconds: int) -> None:
    content = f'value\n"{value}"\n'.encode()
    inspection = inspect_csv("time.csv", content)

    assert inspection.columns[0].inferred_type == "time"
    credentials = {
        "content": content,
        "columns": json.dumps(["value"]),
        "column_types": json.dumps(["time"]),
    }
    locator = CsvUploadLocator(
        upload_id="11111111-1111-1111-1111-111111111111", checksum_sha256="f" * 64
    )
    batches = list(
        CsvSourceConnector().extract(credentials, locator, batch_rows=100, batch_bytes=10_000)
    )

    assert batches[0].frame["value"].dtype == pl.Time
    assert batches[0].frame["value"].cast(pl.Int64).to_list() == [nanoseconds]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-10-27T12:34", datetime(2026, 10, 27, 12, 34)),
        ("2026-10-27T12:34:56+0200", datetime(2026, 10, 27, 10, 34, 56, tzinfo=UTC)),
        ("2026-10-27T12:34:56.123456000Z", datetime(2026, 10, 27, 12, 34, 56, 123456, UTC)),
    ],
)
def test_csv_profile_preserves_extractable_datetime_formats(value: str, expected: datetime) -> None:
    content = f"observed_at\n{value}\n".encode()
    inspection = inspect_csv("timestamp.csv", content)
    column = inspection.columns[0]

    assert column.inferred_type == "datetime"
    credentials = {
        "content": content,
        "columns": json.dumps([column.name]),
        "column_types": json.dumps([column.inferred_type]),
        "column_timezones": json.dumps([column.timezone_aware]),
    }
    locator = CsvUploadLocator(
        upload_id="11111111-1111-1111-1111-111111111111", checksum_sha256="f" * 64
    )
    batches = list(
        CsvSourceConnector().extract(credentials, locator, batch_rows=100, batch_bytes=10_000)
    )

    assert batches[0].frame["observed_at"].dtype == pl.Datetime(
        "us", time_zone="UTC" if column.timezone_aware else None
    )
    assert batches[0].frame["observed_at"].to_list() == [expected]


def test_csv_upload_and_saved_profile_reject_submicrosecond_timestamps() -> None:
    content = b"observed_at\n2026-10-27T12:34:56.123456Z\n2026-10-27T12:34:56.123456001Z\n"
    with pytest.raises(ValueError, match="microsecond") as failure:
        inspect_csv("timestamps.csv", content)
    assert "123456" not in str(failure.value)

    # Existing uploads can have a datetime profile saved before the precision check.
    credentials = {
        "content": content,
        "columns": ["observed_at"],
        "column_types": ["datetime"],
        "column_timezones": [True],
    }
    locator = CsvUploadLocator(
        upload_id="11111111-1111-1111-1111-111111111111", checksum_sha256="f" * 64
    )
    with pytest.raises(ConnectorError, match="microsecond") as extraction:
        next(CsvSourceConnector().extract(credentials, locator, batch_rows=1, batch_bytes=1024))
    assert extraction.value.code == TransferErrorCode.UNSUPPORTED_TYPE
    assert "123456" not in extraction.value.summary


def test_csv_inference_uses_exact_decimal_for_integers_beyond_bigint() -> None:
    inspection = inspect_csv("wide.csv", b"amount,identifier\n9223372036854775808,0012\n")
    assert inspection.columns[0].inferred_type == "decimal"
    assert inspection.columns[0].decimal_precision == 19
    assert inspection.columns[1].inferred_type == "text"


def test_shared_batch_boundary_enforces_rows_and_bytes() -> None:
    frame = pl.DataFrame(
        {
            "id": list(range(10)),
            "value": [f"payload-{index}" for index in range(10)],
        }
    )
    row_batches = list(bounded_frame_batches(frame, batch_rows=3, batch_bytes=10_000))
    byte_limit = int(frame.slice(0, 1).estimated_size()) * 3
    byte_batches = list(bounded_frame_batches(frame, batch_rows=100, batch_bytes=byte_limit))

    for batches in (row_batches, byte_batches):
        recombined = pl.concat([batch.frame for batch in batches])
        assert recombined.to_dicts() == frame.to_dicts()
        assert sum(batch.row_count for batch in batches) == frame.height
        assert all(batch.row_count == batch.frame.height for batch in batches)
        assert all(batch.byte_count == batch.frame.estimated_size() for batch in batches)
        assert all(
            batch.byte_count <= (10_000 if batches is row_batches else byte_limit)
            for batch in batches
        )
    assert all(batch.row_count <= 3 for batch in row_batches)

    empty = pl.DataFrame(schema={"id": pl.Int64, "value": pl.String})
    assert list(bounded_frame_batches(empty, batch_rows=3, batch_bytes=100)) == []

    oversized = pl.DataFrame({"value": ["x" * 500]})
    with pytest.raises(ConnectorError) as excinfo:
        list(bounded_frame_batches(oversized, batch_rows=10, batch_bytes=100))
    assert excinfo.value.code == TransferErrorCode.SOURCE_LIMIT_EXCEEDED


@pytest.mark.parametrize(
    ("source", "target", "allowed"),
    [
        ("csv", "postgres", True),
        ("mss", "mss", True),
        ("mss", "mcscop", True),
        ("mcscop", "postgres", True),
        ("postgres", "csv", False),
        ("csv", "csv", False),
    ],
)
def test_route_allowed(source, target, allowed) -> None:
    from app.connectors.registry import load_builtin_connectors

    load_builtin_connectors(demo=True)
    assert route_allowed(source, target) is allowed


@pytest.mark.parametrize(
    ("status", "destination", "code"),
    [
        (401, False, TransferErrorCode.AUTHENTICATION_FAILED),
        (403, False, TransferErrorCode.PERMISSION_DENIED),
        (404, False, TransferErrorCode.SOURCE_NOT_FOUND),
        (404, True, TransferErrorCode.DESTINATION_NOT_FOUND),
        (409, False, TransferErrorCode.DESTINATION_CONFLICT),
        (429, False, TransferErrorCode.RATE_LIMITED),
        (503, False, TransferErrorCode.PROVIDER_UNAVAILABLE),
    ],
)
def test_http_status_mapping(status, destination, code) -> None:
    assert map_http_status(status, for_destination=destination) == code


def test_foundry_endpoint_rejects_missing_host() -> None:
    with pytest.raises(ValueError, match="clean HTTP"):
        normalize_foundry_base("https:///path")


@pytest.mark.parametrize(
    ("content", "columns", "rows"),
    [
        pytest.param(b"id;name\n1;Alice\n", ["id", "name"], [(1, "Alice")], id="semicolon"),
        pytest.param(
            b" id , name \n1,Alice\n", ["id", "name"], [(1, "Alice")], id="trimmed-headers"
        ),
        pytest.param(b"a,b\n1,2\n,\n\n3,4\n", ["a", "b"], [(1, 2), (3, 4)], id="blank-rows"),
        pytest.param(
            b"value\n" + b"1\n" * 10_000 + b"other\n",
            ["value"],
            [("1",)] * 10_000 + [("other",)],
            id="late-text",
        ),
    ],
)
def test_csv_extraction_matches_upload_profile(content, columns, rows) -> None:
    profile = inspect_csv("data.csv", content)
    assert [column.name for column in profile.columns] == columns
    credentials = {
        "content": content,
        "delimiter": profile.delimiter,
        "columns": json.dumps(columns),
        "column_types": json.dumps([column.inferred_type for column in profile.columns]),
    }
    locator = CsvUploadLocator(
        upload_id="11111111-1111-1111-1111-111111111111", checksum_sha256="a" * 64
    )
    source = CsvSourceConnector()
    schema = source.inspect_object(credentials, locator)
    assert [column.name for column in schema.columns] == columns
    batches = list(source.extract(credentials, locator, batch_rows=1024, batch_bytes=100_000))
    assert (
        schema.estimated_rows
        == profile.row_count
        == sum(batch.row_count for batch in batches)
        == len(rows)
    )
    assert pl.concat([batch.frame for batch in batches]).rows() == rows
