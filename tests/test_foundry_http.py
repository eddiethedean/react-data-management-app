"""Foundry HTTP contract coverage against the Semblance simulator."""

from __future__ import annotations

import io
import json
from datetime import time
from decimal import Decimal
from pathlib import Path

import httpx2
import polars as pl
import pytest

from app.config import Settings
from app.connectors.base import ColumnSchema, ObjectSchema, TransferBatch
from app.connectors.errors import ConnectorError, TransferErrorCode
from app.connectors.foundry import (
    FoundryClient,
    FoundryConnector,
    _csv_file_scan,
    normalize_foundry_base,
    supported_files,
)
from app.connectors.locators import (
    FoundryDatasetFilesLocator,
    FoundryReplaceFilePolicy,
    FoundryUploadLocator,
)
from app.connectors.mcscop import McscopConnector
from app.connectors.mss import MssConnector
from app.connectors.registry import (
    ConnectorRegistry,
    load_builtin_connectors,
    registry_context,
    writer_enabled,
)
from app.services.column_casting import cast_batch_columns
from app.ui.routes.pipeline import _destination_object_entries
from tests.simulators.foundry import FOUNDRY_DATASET, FOUNDRY_TOKEN, FoundrySimulator
from tests.simulators.links import FIXTURES

DATASET = FOUNDRY_DATASET
TOKEN = FOUNDRY_TOKEN


def test_foundry_csv_scan_parses_boolean_values(tmp_path: Path) -> None:
    path = tmp_path / "booleans.csv"
    path.write_text("id,ready\n1,true\n2,FALSE\n3,\n", encoding="utf-8")

    scan, profiles = _csv_file_scan(path)

    assert (
        next(profile for profile in profiles if profile.name == "ready").inferred_type == "boolean"
    )
    assert scan.collect().to_dict(as_series=False) == {
        "id": [1, 2, 3],
        "ready": [True, False, None],
    }


@pytest.mark.parametrize(
    ("value", "nanoseconds"),
    [
        ("T12:34:56", 45_296_000_000_000),
        ("12:34:56,123", 45_296_123_000_000),
        ("12:34.5", 45_240_500_000_000),
    ],
)
def test_foundry_csv_scan_preserves_supported_time_forms(
    tmp_path: Path, value: str, nanoseconds: int
) -> None:
    path = tmp_path / "times.csv"
    path.write_text(f'value,label\n"{value}",ok\n', encoding="utf-8")

    scan, profiles = _csv_file_scan(path)

    assert profiles[0].inferred_type == "time"
    assert scan.collect_schema()["value"] == pl.Time
    assert scan.collect()["value"].cast(pl.Int64).to_list() == [nanoseconds]


def test_foundry_csv_scan_parses_time_values(tmp_path: Path) -> None:
    path = tmp_path / "times.csv"
    path.write_text("id,shift_time\n1,12:34:56\n2,08:30:15.125\n3,\n", encoding="utf-8")

    scan, profiles = _csv_file_scan(path)

    assert (
        next(profile for profile in profiles if profile.name == "shift_time").inferred_type
        == "time"
    )
    assert scan.collect().to_dict(as_series=False) == {
        "id": [1, 2, 3],
        "shift_time": [
            time(12, 34, 56),
            time(8, 30, 15, 125000),
            None,
        ],
    }


@pytest.fixture()
def foundry_sim():
    simulator = FoundrySimulator()
    with simulator.serve():
        yield simulator


def _settings(spool: Path) -> Settings:
    return Settings(  # pyright: ignore[reportCallIssue]
        _env_file=None,  # pyright: ignore[reportCallIssue]
        data_mover_mode="demo",
        pipeline_spool_root=str(spool),
    )


def test_supported_files_keep_csv_and_parquet_only() -> None:
    payload = json.loads((FIXTURES / "foundry_list_files.json").read_text(encoding="utf-8"))
    kept = [item["path"] for item in supported_files(payload["data"])]
    assert kept == ["readiness.parquet", "notes.csv"]


def test_foundry_endpoint_normalization_handles_case_and_local_http() -> None:
    assert normalize_foundry_base("HTTPS://foundry.example/base/") == (
        "https://foundry.example/base"
    )
    assert normalize_foundry_base("HTTP://localhost:8765/") == "http://localhost:8765"


def test_semblance_list_files_matches_sanitized_fixture() -> None:
    client = FoundrySimulator().test_client()
    response = client.get(
        f"/api/v2/datasets/{DATASET}/files",
        params={"branchName": "master"},
        headers={"authorization": f"Bearer {TOKEN}"},
    )
    assert response.status_code == 200
    payload = response.json()
    fixture = json.loads((FIXTURES / "foundry_list_files.json").read_text(encoding="utf-8"))
    assert payload["data"] == fixture["data"]
    assert payload.get("nextPageToken") in {"", None}


def test_semblance_list_files_page_token_uses_paginated_fixture() -> None:
    client = FoundrySimulator().test_client()
    response = client.get(
        f"/api/v2/datasets/{DATASET}/files",
        params={"branchName": "master", "pageToken": "page-2"},
        headers={"authorization": f"Bearer {TOKEN}"},
    )
    assert response.status_code == 200
    paths = [item["path"] for item in response.json()["data"]]
    assert paths == ["part-000.parquet"]
    assert not response.json().get("nextPageToken")


def test_semblance_rejects_missing_bearer_token() -> None:
    client = FoundrySimulator().test_client()
    response = client.get(f"/api/v2/datasets/{DATASET}/files")
    assert response.status_code == 401
    body = response.json()
    assert body["errorCode"] == "UNAUTHORIZED"
    assert "Bearer" not in json.dumps(body)


def test_foundry_client_lists_downloads_and_uploads(foundry_sim, tmp_path) -> None:
    settings = _settings(tmp_path)
    client = FoundryClient(
        {"endpoint": foundry_sim.base_url, "token": TOKEN, "dataset_rid": DATASET}, settings
    )
    listed = client.list_files(DATASET, "master")
    assert any(item["path"] == "readiness.parquet" for item in listed["data"])
    dest = tmp_path / "notes.csv"
    written = client.download_file(DATASET, "master", "notes.csv", dest)
    assert written > 0
    parquet = tmp_path / "out.snappy.parquet"
    pl.DataFrame({"event_id": [1]}).write_parquet(parquet, compression="snappy")
    uploaded = client.upload_file(DATASET, "readiness.snappy.parquet", parquet)
    assert uploaded["path"] == "readiness.snappy.parquet"
    assert uploaded["_publication"] == "committed_upload"
    assert foundry_sim.last_download_branch == "master"
    assert foundry_sim.last_upload_branch == "master"
    client.close()


def test_foundry_client_creates_dataset_in_parent_folder(foundry_sim, tmp_path) -> None:
    client = FoundryClient(
        {"endpoint": foundry_sim.base_url, "token": TOKEN},
        _settings(tmp_path),
    )

    created = client.create_dataset(
        "ri.compass.main.folder.11111111-1111-1111-1111-111111111111",
        "Daily readiness feed",
    )

    assert created["rid"].startswith("ri.foundry.main.dataset.")
    assert created["name"] == "Daily readiness feed"
    assert foundry_sim.created_datasets == [created]
    client.close()


def test_foundry_client_falls_back_to_v1_dataset_creation(foundry_sim, tmp_path) -> None:
    foundry_sim.legacy_create_only = True
    client = FoundryClient(
        {"endpoint": foundry_sim.base_url, "token": TOKEN},
        _settings(tmp_path),
    )

    created = client.create_dataset(
        "ri.compass.main.folder.11111111-1111-1111-1111-111111111111",
        "Legacy enrollment feed",
    )

    assert created["rid"].startswith("ri.foundry.main.dataset.")
    assert client.dataset_create_api_version == 1
    client.close()


def test_foundry_client_detects_and_reuses_v1_file_api(foundry_sim, tmp_path, monkeypatch) -> None:
    client = FoundryClient(
        {"endpoint": foundry_sim.base_url, "token": TOKEN, "dataset_rid": DATASET},
        _settings(tmp_path),
    )
    request = client.request
    attempted_urls: list[str] = []

    def legacy_only(method: str, url: str, **kwargs):
        attempted_urls.append(url)
        if "/api/v2/datasets/" in url:
            raise ConnectorError(TransferErrorCode.SOURCE_NOT_FOUND, "v2 route unavailable")
        return request(method, url, **kwargs)

    monkeypatch.setattr(client, "request", legacy_only)

    listed = client.list_files(DATASET, "master")
    assert listed["data"]
    assert client.dataset_files_api_version == 1
    client.list_files(DATASET, "master")
    assert sum("/api/v2/datasets/" in url for url in attempted_urls) == 1

    dest = tmp_path / "legacy.csv"
    assert client.download_file(DATASET, "master", "notes.csv", dest) > 0
    assert dest.exists()
    client.close()


def test_foundry_client_falls_back_to_v1_upload(foundry_sim, tmp_path) -> None:
    foundry_sim.legacy_upload_only = True
    client = FoundryClient(
        {"endpoint": foundry_sim.base_url, "token": TOKEN, "dataset_rid": DATASET},
        _settings(tmp_path),
    )
    parquet = tmp_path / "legacy.snappy.parquet"
    pl.DataFrame({"event_id": [1]}).write_parquet(parquet, compression="snappy")

    uploaded = client.upload_file(DATASET, "legacy.snappy.parquet", parquet)

    assert uploaded["path"] == "legacy.snappy.parquet"
    assert uploaded["_publication"] == "committed_upload"
    assert uploaded["_api_version"] == 1
    assert client.dataset_upload_api_version == 1
    assert foundry_sim.last_upload_branch == "master"
    client.close()


def test_foundry_client_follows_every_catalog_page(foundry_sim, tmp_path, monkeypatch) -> None:
    client = FoundryClient(
        {"endpoint": foundry_sim.base_url, "token": TOKEN, "dataset_rid": DATASET},
        _settings(tmp_path),
    )
    responses = {
        None: {"data": [{"path": "first.parquet"}], "nextPageToken": "page-2"},
        "page-2": {"data": [{"path": "second.csv"}]},
    }
    monkeypatch.setattr(
        client,
        "list_files",
        lambda dataset_rid, branch, cursor=None: responses[cursor],
    )

    files = client.list_all_files(DATASET, "master")

    assert [item["path"] for item in files] == ["first.parquet", "second.csv"]
    client.close()


def test_mcscop_source_catalog_keeps_csv_but_destination_options_filter_it(
    foundry_sim, tmp_path
) -> None:
    credentials = {"endpoint": foundry_sim.base_url, "token": TOKEN, "dataset_rid": DATASET}
    settings = _settings(tmp_path)

    mss_items = MssConnector(settings).list_objects(credentials, DATASET).items
    mcscop_items = McscopConnector(settings).list_objects(credentials, DATASET).items

    assert any(item.name == "notes.csv" for item in mss_items)
    assert any(item.name == "notes.csv" for item in mcscop_items)
    destination_entries = _destination_object_entries(
        "mcscop", [(item.name, item.display_name) for item in mcscop_items]
    )
    assert all(name.casefold().endswith(".parquet") for name, _display in destination_entries)
    assert all(name != "notes.csv" for name, _display in destination_entries)


def test_foundry_client_rejects_repeated_catalog_cursor(foundry_sim, tmp_path, monkeypatch) -> None:
    client = FoundryClient(
        {"endpoint": foundry_sim.base_url, "token": TOKEN, "dataset_rid": DATASET},
        _settings(tmp_path),
    )
    monkeypatch.setattr(
        client,
        "list_files",
        lambda dataset_rid, branch, cursor=None: {
            "data": [{"path": "first.parquet"}],
            "nextPageToken": "same-page",
        },
    )

    with pytest.raises(ConnectorError) as excinfo:
        client.list_all_files(DATASET, "master")

    assert excinfo.value.code == TransferErrorCode.PROVIDER_UNAVAILABLE
    client.close()


def test_foundry_sensitivity_metadata_fails_closed_when_schema_is_unavailable(
    foundry_sim, tmp_path
) -> None:
    foundry_sim.schema_payload = {"schema": None}
    client = FoundryClient({"endpoint": foundry_sim.base_url, "token": TOKEN}, _settings(tmp_path))
    with pytest.raises(ConnectorError) as error:
        client.sensitivity_metadata(DATASET, "master", frozenset({"pii"}))
    assert error.value.code == TransferErrorCode.PROVIDER_UNAVAILABLE
    client.close()


def test_foundry_sensitivity_metadata_preserves_whitespace_in_column_names(
    foundry_sim, tmp_path
) -> None:
    foundry_sim.schema_payload = {
        "schema": {
            "fieldSchemaList": [
                {"name": " ssn ", "customMetadata": {"pii": True}},
            ]
        }
    }
    client = FoundryClient({"endpoint": foundry_sim.base_url, "token": TOKEN}, _settings(tmp_path))

    _table_markers, column_markers = client.sensitivity_metadata(
        DATASET, "master", frozenset({"pii"})
    )

    assert column_markers == {" ssn ": ("pii",)}
    client.close()


@pytest.mark.parametrize(
    "schema_result",
    [
        ConnectorError(TransferErrorCode.SOURCE_NOT_FOUND, "not found"),
        ValueError("invalid json"),
        {},
        {"schema": {"fieldSchemaList": "invalid"}},
        {"schema": {"fieldSchemaList": [None]}},
    ],
)
def test_foundry_schema_metadata_errors_fail_closed(foundry_sim, tmp_path, schema_result) -> None:
    client = FoundryClient({"endpoint": foundry_sim.base_url, "token": TOKEN}, _settings(tmp_path))

    class Response:
        def json(self):
            if isinstance(schema_result, Exception):
                raise schema_result
            return schema_result

    client.request = lambda *_args, **_kwargs: Response()  # type: ignore[method-assign]
    with pytest.raises(ConnectorError) as error:
        client.sensitivity_metadata(DATASET, "master", frozenset({"pii"}))
    assert error.value.code == TransferErrorCode.PROVIDER_UNAVAILABLE
    client.close()


@pytest.mark.parametrize(
    "marking_result",
    [
        ConnectorError(TransferErrorCode.SOURCE_NOT_FOUND, "not found"),
        ValueError("invalid json"),
        {"data": None},
        {"data": ["marking"], "nextPageToken": "repeat"},
    ],
)
def test_foundry_resource_marking_errors_fail_closed(foundry_sim, tmp_path, marking_result) -> None:
    client = FoundryClient({"endpoint": foundry_sim.base_url, "token": TOKEN}, _settings(tmp_path))
    calls = 0

    class Response:
        def __init__(self, result):
            self.result = result

        def json(self):
            if isinstance(self.result, Exception):
                raise self.result
            return self.result

    def request(_method, url, **_kwargs):
        nonlocal calls
        calls += 1
        if url.endswith("getSchema"):
            return Response({"schema": {"fieldSchemaList": []}})
        return Response(marking_result)

    client.request = request  # type: ignore[method-assign]
    with pytest.raises(ConnectorError) as error:
        client.sensitivity_metadata(DATASET, "master", frozenset({"pii"}))
    assert error.value.code == TransferErrorCode.PROVIDER_UNAVAILABLE
    assert calls == (
        3 if isinstance(marking_result, dict) and "nextPageToken" in marking_result else 2
    )
    client.close()


@pytest.mark.parametrize(
    "marking_result",
    [
        ConnectorError(TransferErrorCode.SOURCE_NOT_FOUND, "not found"),
        ValueError("invalid json"),
        {},
    ],
)
def test_foundry_marking_name_errors_fail_closed(foundry_sim, tmp_path, marking_result) -> None:
    client = FoundryClient({"endpoint": foundry_sim.base_url, "token": TOKEN}, _settings(tmp_path))

    class Response:
        def __init__(self, result):
            self.result = result

        def json(self):
            if isinstance(self.result, Exception):
                raise self.result
            return self.result

    def request(_method, url, **_kwargs):
        if url.endswith("getSchema"):
            return Response({"schema": {"fieldSchemaList": []}})
        if url.endswith("/markings"):
            return Response({"data": ["unmapped"], "nextPageToken": ""})
        return Response(marking_result)

    client.request = request  # type: ignore[method-assign]
    with pytest.raises(ConnectorError) as error:
        client.sensitivity_metadata(DATASET, "master", frozenset({"pii"}))
    assert error.value.code == TransferErrorCode.PROVIDER_UNAVAILABLE
    client.close()


def test_foundry_marking_enumeration_is_bounded(foundry_sim, tmp_path, monkeypatch) -> None:
    client = FoundryClient({"endpoint": foundry_sim.base_url, "token": TOKEN}, _settings(tmp_path))

    class Response:
        def __init__(self, payload):
            self.payload = payload

        def json(self):
            return self.payload

    def request(_method, url, **_kwargs):
        payload = (
            {"schema": {"fieldSchemaList": []}} if url.endswith("getSchema") else {"data": ["pii"]}
        )
        return Response(payload)

    client.request = request  # type: ignore[method-assign]
    monkeypatch.setattr("app.connectors.foundry.MAX_FOUNDRY_MARKING_IDS", 0)
    with pytest.raises(ConnectorError) as error:
        client.sensitivity_metadata(DATASET, "master", frozenset({"pii"}))
    assert error.value.code == TransferErrorCode.SOURCE_LIMIT_EXCEEDED
    client.close()


def test_foundry_sensitivity_metadata_skips_requests_when_no_markers_are_configured(
    foundry_sim, tmp_path
) -> None:
    client = FoundryClient({"endpoint": foundry_sim.base_url, "token": TOKEN}, _settings(tmp_path))
    client.request = lambda *_args, **_kwargs: pytest.fail("No metadata request is required")  # type: ignore[method-assign]
    assert client.sensitivity_metadata(DATASET, "master", frozenset()) == ((), {})
    client.close()


def test_foundry_sensitivity_metadata_follows_every_marking_page(foundry_sim, tmp_path) -> None:
    foundry_sim.marking_pages = {
        "": {"data": [], "nextPageToken": "page-2"},
        "page-2": {"data": ["public", "public"], "nextPageToken": "page-3"},
        "page-3": {"data": ["pii", "public"], "nextPageToken": ""},
    }
    foundry_sim.marking_details["public"] = {"name": "Public"}
    client = FoundryClient({"endpoint": foundry_sim.base_url, "token": TOKEN}, _settings(tmp_path))
    original_request = client.request
    marking_name_requests: list[str] = []

    def record_request(method, url, **kwargs):
        if "/api/v2/admin/markings/" in url:
            marking_name_requests.append(url.rsplit("/", 1)[-1])
        return original_request(method, url, **kwargs)

    client.request = record_request  # type: ignore[method-assign]
    table_markers, column_markers = client.sensitivity_metadata(
        DATASET, "master", frozenset({"pii"})
    )
    assert table_markers == ("pii",)
    assert column_markers == {}
    assert foundry_sim.marking_requests == ["", "page-2", "page-3"]
    assert marking_name_requests == ["public"]
    client.close()


def test_foundry_sensitivity_metadata_accepts_omitted_resource_markings(
    foundry_sim, tmp_path
) -> None:
    foundry_sim.marking_pages = {"": {"nextPageToken": ""}}
    client = FoundryClient({"endpoint": foundry_sim.base_url, "token": TOKEN}, _settings(tmp_path))

    assert client.sensitivity_metadata(DATASET, "master", frozenset({"pii"})) == ((), {})

    client.close()


def test_foundry_connector_exposes_live_sensitivity_refresh(foundry_sim, tmp_path) -> None:
    foundry_sim.schema_payload = {
        "schema": {"fieldSchemaList": [{"name": "ssn", "customMetadata": {"pii": True}}]}
    }
    settings = _settings(tmp_path)
    settings.pipeline_sensitive_metadata_markers = "pii"
    connector = MssConnector(settings)
    findings = connector.inspect_sensitivity_metadata(
        {"endpoint": foundry_sim.base_url, "token": TOKEN},
        FoundryDatasetFilesLocator(dataset_rid=DATASET, branch="master", file_paths=["notes.csv"]),
    )
    assert findings == ((), {"ssn": ("pii",)})


def test_foundry_writer_finalize_streams_committed_upload(foundry_sim, tmp_path) -> None:
    settings = _settings(tmp_path)
    connector = FoundryConnector(settings)
    credentials = {"endpoint": foundry_sim.base_url, "token": TOKEN, "dataset_rid": DATASET}
    locator = FoundryUploadLocator(
        dataset_rid=DATASET, branch="master", file_name="readiness.snappy.parquet"
    )
    schema = ObjectSchema(locator=locator, columns=())
    session = connector.prepare_destination(
        credentials, locator, schema, FoundryReplaceFilePolicy(), run_id="run-1"
    )
    frame = pl.DataFrame({"event_id": [1, 2], "unit_name": ["A", "B"]})
    connector.write_batch(
        session, TransferBatch(frame=frame, row_count=2, byte_count=32, sequence=1)
    )
    manifest = connector.finalize(session)
    assert manifest.remote_id == "readiness.snappy.parquet"
    assert manifest.rows == 2
    assert manifest.details["publication"] == "committed_upload"
    uploaded = pl.read_parquet(io.BytesIO(foundry_sim.files["readiness.snappy.parquet"]))
    assert uploaded.to_dicts() == [
        {"event_id": 1, "unit_name": "A"},
        {"event_id": 2, "unit_name": "B"},
    ]


def test_foundry_writer_losslessly_widens_integer_batches(foundry_sim, tmp_path) -> None:
    connector = FoundryConnector(_settings(tmp_path))
    credentials = {"endpoint": foundry_sim.base_url, "token": TOKEN, "dataset_rid": DATASET}
    locator = FoundryUploadLocator(
        dataset_rid=DATASET, branch="master", file_name="widened-integers.snappy.parquet"
    )
    session = connector.prepare_destination(
        credentials,
        locator,
        ObjectSchema(
            locator=locator,
            columns=(ColumnSchema(name="id", data_type="Int32"),),
        ),
        FoundryReplaceFilePolicy(),
        run_id="widened-integers",
    )
    batches = (
        pl.DataFrame({"id": [2**31 - 1]}, schema={"id": pl.Int32}),
        pl.DataFrame({"id": [9007199254740993]}, schema={"id": pl.Int64}),
    )
    for sequence, frame in enumerate(batches, start=1):
        connector.write_batch(
            session,
            TransferBatch(
                frame=frame,
                row_count=frame.height,
                byte_count=int(frame.estimated_size()),
                sequence=sequence,
            ),
        )

    manifest = connector.finalize(session)
    uploaded = pl.read_parquet(io.BytesIO(foundry_sim.files[locator.file_name]))

    assert manifest.rows == 2
    assert uploaded.schema["id"] == pl.Int64
    assert uploaded["id"].to_list() == [2**31 - 1, 9007199254740993]


def test_foundry_writer_losslessly_unifies_decimal_scales_across_batches(
    foundry_sim, tmp_path
) -> None:
    connector = FoundryConnector(_settings(tmp_path))
    credentials = {"endpoint": foundry_sim.base_url, "token": TOKEN, "dataset_rid": DATASET}
    locator = FoundryUploadLocator(
        dataset_rid=DATASET, branch="master", file_name="decimal-scales.snappy.parquet"
    )
    session = connector.prepare_destination(
        credentials,
        locator,
        ObjectSchema(
            locator=locator,
            columns=(ColumnSchema(name="amount", data_type="Decimal"),),
        ),
        FoundryReplaceFilePolicy(),
        run_id="decimal-scales",
    )
    source_batches = (
        pl.DataFrame({"amount": [None]}),
        pl.DataFrame({"amount": ["1.2"]}),
        pl.DataFrame({"amount": ["1.23"]}),
    )
    for sequence, frame in enumerate(source_batches, start=1):
        batch = TransferBatch(
            frame=frame,
            row_count=frame.height,
            byte_count=int(frame.estimated_size()),
            sequence=sequence,
        )
        connector.write_batch(session, cast_batch_columns(batch, {"amount": "decimal"}))

    manifest = connector.finalize(session)
    uploaded = pl.read_parquet(io.BytesIO(foundry_sim.files[locator.file_name]))

    assert manifest.rows == 3
    assert uploaded.schema["amount"] == pl.Decimal(precision=3, scale=2)
    assert uploaded["amount"].to_list() == [None, Decimal("1.20"), Decimal("1.23")]


@pytest.mark.parametrize(
    "first_value",
    [None, "0." + "0" * 38],
    ids=["null-only", "zero-only"],
)
def test_foundry_decimal_reconciliation_ignores_empty_integer_digits(
    foundry_sim, tmp_path, first_value
) -> None:
    connector = FoundryConnector(_settings(tmp_path))
    credentials = {"endpoint": foundry_sim.base_url, "token": TOKEN, "dataset_rid": DATASET}
    locator = FoundryUploadLocator(
        dataset_rid=DATASET, branch="master", file_name="decimal-boundary.snappy.parquet"
    )
    session = connector.prepare_destination(
        credentials,
        locator,
        ObjectSchema(
            locator=locator,
            columns=(ColumnSchema(name="amount", data_type="Decimal"),),
        ),
        FoundryReplaceFilePolicy(),
        run_id=f"decimal-boundary-{first_value}",
    )
    scale_38_value = "0." + "0" * 37 + "1"
    source_batches = (
        pl.DataFrame({"amount": [first_value]}),
        pl.DataFrame({"amount": [scale_38_value]}),
    )
    for sequence, frame in enumerate(source_batches, start=1):
        batch = TransferBatch(
            frame=frame,
            row_count=frame.height,
            byte_count=int(frame.estimated_size()),
            sequence=sequence,
        )
        connector.write_batch(session, cast_batch_columns(batch, {"amount": "decimal"}))

    manifest = connector.finalize(session)
    uploaded = pl.read_parquet(io.BytesIO(foundry_sim.files[locator.file_name]))

    assert manifest.rows == 2
    assert uploaded.schema["amount"] == pl.Decimal(precision=38, scale=38)
    expected_first = None if first_value is None else Decimal("0E-38")
    assert uploaded["amount"].to_list() == [expected_first, Decimal("1E-38")]


def test_foundry_writer_rejects_decimal_shapes_beyond_supported_precision(
    foundry_sim, tmp_path
) -> None:
    connector = FoundryConnector(_settings(tmp_path))
    credentials = {"endpoint": foundry_sim.base_url, "token": TOKEN, "dataset_rid": DATASET}
    locator = FoundryUploadLocator(
        dataset_rid=DATASET, branch="master", file_name="decimal-overflow.snappy.parquet"
    )
    session = connector.prepare_destination(
        credentials,
        locator,
        ObjectSchema(
            locator=locator,
            columns=(ColumnSchema(name="amount", data_type="Decimal"),),
        ),
        FoundryReplaceFilePolicy(),
        run_id="decimal-overflow",
    )
    source_batches = (
        pl.DataFrame({"amount": ["9" * 38]}),
        pl.DataFrame({"amount": ["0.1"]}),
    )
    for sequence, frame in enumerate(source_batches, start=1):
        batch = TransferBatch(
            frame=frame,
            row_count=frame.height,
            byte_count=int(frame.estimated_size()),
            sequence=sequence,
        )
        connector.write_batch(session, cast_batch_columns(batch, {"amount": "decimal"}))

    with pytest.raises(ConnectorError) as failure:
        connector.finalize(session)

    assert failure.value.code is TransferErrorCode.SCHEMA_DRIFT
    assert locator.file_name not in foundry_sim.files


def test_foundry_writer_rejects_mixed_numeric_batches_before_upload(foundry_sim, tmp_path) -> None:
    connector = FoundryConnector(_settings(tmp_path))
    credentials = {"endpoint": foundry_sim.base_url, "token": TOKEN, "dataset_rid": DATASET}
    locator = FoundryUploadLocator(
        dataset_rid=DATASET, branch="master", file_name="mixed-types.snappy.parquet"
    )
    session = connector.prepare_destination(
        credentials,
        locator,
        ObjectSchema(
            locator=locator,
            columns=(ColumnSchema(name="id", data_type="Int64"),),
        ),
        FoundryReplaceFilePolicy(),
        run_id="mixed-numeric-types",
    )
    batches = (
        pl.DataFrame({"id": [9007199254740993]}, schema={"id": pl.Int64}),
        pl.DataFrame({"id": [1.5]}, schema={"id": pl.Float64}),
    )
    for sequence, frame in enumerate(batches, start=1):
        connector.write_batch(
            session,
            TransferBatch(
                frame=frame,
                row_count=frame.height,
                byte_count=int(frame.estimated_size()),
                sequence=sequence,
            ),
        )

    with pytest.raises(ConnectorError) as excinfo:
        connector.finalize(session)

    assert excinfo.value.code == TransferErrorCode.SCHEMA_DRIFT
    assert "mixed-types.snappy.parquet" not in foundry_sim.files
    assert foundry_sim.last_upload_publication == ""


def test_foundry_writer_publishes_typed_empty_schema(foundry_sim, tmp_path) -> None:
    connector = FoundryConnector(_settings(tmp_path))
    credentials = {"endpoint": foundry_sim.base_url, "token": TOKEN, "dataset_rid": DATASET}
    locator = FoundryUploadLocator(
        dataset_rid=DATASET, branch="master", file_name="empty.snappy.parquet"
    )
    schema = ObjectSchema(
        locator=locator,
        columns=(ColumnSchema(name="event_id", data_type="Int64"),),
    )
    session = connector.prepare_destination(
        credentials, locator, schema, FoundryReplaceFilePolicy(), run_id="empty-run"
    )
    assert not Path(session.staging_name).exists()

    manifest = connector.finalize(session)

    assert manifest.rows == 0
    assert manifest.remote_id == "empty.snappy.parquet"
    uploaded = pl.read_parquet(io.BytesIO(foundry_sim.files["empty.snappy.parquet"]))
    assert uploaded.height == 0
    assert uploaded.schema == {"event_id": pl.Int64}


def test_foundry_writer_uses_local_manifest_after_malformed_success_metadata(
    foundry_sim, tmp_path, monkeypatch
) -> None:
    connector = FoundryConnector(_settings(tmp_path))
    credentials = {"endpoint": foundry_sim.base_url, "token": TOKEN, "dataset_rid": DATASET}
    locator = FoundryUploadLocator(
        dataset_rid=DATASET, branch="master", file_name="readiness.snappy.parquet"
    )
    session = connector.prepare_destination(
        credentials,
        locator,
        ObjectSchema(locator=locator, columns=()),
        FoundryReplaceFilePolicy(),
        run_id="run-malformed-metadata",
    )
    frame = pl.DataFrame({"event_id": [1, 2]})
    connector.write_batch(
        session, TransferBatch(frame=frame, row_count=2, byte_count=16, sequence=1)
    )
    monkeypatch.setattr(
        "app.connectors.foundry.FoundryClient.upload_file",
        lambda *_args, **_kwargs: {"filePath": "readiness.snappy.parquet", "sizeBytes": "bad"},
    )

    manifest = connector.finalize(session)

    assert manifest.rows == 2
    assert manifest.bytes > 0


def test_foundry_writer_uploads_to_locator_branch(foundry_sim, tmp_path) -> None:
    settings = _settings(tmp_path)
    connector = FoundryConnector(settings)
    credentials = {"endpoint": foundry_sim.base_url, "token": TOKEN, "dataset_rid": DATASET}
    locator = FoundryUploadLocator(
        dataset_rid=DATASET, branch="release", file_name="release.snappy.parquet"
    )
    session = connector.prepare_destination(
        credentials,
        locator,
        ObjectSchema(locator=locator, columns=()),
        FoundryReplaceFilePolicy(),
        run_id="run-branch",
    )
    frame = pl.DataFrame({"event_id": [1]})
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

    assert foundry_sim.last_upload_branch == "release"


@pytest.mark.parametrize(("mss_enabled", "mcscop_enabled"), [(False, True), (True, False)])
def test_real_foundry_writer_flags_are_independent(tmp_path, mss_enabled, mcscop_enabled) -> None:
    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        app_env="test",
        data_mover_mode="real",
        database_url=f"sqlite:///{tmp_path / 'app.db'}",
        public_base_url="https://data-mover.example",
        jwt_secret="foundry-test-jwt-secret-at-least-32-bytes",
        session_pepper="foundry-test-session-pepper-at-least-32-bytes",
        csrf_secret="foundry-test-csrf-secret-at-least-32-bytes",
        api_token_encryption_keys={"test-v1": "AgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgI="},
        api_token_active_key_id="test-v1",
        cookie_secure=True,
        pipeline_spool_root=str(tmp_path),
        pipeline_allowed_https_hosts="foundry.example",
        pipeline_enable_postgres_writer=True,
        pipeline_enable_mss_writer=mss_enabled,
        pipeline_enable_mcscop_writer=mcscop_enabled,
    )
    registry = load_builtin_connectors(demo=False, registry=ConnectorRegistry(settings))
    with registry_context(registry, settings):
        assert writer_enabled("postgres") is True
        assert writer_enabled("mss") is mss_enabled
        assert writer_enabled("mcscop") is mcscop_enabled
    for provider in ("mss", "mcscop"):
        capabilities = registry.capabilities_for(provider)
        assert capabilities.source and capabilities.destination


def test_all_remote_writers_are_enabled_by_default() -> None:
    settings = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]

    assert settings.pipeline_enable_postgres_writer is True
    assert settings.pipeline_enable_mss_writer is True
    assert settings.pipeline_enable_mcscop_writer is True


def test_upload_timeout_is_publish_uncertain(foundry_sim, tmp_path, monkeypatch) -> None:
    settings = _settings(tmp_path)
    connector = FoundryConnector(settings)
    credentials = {"endpoint": foundry_sim.base_url, "token": TOKEN, "dataset_rid": DATASET}
    locator = FoundryUploadLocator(
        dataset_rid=DATASET, branch="master", file_name="readiness.snappy.parquet"
    )
    session = connector.prepare_destination(
        credentials,
        locator,
        ObjectSchema(locator=locator, columns=()),
        FoundryReplaceFilePolicy(),
        run_id="run-2",
    )
    pl.DataFrame({"event_id": [1]}).write_parquet(session.staging_name, compression="snappy")

    def boom(*_args, **_kwargs):
        raise ConnectorError(TransferErrorCode.CONNECTION_TIMEOUT, "timed out")

    monkeypatch.setattr("app.connectors.foundry.FoundryClient.upload_file", boom)
    with pytest.raises(ConnectorError) as excinfo:
        connector.finalize(session)
    assert excinfo.value.code == TransferErrorCode.PUBLISH_UNCERTAIN


def test_upload_does_not_retry_non_400_client_errors(tmp_path) -> None:
    requests = []

    def handler(request):
        requests.append(request)
        return httpx2.Response(422, request=request, json={"error": "invalid payload"})

    client = FoundryClient(
        {"endpoint": "http://localhost:8765", "token": TOKEN, "dataset_rid": DATASET},
        _settings(tmp_path),
    )
    client._client.close()
    client._client = httpx2.Client(transport=httpx2.MockTransport(handler), follow_redirects=False)
    payload = tmp_path / "output.snappy.parquet"
    pl.DataFrame({"event_id": [1]}).write_parquet(payload, compression="snappy")

    with pytest.raises(ConnectorError) as excinfo:
        client.upload_file(DATASET, payload.name, payload)

    assert excinfo.value.code == TransferErrorCode.INTERNAL_ERROR
    assert excinfo.value.http_status == 422
    assert len(requests) == 1
    assert "preview" not in requests[0].url.query.decode()
    client.close()


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (401, TransferErrorCode.AUTHENTICATION_FAILED),
        (403, TransferErrorCode.PERMISSION_DENIED),
        (409, TransferErrorCode.DESTINATION_CONFLICT),
        (429, TransferErrorCode.RATE_LIMITED),
        (503, TransferErrorCode.PROVIDER_UNAVAILABLE),
    ],
)
def test_upload_does_not_retry_non_400_statuses(tmp_path, status, code) -> None:
    requests = []

    def handler(request):
        requests.append(request)
        return httpx2.Response(status, request=request, json={"error": "failure"})

    client = FoundryClient(
        {"endpoint": "http://localhost:8765", "token": TOKEN, "dataset_rid": DATASET},
        _settings(tmp_path),
    )
    client._client.close()
    client._client = httpx2.Client(transport=httpx2.MockTransport(handler), follow_redirects=False)
    payload = tmp_path / "output.snappy.parquet"
    payload.write_bytes(b"parquet")

    with pytest.raises(ConnectorError) as excinfo:
        client.upload_file(DATASET, payload.name, payload)

    assert excinfo.value.code == code
    assert len(requests) == 1
    assert "preview" not in requests[0].url.query.decode()
    client.close()


def test_upload_retries_only_the_documented_400_preview_compatibility(tmp_path) -> None:
    requests = []

    def handler(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx2.Response(400, request=request, json={"error": "legacy"})
        return httpx2.Response(
            200,
            request=request,
            json={"path": "output.snappy.parquet", "sizeBytes": 7},
        )

    client = FoundryClient(
        {"endpoint": "http://localhost:8765", "token": TOKEN, "dataset_rid": DATASET},
        _settings(tmp_path),
    )
    client._client.close()
    client._client = httpx2.Client(transport=httpx2.MockTransport(handler), follow_redirects=False)
    payload = tmp_path / "output.snappy.parquet"
    payload.write_bytes(b"parquet")

    result = client.upload_file(DATASET, payload.name, payload, branch="release")

    assert result["_publication"] == "legacy_preview_upload"
    assert len(requests) == 2
    assert "preview" not in requests[0].url.query.decode()
    assert requests[1].url.params["preview"] == "true"
    assert requests[1].url.params["branchName"] == "release"
    client.close()


def test_upload_uses_v1_fallback_only_for_http_404(tmp_path) -> None:
    requests = []

    def handler(request):
        requests.append(request)
        if "/api/v2/" in request.url.path:
            return httpx2.Response(404, request=request, json={"error": "missing"})
        return httpx2.Response(
            200,
            request=request,
            json={"filePath": "output.snappy.parquet", "sizeBytes": 7},
        )

    client = FoundryClient(
        {"endpoint": "http://localhost:8765", "token": TOKEN, "dataset_rid": DATASET},
        _settings(tmp_path),
    )
    client._client.close()
    client._client = httpx2.Client(transport=httpx2.MockTransport(handler), follow_redirects=False)
    payload = tmp_path / "output.snappy.parquet"
    payload.write_bytes(b"parquet")

    result = client.upload_file(DATASET, payload.name, payload, branch="release")

    assert result["_api_version"] == 1
    assert len(requests) == 2
    assert requests[1].url.path.endswith(
        "/api/v1/datasets/ri.foundry.main.dataset.example/files:upload"
    )
    assert requests[1].url.params["branchId"] == "release"
    client.close()


def test_standard_upload_commits_without_preview_query(foundry_sim, tmp_path) -> None:
    parquet = tmp_path / "out.snappy.parquet"
    pl.DataFrame({"event_id": [1]}).write_parquet(parquet, compression="snappy")
    url = f"{foundry_sim.base_url}/api/v2/datasets/{DATASET}/files/readiness.snappy.parquet/upload"
    response = httpx2.post(
        url,
        params={"branchName": "master", "transactionType": "UPDATE"},
        headers={"authorization": f"Bearer {TOKEN}", "content-type": "application/octet-stream"},
        content=parquet.read_bytes(),
    )
    assert response.status_code == 200
    assert response.json()["path"] == "readiness.snappy.parquet"


def test_upload_falls_back_for_legacy_preview_only_foundry(foundry_sim, tmp_path) -> None:
    foundry_sim.legacy_preview_only = True
    parquet = tmp_path / "out.snappy.parquet"
    pl.DataFrame({"event_id": [1]}).write_parquet(parquet, compression="snappy")
    client = FoundryClient(
        {"endpoint": foundry_sim.base_url, "token": TOKEN, "dataset_rid": DATASET},
        _settings(tmp_path),
    )

    uploaded = client.upload_file(DATASET, "legacy.snappy.parquet", parquet)

    assert uploaded["path"] == "legacy.snappy.parquet"
    assert uploaded["_publication"] == "legacy_preview_upload"
    assert foundry_sim.last_upload_publication == "legacy_preview_upload"
    client.close()


def test_foundry_health_without_rid_is_untested(foundry_sim, tmp_path) -> None:
    connector = FoundryConnector(_settings(tmp_path))
    health = connector.test_connection({"endpoint": foundry_sim.base_url, "token": TOKEN})
    assert health.status == "untested"
    namespaces = connector.list_namespaces({"endpoint": foundry_sim.base_url, "token": TOKEN})
    assert namespaces == []


def test_foundry_connection_test_preserves_not_found_health_behavior(tmp_path, monkeypatch) -> None:
    class MissingDatasetClient:
        default_rid = DATASET

        def resolve_branch(self, dataset_rid):
            assert dataset_rid == DATASET
            raise ConnectorError(
                TransferErrorCode.SOURCE_NOT_FOUND,
                "synthetic missing dataset",
                retryable=False,
            )

        def close(self):
            pass

    connector = FoundryConnector(_settings(tmp_path))
    client = MissingDatasetClient()
    monkeypatch.setattr(connector, "_client", lambda _credentials: client)

    health = connector.test_connection({"endpoint": "https://foundry.example", "token": TOKEN})

    assert health.status == "connected"
    assert health.message == "Authenticated. Default dataset was not found."


def test_foundry_diagnostic_connection_checks_only_the_saved_default_page(
    tmp_path, monkeypatch
) -> None:
    class DatasetClient:
        default_rid = DATASET
        default_branch = "release"
        dataset_files_api_version = 2

        def __init__(self):
            self.calls = []

        def list_files(self, dataset_rid, branch):
            self.calls.append((dataset_rid, branch))
            return {"data": [{"path": "notes.csv"}], "nextPageToken": "page-2"}

        def close(self):
            pass

    connector = FoundryConnector(_settings(tmp_path))
    client = DatasetClient()
    monkeypatch.setattr(connector, "_client", lambda _credentials: client)

    health = connector.test_diagnostic_connection(
        {"endpoint": "https://foundry.example", "token": TOKEN}
    )

    assert health.status == "connected"
    assert client.calls == [(DATASET, "release")]


@pytest.mark.parametrize("payload", [None, {}, {"data": None}, {"data": {}}])
def test_foundry_diagnostic_rejects_missing_or_invalid_file_lists(
    tmp_path, monkeypatch, payload
) -> None:
    class InvalidListingClient:
        default_rid = DATASET
        default_branch = "release"

        def list_files(self, _dataset_rid, _branch):
            return payload

        def close(self):
            pass

    connector = FoundryConnector(_settings(tmp_path))
    monkeypatch.setattr(connector, "_client", lambda _credentials: InvalidListingClient())

    with pytest.raises(ConnectorError) as error:
        connector.test_diagnostic_connection(
            {"endpoint": "https://foundry.example", "token": TOKEN}
        )

    assert error.value.code == TransferErrorCode.PROVIDER_UNAVAILABLE


def test_foundry_diagnostic_accepts_an_explicit_empty_file_list(tmp_path, monkeypatch) -> None:
    class EmptyListingClient:
        default_rid = DATASET
        default_branch = "release"
        dataset_files_api_version = 2

        def list_files(self, _dataset_rid, _branch):
            return {"data": []}

        def close(self):
            pass

    connector = FoundryConnector(_settings(tmp_path))
    monkeypatch.setattr(connector, "_client", lambda _credentials: EmptyListingClient())

    health = connector.test_diagnostic_connection(
        {"endpoint": "https://foundry.example", "token": TOKEN}
    )

    assert health.status == "connected"


def test_foundry_inspects_one_small_file_and_limits_large_previews(foundry_sim, tmp_path) -> None:
    foundry_sim.files["notes.csv"] = b"event_id,service_date\n1,2026-09-23\n2,2026-09-24\n"
    connector = MssConnector(_settings(tmp_path))
    credentials = {"endpoint": foundry_sim.base_url, "token": TOKEN, "dataset_rid": DATASET}
    locator = FoundryDatasetFilesLocator(
        dataset_rid=DATASET, branch="master", file_paths=["notes.csv"]
    )
    inspected = connector.inspect_object(credentials, locator)
    assert [(column.name, column.data_type) for column in inspected.columns] == [
        ("event_id", "Int64"),
        ("service_date", "Date"),
    ]
    assert list(tmp_path.iterdir()) == []

    parquet = io.BytesIO()
    pl.DataFrame({"event_id": [1], "ready": [True]}).write_parquet(parquet)
    foundry_sim.files["readiness.parquet"] = parquet.getvalue()
    parquet_locator = FoundryDatasetFilesLocator(
        dataset_rid=DATASET, branch="master", file_paths=["readiness.parquet"]
    )
    assert [
        (column.name, column.data_type)
        for column in connector.inspect_object(credentials, parquet_locator).columns
    ] == [("event_id", "Int64"), ("ready", "Boolean")]

    foundry_sim.files["notes.csv"] = b"event_id\n" + b"1\n" * (1024 * 1024 + 1)
    assert connector.inspect_object(credentials, locator).columns == ()
    assert list(tmp_path.iterdir()) == []


def test_foundry_health_and_extract_with_default_rid(foundry_sim, tmp_path) -> None:
    parquet = tmp_path / "readiness.parquet"
    spool = tmp_path / "spool"
    pl.DataFrame({"event_id": [1, 2], "unit_name": ["A", "B"]}).write_parquet(parquet)
    foundry_sim.files = {
        "readiness.parquet": parquet.read_bytes(),
        "notes.csv": b"event_id,unit_name\n1,Alpha\n",
    }
    connector = MssConnector()
    connector.settings = _settings(spool)
    credentials = {"endpoint": foundry_sim.base_url, "token": TOKEN, "dataset_rid": DATASET}
    health = connector.test_connection(credentials)
    assert health.status == "connected"
    namespaces = connector.list_namespaces(credentials)
    assert namespaces[0].name == DATASET
    page = connector.list_objects(credentials, DATASET)
    assert any(item.name.endswith(".csv") or item.name.endswith(".parquet") for item in page.items)
    from app.connectors.locators import FoundryDatasetFilesLocator

    locator = FoundryDatasetFilesLocator(
        dataset_rid=DATASET, branch="release", file_paths=["notes.csv"]
    )
    batches = list(connector.extract(credentials, locator, batch_rows=25, batch_bytes=1024))
    assert batches and batches[0].row_count >= 1
    assert pl.concat([batch.frame for batch in batches]).to_dicts() == [
        {"event_id": 1, "unit_name": "Alpha"}
    ]
    assert foundry_sim.last_download_branch == "release"
    assert list(spool.iterdir()) == []
    connector.abort(
        connector.prepare_destination(
            credentials,
            FoundryUploadLocator(dataset_rid=DATASET, branch="master", file_name="x.parquet"),
            ObjectSchema(locator=locator, columns=()),
            FoundryReplaceFilePolicy(),
            run_id="abort-1",
        )
    )


@pytest.mark.parametrize("file_format", ["csv", "parquet"], ids=["csv", "parquet"])
def test_foundry_extract_accepts_existing_zero_row_files(
    foundry_sim, tmp_path, file_format
) -> None:
    path = "notes.csv" if file_format == "csv" else "readiness.parquet"
    if file_format == "csv":
        foundry_sim.files[path] = b"value,label\n"
    else:
        empty = io.BytesIO()
        pl.DataFrame(schema={"value": pl.Int64, "label": pl.String}).write_parquet(empty)
        foundry_sim.files[path] = empty.getvalue()

    connector = FoundryConnector(_settings(tmp_path))
    credentials = {"endpoint": foundry_sim.base_url, "token": TOKEN, "dataset_rid": DATASET}
    locator = FoundryDatasetFilesLocator(dataset_rid=DATASET, branch="master", file_paths=[path])

    schema = connector.inspect_object(credentials, locator)
    batches = list(connector.extract(credentials, locator, batch_rows=10, batch_bytes=10_000))

    assert [column.name for column in schema.columns] == ["value", "label"]
    assert batches == []


def test_foundry_extract_still_rejects_datasets_without_supported_files(
    monkeypatch, tmp_path
) -> None:
    connector = FoundryConnector(_settings(tmp_path))

    class EmptyCatalog:
        def resolve_branch(self, dataset_rid, branch):
            return branch, []

        def close(self):
            pass

    monkeypatch.setattr(connector, "_client", lambda _credentials: EmptyCatalog())
    credentials = {"endpoint": "http://localhost:8765", "token": TOKEN, "dataset_rid": DATASET}
    locator = FoundryDatasetFilesLocator(
        dataset_rid=DATASET, branch="master", file_paths="all_supported"
    )

    with pytest.raises(ConnectorError) as failure:
        list(connector.extract(credentials, locator, batch_rows=10, batch_bytes=10_000))

    assert failure.value.code is TransferErrorCode.SOURCE_NOT_FOUND
    assert "no CSV or Parquet files" in failure.value.summary


def test_foundry_runtime_rejects_unsupported_saved_ca_profile(tmp_path: Path) -> None:
    with pytest.raises(ConnectorError) as rejected:
        FoundryClient(
            {
                "endpoint": "https://foundry.example",
                "token": TOKEN,
                "ca_profile": "unsupported-profile",
            },
            _settings(tmp_path),
        )
    assert rejected.value.code == TransferErrorCode.ENDPOINT_BLOCKED
    assert rejected.value.retryable is False


@pytest.mark.parametrize(
    ("provider", "adapter"), [("mss", MssConnector), ("mcscop", McscopConnector)]
)
def test_matrix_committed_file_seed_replace_and_sibling(foundry_sim, tmp_path, provider, adapter):
    from app.services.diagnostic_matrix_catalog import SCENARIOS
    from app.services.diagnostic_matrix_verification import MatrixFence, read_fixture
    from app.services.diagnostic_smoke_fixture import COLUMNS, EXPECTED

    foundry_sim.strict_files = True
    connector = adapter(_settings(tmp_path))
    credentials = {
        "endpoint": foundry_sim.base_url,
        "token": TOKEN,
        "dataset_rid": DATASET,
        "branch": "master",
        "_diagnostic_exact_branch": "true",
    }
    case = SCENARIOS[f"matrix.csv.{provider}.replace"]
    target = FoundryUploadLocator(
        dataset_rid=DATASET, branch="master", file_name="matrix-test.parquet"
    )
    sibling = FoundryDatasetFilesLocator(
        dataset_rid=DATASET, branch="master", file_paths=["matrix-sibling.parquet"]
    )
    read_locator = FoundryDatasetFilesLocator(
        dataset_rid=DATASET, branch="master", file_paths=[target.file_name]
    )
    dtypes = dict(
        zip(
            (str(name) for name in COLUMNS),
            [pl.Int64, pl.String, pl.Int64, pl.Decimal(5, 2), pl.Boolean, pl.String],
            strict=True,
        )
    )
    sibling_frame = pl.DataFrame(EXPECTED, schema=dtypes, orient="row")
    sibling_output = io.BytesIO()
    sibling_frame.write_parquet(sibling_output)
    foundry_sim.files[sibling.file_paths[0]] = sibling_output.getvalue()
    limits = {"rows": 100, "bytes": 1_048_576}
    sibling_identity = connector.matrix_file_identity(
        credentials, sibling, max_bytes=limits["bytes"]
    )
    assert sibling_identity

    def stage(seed, expected_identity):
        frame = pl.DataFrame(case.input_rows(seed=seed), schema=dtypes, orient="row")
        schema = ObjectSchema(
            locator=target,
            columns=tuple(ColumnSchema(name, str(dtype)) for name, dtype in frame.schema.items()),
        )
        fence = MatrixFence(
            case, seed, expected_identity, limits, sibling.model_dump(mode="json"), sibling_identity
        )
        session = connector.prepare_matrix_destination(
            credentials,
            target,
            schema,
            case.policy(seed=seed),
            run_id=f"matrix-{'seed' if seed else 'write'}",
            fence=fence,
        )
        connector.write_batch(
            session, TransferBatch(frame, frame.height, int(frame.estimated_size()), 1)
        )
        return session

    seeded = connector.finalize(stage(True, None))
    seed_identity = seeded.details["matrix_target_identity"]
    assert seed_identity == connector.matrix_file_identity(
        credentials, target, max_bytes=limits["bytes"]
    )
    assert (
        read_fixture(connector, credentials, read_locator, case=case, seed=True, limits=limits)[
            "diagnostic_readback_state"
        ]
        == "verified"
    )
    operation = stage(False, seed_identity)
    # A changed sibling is a determinate pre-publication conflict.
    foundry_sim.files["matrix-sibling.parquet"] = b"changed synthetic sentinel"
    with pytest.raises(ConnectorError):
        connector.finalize(operation)
    assert (
        connector.matrix_file_identity(credentials, target, max_bytes=limits["bytes"])
        == seed_identity
    )
    foundry_sim.files["matrix-sibling.parquet"] = sibling_output.getvalue()
    manifest = connector.finalize(stage(False, seed_identity))
    assert manifest.details["publication"] == "committed_upload"
    assert manifest.details["matrix_target_identity"] == connector.matrix_file_identity(
        credentials, target, max_bytes=limits["bytes"]
    )
    assert (
        read_fixture(connector, credentials, read_locator, case=case, seed=False, limits=limits)[
            "diagnostic_readback_state"
        ]
        == "verified"
    )
    assert (
        connector.matrix_file_identity(credentials, sibling, max_bytes=limits["bytes"])
        == sibling_identity
    )
    receipt = connector.create_matrix_dataset(
        credentials, parent_folder_rid="ri.compass.main.folder.matrix-test", name="dm_diag_test"
    )
    assert receipt["parent_match"] is True
    assert receipt["name_match"] is True


def test_matrix_foundry_never_falls_back_to_preview(foundry_sim, tmp_path):
    foundry_sim.legacy_preview_only = True
    client = FoundryClient({"endpoint": foundry_sim.base_url, "token": TOKEN}, _settings(tmp_path))
    path = tmp_path / "matrix.parquet"
    pl.DataFrame({"id": [1]}).write_parquet(path)
    with pytest.raises(ConnectorError) as denied:
        client.upload_file(DATASET, "matrix.parquet", path, branch="master", committed_only=True)
    assert denied.value.code is TransferErrorCode.PERMISSION_DENIED
    assert "matrix.parquet" not in foundry_sim.files
    assert foundry_sim.last_upload_publication == ""
    client.close()


def test_matrix_connection_never_falls_back_to_another_branch(tmp_path, monkeypatch):
    class MissingApprovedBranch:
        default_rid = DATASET
        default_branch = "approved"

        def resolve_branch(self, dataset_rid, preferred_branch=None):
            assert (dataset_rid, preferred_branch) == (DATASET, "approved")
            raise ConnectorError(TransferErrorCode.SOURCE_NOT_FOUND, "Missing exact branch")

        def close(self):
            pass

    connector = FoundryConnector(_settings(tmp_path))
    monkeypatch.setattr(connector, "_client", lambda _credentials: MissingApprovedBranch())
    with pytest.raises(ConnectorError, match="Missing exact branch"):
        connector.test_connection({"_diagnostic_exact_branch": "true"})


def test_matrix_foundry_extract_enforces_aggregate_file_bytes(foundry_sim, tmp_path):
    foundry_sim.strict_files = True
    foundry_sim.files = {
        "a.csv": b"id,label\n1,alpha\n",
        "b.csv": b"id,label\n2,bravo\n",
    }
    connector = FoundryConnector(_settings(tmp_path / "spool"))
    credentials = {
        "endpoint": foundry_sim.base_url,
        "token": TOKEN,
        "dataset_rid": DATASET,
        "branch": "master",
        "_diagnostic_exact_branch": "true",
        "_diagnostic_max_bytes": str(len(foundry_sim.files["a.csv"])),
    }
    locator = FoundryDatasetFilesLocator(
        dataset_rid=DATASET, branch="master", file_paths=["a.csv", "b.csv"]
    )
    with pytest.raises(ConnectorError) as failure:
        list(connector.extract(credentials, locator, batch_rows=10, batch_bytes=1024))
    assert failure.value.code == TransferErrorCode.SOURCE_LIMIT_EXCEEDED
