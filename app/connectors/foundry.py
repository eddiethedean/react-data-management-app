"""Shared Foundry HTTP client for MSS and MCS-COP."""

from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import shutil
import ssl
import stat
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx2
import polars as pl

from app.config import Settings
from app.connectors.base import (
    AbortResult,
    BatchWriteResult,
    CatalogPage,
    ColumnSchema,
    ConnectionHealth,
    DestinationManifest,
    LoadSession,
    ObjectSchema,
    ProvisionedDataset,
    RemoteNamespace,
    RemoteObject,
    TransferBatch,
    bounded_frame_batches,
    map_http_status,
)
from app.connectors.csv_source import profiled_polars_type
from app.connectors.errors import (
    ConnectorError,
    DiagnosticConnectorError,
    TransferErrorCode,
    UnsupportedCsvTimestampError,
)
from app.connectors.locators import (
    FoundryDatasetFilesLocator,
    FoundryUploadLocator,
    Locator,
    WritePolicy,
)
from app.connectors.redaction import redact_text
from app.connectors.registry import connector_settings
from app.connectors.tls import ssl_context_for_bundle
from app.domain.csv_inference import (
    CsvColumnProfile,
    CsvTimestampPrecisionError,
    csv_dialect,
    csv_headers,
    profile_csv_rows,
)
from app.domain.pipelines.guardrails import (
    configured_marker_values,
    matching_metadata_markers,
)

SUPPORTED_SUFFIXES = (".csv", ".parquet")
DEFAULT_BRANCHES = ("master", "main")
MAX_FOUNDRY_CATALOG_PAGES = 1_000
MAX_FOUNDRY_CATALOG_FILES = 100_000
MAX_FOUNDRY_MARKING_IDS = 10_000

_INTEGER_DTYPE_RANGES = (
    (pl.Int8, -(2**7), 2**7 - 1),
    (pl.UInt8, 0, 2**8 - 1),
    (pl.Int16, -(2**15), 2**15 - 1),
    (pl.UInt16, 0, 2**16 - 1),
    (pl.Int32, -(2**31), 2**31 - 1),
    (pl.UInt32, 0, 2**32 - 1),
    (pl.Int64, -(2**63), 2**63 - 1),
    (pl.UInt64, 0, 2**64 - 1),
)
_FLOAT_DTYPES = (pl.Float32, pl.Float64)
PolarsDtype = pl.DataType | type[pl.DataType]


def _integer_dtype_range(data_type: PolarsDtype) -> tuple[int, int] | None:
    for dtype, minimum, maximum in _INTEGER_DTYPE_RANGES:
        if data_type == dtype:
            return minimum, maximum
    return None


def _lossless_common_dtype(data_types: list[PolarsDtype]) -> PolarsDtype | None:
    if not data_types:
        return None
    if all(data_type == data_types[0] for data_type in data_types):
        return data_types[0]

    if all(isinstance(data_type, pl.Decimal) for data_type in data_types):
        decimal_types = [data_type for data_type in data_types if isinstance(data_type, pl.Decimal)]
        if any(
            data_type.precision is None or data_type.scale is None for data_type in decimal_types
        ):
            return None
        scale = max(data_type.scale for data_type in decimal_types if data_type.scale is not None)
        integer_digits = max(
            data_type.precision - data_type.scale
            for data_type in decimal_types
            if data_type.precision is not None and data_type.scale is not None
        )
        precision = max(1, integer_digits + scale)
        if precision <= 38:
            return pl.Decimal(precision=precision, scale=scale)
        return None

    integer_ranges = [_integer_dtype_range(data_type) for data_type in data_types]
    if all(value_range is not None for value_range in integer_ranges):
        minimum = min(value_range[0] for value_range in integer_ranges if value_range is not None)
        maximum = max(value_range[1] for value_range in integer_ranges if value_range is not None)
        for dtype, candidate_minimum, candidate_maximum in _INTEGER_DTYPE_RANGES:
            if candidate_minimum <= minimum and maximum <= candidate_maximum:
                return dtype
        return None

    if all(data_type in _FLOAT_DTYPES for data_type in data_types):
        return pl.Float64

    if all(
        value_range is not None or data_type in _FLOAT_DTYPES
        for data_type, value_range in zip(data_types, integer_ranges, strict=True)
    ):
        float_dtype = pl.Float64 if pl.Float64 in data_types else pl.Float32
        exact_integer_limit = 2**53 if float_dtype == pl.Float64 else 2**24
        bounds = [value_range for value_range in integer_ranges if value_range is not None]
        if all(
            -exact_integer_limit <= value <= exact_integer_limit
            for pair in bounds
            for value in pair
        ):
            return float_dtype

    return None


def _lossless_common_schema(
    schemas: Sequence[Mapping[str, PolarsDtype]],
    decimal_value_profiles: Mapping[str, tuple[int, int]] | None = None,
) -> dict[str, PolarsDtype] | None:
    if not schemas:
        return None
    columns = list(schemas[0])
    if any(list(schema) != columns for schema in schemas[1:]):
        return None

    common: dict[str, PolarsDtype] = {}
    for column in columns:
        column_types = [schema[column] for schema in schemas]
        profile = (decimal_value_profiles or {}).get(column)
        if profile is not None and all(
            isinstance(data_type, pl.Decimal) for data_type in column_types
        ):
            scale, integer_digits = profile
            precision = max(1, scale + integer_digits)
            data_type = pl.Decimal(precision=precision, scale=scale) if precision <= 38 else None
        else:
            data_type = _lossless_common_dtype(column_types)
        if data_type is None:
            return None
        common[column] = data_type
    return common


def _schema_casts(schema: Mapping[str, PolarsDtype]) -> list[pl.Expr]:
    return [pl.col(column).cast(data_type, strict=True) for column, data_type in schema.items()]


def _decimal_value_profiles(frames: Sequence[pl.DataFrame]) -> dict[str, tuple[int, int]]:
    profiles: dict[str, tuple[int, int]] = {}
    for frame in frames:
        for column, data_type in frame.schema.items():
            if not isinstance(data_type, pl.Decimal):
                continue
            scale = 0
            integer_digits = 0
            series = frame[column]
            for value in (series.min(), series.max()):
                if value is None:
                    continue
                number = Decimal(str(value))
                if not number:
                    continue
                scale = max(scale, max(-int(number.as_tuple().exponent), 0))
                integer_digits = max(integer_digits, max(number.adjusted() + 1, 0))
            previous_scale, previous_integer_digits = profiles.get(column, (0, 0))
            profiles[column] = (
                max(previous_scale, scale),
                max(previous_integer_digits, integer_digits),
            )
    return profiles


def _merge_decimal_value_profiles(
    *profiles: Mapping[str, tuple[int, int]],
) -> dict[str, tuple[int, int]]:
    merged: dict[str, tuple[int, int]] = {}
    for profile in profiles:
        for column, (scale, integer_digits) in profile.items():
            old_scale, old_integer_digits = merged.get(column, (0, 0))
            merged[column] = (
                max(old_scale, scale),
                max(old_integer_digits, integer_digits),
            )
    return merged


def _read_decimal_value_profiles(metadata: Mapping[str, str]) -> dict[str, tuple[int, int]]:
    try:
        raw_profiles = json.loads(metadata.get("decimal_value_profiles", "{}"))
    except (TypeError, ValueError):
        return {}
    if not isinstance(raw_profiles, dict):
        return {}
    profiles: dict[str, tuple[int, int]] = {}
    for column, profile in raw_profiles.items():
        if not isinstance(column, str) or not isinstance(profile, dict):
            continue
        scale = profile.get("scale")
        integer_digits = profile.get("integer_digits")
        if (
            type(scale) is int
            and type(integer_digits) is int
            and scale >= 0
            and integer_digits >= 0
        ):
            profiles[column] = (scale, integer_digits)
    return profiles


def _store_decimal_value_profiles(
    metadata: dict[str, str], profiles: Mapping[str, tuple[int, int]]
) -> None:
    metadata["decimal_value_profiles"] = json.dumps(
        {
            column: {"scale": scale, "integer_digits": integer_digits}
            for column, (scale, integer_digits) in profiles.items()
        },
        separators=(",", ":"),
    )


def _polars_dtype(data_type: str):
    folded = data_type.casefold()
    if folded.startswith("interval") or folded.startswith("duration"):
        return pl.Duration("us")
    if "bool" in folded:
        return pl.Boolean
    if folded == "int8":
        return pl.Int8
    if folded == "int16":
        return pl.Int16
    if folded == "int32":
        return pl.Int32
    if folded == "int64":
        return pl.Int64
    if folded == "uint8":
        return pl.UInt8
    if folded == "uint16":
        return pl.UInt16
    if folded == "uint32":
        return pl.UInt32
    if folded == "uint64":
        return pl.UInt64
    if folded == "float32":
        return pl.Float32
    if folded == "float64":
        return pl.Float64
    if "int" in folded:
        return pl.Int64
    if "float" in folded or "double" in folded:
        return pl.Float64
    if folded == "date":
        return pl.Date
    if folded.startswith("datetime") or folded.startswith("timestamp"):
        return pl.Datetime("us")
    if folded.startswith("time"):
        return pl.Time
    decimal = re.search(r"precision=(\d+|none),\s*scale=(\d+|none)", folded)
    if decimal:
        precision_text, scale_text = decimal.groups()
        if precision_text == "none" and scale_text == "none":
            # Polars requires an integer scale. Empty outputs have no observed
            # values from which to infer one, so use a valid zero-scale Decimal.
            return pl.Decimal(precision=38, scale=0)
        if precision_text == "none" or scale_text == "none":
            return pl.String
        precision = min(38, int(precision_text))
        return pl.Decimal(precision=precision, scale=min(precision, int(scale_text)))
    if "decimal" in folded or "numeric" in folded:
        # An unconstrained PostgreSQL NUMERIC can have per-row scales that do
        # not fit one Polars Decimal dtype. Preserve its exact text form.
        return pl.String
    if "binary" in folded or "bytea" in folded:
        return pl.Binary
    return pl.String


def normalize_foundry_base(endpoint: str) -> str:
    raw = endpoint.strip()
    parsed = urlsplit(raw)
    if parsed.scheme.casefold() in {"http", "https"}:
        try:
            _ = parsed.port
        except ValueError as exc:
            raise ValueError("Foundry endpoint contains an invalid port.") from exc
        if (
            not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or any(character.isspace() for character in raw)
            or "\\" in raw
        ):
            raise ValueError("Foundry endpoint must be a clean HTTP(S) URL.")
        scheme = parsed.scheme.casefold()
        host = parsed.hostname.casefold()
        if scheme == "http" and host not in {"127.0.0.1", "localhost", "::1"}:
            scheme = "https"
        path = parsed.path.rstrip("/")
        return f"{scheme}://{parsed.netloc}{path}"
    if "://" in raw:
        raise ValueError("Foundry endpoint must use HTTP or HTTPS.")
    raw = re.sub(r"^https?://", "", raw, flags=re.IGNORECASE).strip("/")
    return f"https://{raw}"


def host_from_endpoint(endpoint: str) -> str:
    parsed = urlsplit(normalize_foundry_base(endpoint))
    return (parsed.hostname or "").casefold().rstrip(".")


def assert_host_allowed(hostname: str, settings: Settings) -> None:
    if settings.is_demo_mode:
        return
    allowed = settings.allowed_https_hosts
    if hostname not in allowed and not any(hostname.endswith(f".{item}") for item in allowed):
        raise ConnectorError(
            TransferErrorCode.ENDPOINT_BLOCKED,
            "That Foundry host is not on the operator allowlist.",
            retryable=False,
        )


class FoundryClient:
    def __init__(self, credentials: Mapping[str, str], settings: Settings | None = None):
        self.settings = settings or connector_settings()
        endpoint = credentials.get("endpoint") or credentials.get("url") or ""
        if not endpoint:
            raise ConnectorError(
                TransferErrorCode.CREDENTIALS_MISSING, "Foundry endpoint is required."
            )
        try:
            self.base_url = normalize_foundry_base(endpoint)
        except ValueError as exc:
            raise ConnectorError(
                TransferErrorCode.CREDENTIALS_MISSING, "The Foundry endpoint is invalid."
            ) from exc
        assert_host_allowed(host_from_endpoint(endpoint), self.settings)
        token = credentials.get("token", "")
        if not token:
            raise ConnectorError(
                TransferErrorCode.CREDENTIALS_MISSING, "Foundry API token is required."
            )
        self.headers = {"authorization": f"Bearer {token}"}
        self.default_rid = credentials.get("dataset_rid", "")
        self.default_branch = credentials.get("branch", "") or "master"
        ca_profile = (credentials.get("ca_profile") or "system").casefold()
        ca_bundle = self.settings.pipeline_ca_bundle
        if ca_profile not in {"system", "default", "nipr"}:
            raise ConnectorError(
                TransferErrorCode.ENDPOINT_BLOCKED,
                "The saved Foundry TLS CA profile is unsupported. Select an operator-approved profile.",
                retryable=False,
            )
        verify: ssl.SSLContext | bool = (
            ssl_context_for_bundle(ca_bundle)
            if ca_bundle and ca_profile not in {"system", "default"}
            else True
        )
        timeout = httpx2.Timeout(
            connect=self.settings.pipeline_http_connect_seconds,
            read=self.settings.pipeline_http_read_seconds,
            write=self.settings.pipeline_http_write_seconds,
            pool=self.settings.pipeline_http_connect_seconds,
        )
        self._client = httpx2.Client(
            headers=self.headers,
            timeout=timeout,
            verify=verify,
            follow_redirects=False,
        )
        self._dataset_files_api_version: int | None = None
        self._dataset_create_api_version: int | None = None
        self._dataset_upload_api_version: int | None = None

    def close(self) -> None:
        self._client.close()

    def request(self, method: str, url: str, *, for_destination: bool = False, **kwargs):
        try:
            response = self._client.request(method, url, **kwargs)
        except httpx2.TimeoutException as exc:
            raise ConnectorError(
                TransferErrorCode.CONNECTION_TIMEOUT, "The Foundry request timed out."
            ) from exc
        except httpx2.TransportError as exc:
            summary = redact_text(str(exc))
            code = (
                TransferErrorCode.TLS_FAILED
                if "ssl" in summary.casefold() or "certificate" in summary.casefold()
                else TransferErrorCode.PROVIDER_UNAVAILABLE
            )
            raise ConnectorError(code, "The Foundry endpoint could not be reached.") from exc
        if not 200 <= response.status_code < 300:
            code = map_http_status(
                response.status_code,
                for_destination=for_destination or "/upload" in url,
            )
            raise ConnectorError(
                code,
                f"Foundry returned HTTP {response.status_code}.",
                http_status=response.status_code,
            )
        return response

    def list_files(self, dataset_rid: str, branch: str, cursor: str | None = None) -> dict:
        params = {"branchName": branch}
        if cursor:
            params["pageToken"] = cursor
        versions = (
            (self._dataset_files_api_version,)
            if self._dataset_files_api_version is not None
            else (2, 1)
        )
        last_error: ConnectorError | None = None
        for version in versions:
            url = f"{self.base_url}/api/v{version}/datasets/{dataset_rid}/files"
            try:
                payload = self.request("GET", url, params=params).json()
            except ConnectorError as exc:
                last_error = exc
                if (
                    self._dataset_files_api_version is None
                    and version == 2
                    and exc.code == TransferErrorCode.SOURCE_NOT_FOUND
                ):
                    continue
                raise
            self._dataset_files_api_version = version
            return payload
        raise last_error or ConnectorError(
            TransferErrorCode.SOURCE_NOT_FOUND, "Could not list dataset files."
        )

    @property
    def dataset_files_api_version(self) -> int | None:
        return self._dataset_files_api_version

    @property
    def dataset_create_api_version(self) -> int | None:
        return self._dataset_create_api_version

    @property
    def dataset_upload_api_version(self) -> int | None:
        return self._dataset_upload_api_version

    def list_all_files(self, dataset_rid: str, branch: str) -> list[dict]:
        """Collect a complete, bounded Foundry file listing without silent truncation."""

        cursor: str | None = None
        seen_cursors: set[str] = set()
        files: list[dict] = []
        for _page_number in range(MAX_FOUNDRY_CATALOG_PAGES):
            payload = self.list_files(dataset_rid, branch, cursor=cursor)
            if not isinstance(payload, dict):
                raise ConnectorError(
                    TransferErrorCode.PROVIDER_UNAVAILABLE,
                    "Foundry returned an invalid file listing.",
                )
            page = payload.get("data") or []
            if not isinstance(page, list):
                raise ConnectorError(
                    TransferErrorCode.PROVIDER_UNAVAILABLE,
                    "Foundry returned an invalid file listing.",
                )
            files.extend(item for item in page if isinstance(item, dict))
            if len(files) > MAX_FOUNDRY_CATALOG_FILES:
                raise ConnectorError(
                    TransferErrorCode.SOURCE_LIMIT_EXCEEDED,
                    "The Foundry dataset contains too many files to enumerate safely.",
                    retryable=False,
                )
            next_cursor = payload.get("nextPageToken")
            if not next_cursor:
                return files
            cursor = str(next_cursor)
            if cursor in seen_cursors:
                raise ConnectorError(
                    TransferErrorCode.PROVIDER_UNAVAILABLE,
                    "Foundry returned a repeated catalog cursor.",
                )
            seen_cursors.add(cursor)
        raise ConnectorError(
            TransferErrorCode.SOURCE_LIMIT_EXCEEDED,
            "The Foundry dataset exceeded the catalog page limit.",
            retryable=False,
        )

    def sensitivity_metadata(
        self, dataset_rid: str, branch: str, configured: frozenset[str]
    ) -> tuple[tuple[str, ...], dict[str, tuple[str, ...]]]:
        """Read configured table/column markers without retaining free-form metadata."""

        if not configured:
            return (), {}
        table_markers: set[str] = set()
        column_markers: dict[str, tuple[str, ...]] = {}
        schema_url = f"{self.base_url}/api/v2/datasets/{dataset_rid}/getSchema"
        try:
            payload = self.request("GET", schema_url, params={"branchName": branch}).json()
        except ConnectorError as exc:
            raise ConnectorError(
                TransferErrorCode.PROVIDER_UNAVAILABLE,
                "Foundry sensitivity metadata could not be verified.",
                retryable=exc.retryable,
            ) from exc
        except (ValueError, json.JSONDecodeError) as exc:
            raise ConnectorError(
                TransferErrorCode.PROVIDER_UNAVAILABLE,
                "Foundry returned invalid sensitivity metadata.",
                retryable=False,
            ) from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("schema"), dict):
            raise ConnectorError(
                TransferErrorCode.PROVIDER_UNAVAILABLE,
                "Foundry returned incomplete sensitivity metadata.",
                retryable=False,
            )
        schema = payload["schema"]
        fields = schema.get("fieldSchemaList")
        if not isinstance(fields, list):
            raise ConnectorError(
                TransferErrorCode.PROVIDER_UNAVAILABLE,
                "Foundry returned invalid column sensitivity metadata.",
                retryable=False,
            )
        if schema.get("customMetadata") is not None and not isinstance(
            schema.get("customMetadata"), dict
        ):
            raise ConnectorError(
                TransferErrorCode.PROVIDER_UNAVAILABLE,
                "Foundry returned invalid table sensitivity metadata.",
                retryable=False,
            )
        table_markers.update(matching_metadata_markers(schema.get("customMetadata"), configured))
        for item in fields or []:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("name"), str)
                or not item["name"].strip()
                or (
                    item.get("customMetadata") is not None
                    and not isinstance(item.get("customMetadata"), dict)
                )
            ):
                raise ConnectorError(
                    TransferErrorCode.PROVIDER_UNAVAILABLE,
                    "Foundry returned invalid column sensitivity metadata.",
                    retryable=False,
                )
            name = item["name"]
            markers = matching_metadata_markers(item.get("customMetadata"), configured)
            if markers:
                column_markers[name] = markers

        encoded_rid = quote(dataset_rid, safe=".")
        markings_url = f"{self.base_url}/api/v2/filesystem/resources/{encoded_rid}/markings"
        cursor: str | None = None
        seen_cursors: set[str] = set()
        marking_ids: list[str] = []
        for _page_number in range(MAX_FOUNDRY_CATALOG_PAGES):
            params = {"pageToken": cursor} if cursor else {}
            try:
                payload = self.request("GET", markings_url, params=params).json()
            except ConnectorError as exc:
                raise ConnectorError(
                    TransferErrorCode.PROVIDER_UNAVAILABLE,
                    "Foundry resource sensitivity markings could not be verified.",
                    retryable=exc.retryable,
                ) from exc
            except (ValueError, json.JSONDecodeError) as exc:
                raise ConnectorError(
                    TransferErrorCode.PROVIDER_UNAVAILABLE,
                    "Foundry returned invalid resource sensitivity markings.",
                    retryable=False,
                ) from exc
            if not isinstance(payload, dict):
                raise ConnectorError(
                    TransferErrorCode.PROVIDER_UNAVAILABLE,
                    "Foundry returned incomplete resource sensitivity markings.",
                    retryable=False,
                )
            page_marking_ids = payload.get("data", [])
            if not isinstance(page_marking_ids, list):
                raise ConnectorError(
                    TransferErrorCode.PROVIDER_UNAVAILABLE,
                    "Foundry returned incomplete resource sensitivity markings.",
                    retryable=False,
                )
            if any(not isinstance(item, str) or not item.strip() for item in page_marking_ids):
                raise ConnectorError(
                    TransferErrorCode.PROVIDER_UNAVAILABLE,
                    "Foundry returned invalid resource sensitivity markings.",
                    retryable=False,
                )
            marking_ids.extend(item.strip() for item in page_marking_ids)
            if len(marking_ids) > MAX_FOUNDRY_MARKING_IDS:
                raise ConnectorError(
                    TransferErrorCode.SOURCE_LIMIT_EXCEEDED,
                    "The Foundry resource has too many markings to verify safely.",
                    retryable=False,
                )
            next_cursor = payload.get("nextPageToken")
            if next_cursor is not None and not isinstance(next_cursor, str):
                raise ConnectorError(
                    TransferErrorCode.PROVIDER_UNAVAILABLE,
                    "Foundry returned an invalid resource marking cursor.",
                    retryable=False,
                )
            if not next_cursor:
                break
            cursor = next_cursor
            if cursor in seen_cursors:
                raise ConnectorError(
                    TransferErrorCode.PROVIDER_UNAVAILABLE,
                    "Foundry returned a repeated resource marking cursor.",
                )
            seen_cursors.add(cursor)
        else:
            raise ConnectorError(
                TransferErrorCode.SOURCE_LIMIT_EXCEEDED,
                "The Foundry resource markings exceeded the page limit.",
                retryable=False,
            )

        # A marking may appear on more than one page. Preserve the provider's
        # first-seen order while resolving each ID only once.
        for marking_id in dict.fromkeys(marking_ids):
            direct = matching_metadata_markers(marking_id, configured)
            if direct:
                table_markers.update(direct)
                continue
            marking_url = f"{self.base_url}/api/v2/admin/markings/{quote(marking_id, safe='')}"
            try:
                marking = self.request("GET", marking_url).json()
            except ConnectorError as exc:
                raise ConnectorError(
                    TransferErrorCode.PROVIDER_UNAVAILABLE,
                    "A Foundry resource marking could not be verified.",
                    retryable=exc.retryable,
                ) from exc
            except (ValueError, json.JSONDecodeError) as exc:
                raise ConnectorError(
                    TransferErrorCode.PROVIDER_UNAVAILABLE,
                    "Foundry returned invalid resource marking metadata.",
                    retryable=False,
                ) from exc
            if (
                not isinstance(marking, dict)
                or not isinstance(marking.get("name"), str)
                or not marking["name"].strip()
            ):
                raise ConnectorError(
                    TransferErrorCode.PROVIDER_UNAVAILABLE,
                    "Foundry returned incomplete resource marking metadata.",
                    retryable=False,
                )
            table_markers.update(matching_metadata_markers(marking.get("name"), configured))
        return tuple(sorted(table_markers)), column_markers

    def resolve_branch(
        self, dataset_rid: str, preferred_branch: str | None = None
    ) -> tuple[str, list[dict]]:
        branches = (
            [preferred_branch]
            if preferred_branch
            else list(dict.fromkeys((self.default_branch, *DEFAULT_BRANCHES)))
        )
        last_error: ConnectorError | None = None
        for branch in branches:
            try:
                files = self.list_all_files(dataset_rid, branch)
                return branch, files
            except ConnectorError as exc:
                last_error = exc
                continue
        raise last_error or ConnectorError(
            TransferErrorCode.SOURCE_NOT_FOUND, "Could not list dataset files."
        )

    def download_file(
        self,
        dataset_rid: str,
        branch: str,
        path: str,
        dest: Path,
        *,
        max_bytes: int | None = None,
    ) -> int:
        encoded = quote(path, safe="")
        try:
            versions = (
                (self._dataset_files_api_version,)
                if self._dataset_files_api_version is not None
                else (2, 1)
            )
            last_error: ConnectorError | None = None
            for version in versions:
                url = (
                    f"{self.base_url}/api/v{version}/datasets/{dataset_rid}/files/{encoded}/content"
                )
                with self._client.stream(
                    "GET", url, params={"branchName": branch}, headers=self.headers
                ) as response:
                    if not 200 <= response.status_code < 300:
                        error = ConnectorError(
                            map_http_status(response.status_code),
                            f"Foundry returned HTTP {response.status_code}.",
                        )
                        last_error = error
                        if (
                            self._dataset_files_api_version is None
                            and version == 2
                            and error.code == TransferErrorCode.SOURCE_NOT_FOUND
                        ):
                            continue
                        raise error
                    self._dataset_files_api_version = version
                    written = 0
                    byte_limit = (
                        self.settings.pipeline_max_source_bytes if max_bytes is None else max_bytes
                    )
                    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                    descriptor = os.open(dest, flags, 0o600)
                    complete = False
                    try:
                        with os.fdopen(descriptor, "wb") as handle:
                            for chunk in response.iter_bytes():
                                written += len(chunk)
                                if written > byte_limit:
                                    raise ConnectorError(
                                        TransferErrorCode.SOURCE_LIMIT_EXCEEDED,
                                        "The dataset file exceeds the configured source size limit.",
                                    )
                                handle.write(chunk)
                        complete = True
                    finally:
                        if not complete:
                            dest.unlink(missing_ok=True)
                    return written
            raise last_error or ConnectorError(
                TransferErrorCode.SOURCE_NOT_FOUND, "Could not download the dataset file."
            )
        except httpx2.TimeoutException as exc:
            raise ConnectorError(
                TransferErrorCode.CONNECTION_TIMEOUT, "The Foundry request timed out."
            ) from exc
        except httpx2.TransportError as exc:
            summary = redact_text(str(exc))
            code = (
                TransferErrorCode.TLS_FAILED
                if "ssl" in summary.casefold() or "certificate" in summary.casefold()
                else TransferErrorCode.PROVIDER_UNAVAILABLE
            )
            raise ConnectorError(code, "The Foundry endpoint could not be reached.") from exc

    def upload_file(
        self,
        dataset_rid: str,
        file_name: str,
        path: Path,
        *,
        branch: str = "master",
        committed_only: bool = False,
    ) -> dict:
        v2_url = (
            f"{self.base_url}/api/v2/datasets/{dataset_rid}/files/"
            f"{quote(file_name, safe='')}/upload"
        )
        publication = "committed_upload"
        try:
            with path.open("rb") as handle:
                response = self.request(
                    "POST",
                    v2_url,
                    for_destination=True,
                    params={"branchName": branch, "transactionType": "UPDATE"},
                    headers={**self.headers, "content-type": "application/octet-stream"},
                    content=handle,
                )
        except ConnectorError as exc:
            if exc.code == TransferErrorCode.INTERNAL_ERROR and exc.http_status == 400:
                if committed_only:
                    raise ConnectorError(
                        TransferErrorCode.PERMISSION_DENIED,
                        "Committed scratch upload is unavailable; preview upload is not permitted.",
                        retryable=False,
                    ) from exc
                # Older Foundry deployments used by the original NIPR scripts can
                # reject the current committed-upload query unless preview=true is
                # present. A 400 response is safe to retry because no transaction
                # was accepted; all ambiguous network failures still fail closed.
                publication = "legacy_preview_upload"
                try:
                    with path.open("rb") as handle:
                        response = self.request(
                            "POST",
                            v2_url,
                            for_destination=True,
                            params={"preview": "true", "branchName": branch},
                            headers={
                                **self.headers,
                                "content-type": "application/octet-stream",
                            },
                            content=handle,
                        )
                except ConnectorError as preview_exc:
                    if preview_exc.code != TransferErrorCode.DESTINATION_NOT_FOUND:
                        raise
                    response = self._upload_file_v1(dataset_rid, file_name, path, branch)
                    publication = "committed_upload"
                    self._dataset_upload_api_version = 1
                else:
                    self._dataset_upload_api_version = 2
            elif exc.code == TransferErrorCode.DESTINATION_NOT_FOUND:
                response = self._upload_file_v1(dataset_rid, file_name, path, branch)
                self._dataset_upload_api_version = 1
            else:
                raise
        else:
            self._dataset_upload_api_version = 2
        fallback = {
            "path": file_name,
            "sizeBytes": path.stat().st_size,
            "_publication": publication,
            "_api_version": self._dataset_upload_api_version,
        }
        if response.content:
            try:
                payload = response.json()
            except (json.JSONDecodeError, ValueError):
                return fallback
            if isinstance(payload, dict):
                return {
                    **payload,
                    "_publication": publication,
                    "_api_version": self._dataset_upload_api_version,
                }
            return fallback
        return fallback

    def _upload_file_v1(self, dataset_rid: str, file_name: str, path: Path, branch: str):
        """Use the stable v1 upload contract when the v2 resource is unavailable."""

        url = f"{self.base_url}/api/v1/datasets/{dataset_rid}/files:upload"
        with path.open("rb") as handle:
            return self.request(
                "POST",
                url,
                for_destination=True,
                params={
                    "filePath": file_name,
                    "branchId": branch,
                    "transactionType": "UPDATE",
                },
                headers={**self.headers, "content-type": "application/octet-stream"},
                content=handle,
            )

    def create_dataset(self, parent_folder_rid: str, name: str) -> dict:
        try:
            versions = (
                (self._dataset_create_api_version,)
                if self._dataset_create_api_version is not None
                else (2, 1)
            )
            response = None
            last_error: ConnectorError | None = None
            for version in versions:
                url = f"{self.base_url}/api/v{version}/datasets"
                try:
                    response = self.request(
                        "POST",
                        url,
                        for_destination=True,
                        json={"parentFolderRid": parent_folder_rid, "name": name},
                    )
                except ConnectorError as exc:
                    last_error = exc
                    if (
                        self._dataset_create_api_version is None
                        and version == 2
                        and exc.code == TransferErrorCode.DESTINATION_NOT_FOUND
                    ):
                        continue
                    raise
                self._dataset_create_api_version = version
                break
            if response is None:
                raise last_error or ConnectorError(
                    TransferErrorCode.DESTINATION_NOT_FOUND,
                    "Foundry dataset creation is unavailable.",
                )
        except ConnectorError as exc:
            if exc.code in {
                TransferErrorCode.CONNECTION_TIMEOUT,
                TransferErrorCode.PROVIDER_UNAVAILABLE,
            }:
                raise ConnectorError(
                    TransferErrorCode.PUBLISH_UNCERTAIN,
                    "Foundry may have created the dataset, but did not confirm the request.",
                    retryable=False,
                ) from exc
            if exc.code == TransferErrorCode.PERMISSION_DENIED:
                raise ConnectorError(
                    exc.code,
                    "The token cannot create a dataset in that Foundry folder.",
                    retryable=False,
                ) from exc
            if exc.code == TransferErrorCode.DESTINATION_NOT_FOUND:
                raise ConnectorError(
                    exc.code,
                    "The Foundry folder was not found or is not visible to this token.",
                    retryable=False,
                ) from exc
            if exc.code == TransferErrorCode.DESTINATION_CONFLICT:
                raise ConnectorError(
                    exc.code,
                    "A resource with that name already exists in the Foundry folder.",
                    retryable=False,
                ) from exc
            raise
        try:
            payload = response.json()
        except (json.JSONDecodeError, ValueError) as exc:
            raise ConnectorError(
                TransferErrorCode.PROVIDER_UNAVAILABLE,
                "Foundry returned invalid dataset metadata.",
                retryable=False,
            ) from exc
        if not isinstance(payload, dict) or not payload.get("rid"):
            raise ConnectorError(
                TransferErrorCode.PROVIDER_UNAVAILABLE,
                "Foundry did not return the new dataset RID.",
                retryable=False,
            )
        return payload


def supported_files(entries: list[dict]) -> list[dict]:
    selected = []
    for entry in entries:
        path = str(entry.get("path") or "")
        if path.lower().endswith(SUPPORTED_SUFFIXES):
            selected.append(entry)
    return selected


MAX_FOUNDRY_SCHEMA_PREVIEW_BYTES = 2 * 1024 * 1024


def _source_file_scan(path: Path, file_path: str) -> pl.LazyFrame:
    if file_path.casefold().endswith(".parquet"):
        return pl.scan_parquet(path)
    scan, _ = _csv_file_scan(path)
    return scan


def _csv_file_scan(path: Path) -> tuple[pl.LazyFrame, tuple[CsvColumnProfile, ...]]:
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
        )
        with os.fdopen(descriptor, "r", encoding="utf-8-sig", newline="") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise ValueError("The Foundry CSV source must be a regular file.")
            dialect = csv_dialect(handle.read(16_384))
            handle.seek(0)
            reader = csv.reader(handle, dialect=dialect)
            try:
                headers = csv_headers(next(reader), max_columns=1_000)
            except StopIteration as exc:
                raise ValueError("The CSV must contain a header row.") from exc
            _, profiles = profile_csv_rows(headers, reader)
        scan = pl.scan_csv(
            path,
            infer_schema_length=0,
            separator=dialect.delimiter,
            quote_char=dialect.quotechar,
            new_columns=headers,
            schema_overrides={name: pl.String for name in headers},
        )
        casts = []
        for column in profiles:
            if column.inferred_type in {"text", "empty"}:
                continue
            value = pl.col(column.name).str.strip_chars()
            if column.inferred_type == "boolean":
                value = value.str.to_lowercase()
                parsed = (
                    pl.when(value == "")
                    .then(None)
                    .otherwise(value)
                    .replace_strict(
                        {"true": True, "false": False},
                        return_dtype=pl.Boolean,
                    )
                )
                casts.append(parsed.alias(column.name))
                continue
            if column.inferred_type == "time":
                # Polars' inferred time parser chooses one format for the
                # column. Normalize Python's accepted T prefix, comma
                # fractions, and minute-only precision to one seconds format.
                normalized_time = (
                    pl.when(value.str.contains(r"^[Tt]\d"))
                    .then(value.str.slice(1))
                    .otherwise(value)
                )
                normalized_time = normalized_time.str.replace_all(",", ".", literal=True)
                has_minute_fraction = normalized_time.str.contains(r"^\d{2}:\d{2}\.\d+$")
                minute_fraction_time = pl.concat_str(
                    [
                        normalized_time.str.slice(0, 5),
                        pl.lit(":00."),
                        normalized_time.str.slice(6),
                    ]
                )
                normalized_time = (
                    pl.when(has_minute_fraction)
                    .then(minute_fraction_time)
                    .otherwise(normalized_time)
                )
                has_minutes_only = normalized_time.str.contains(r"^\d{2}:\d{2}$")
                normalized_time = (
                    pl.when(has_minutes_only)
                    .then(pl.concat_str([normalized_time, pl.lit(":00")]))
                    .otherwise(normalized_time)
                )
                casts.append(
                    pl.when(normalized_time == "")
                    .then(None)
                    .otherwise(normalized_time)
                    .str.to_time(strict=True)
                    .alias(column.name)
                )
                continue
            if column.inferred_type == "datetime":
                # Accept both ISO separators and minute precision, as the CSV profiler does.
                casts.append(
                    pl.when(value == "")
                    .then(None)
                    .otherwise(value)
                    .str.to_datetime(
                        time_unit="us",
                        time_zone="UTC" if column.timezone_aware else None,
                        strict=True,
                    )
                    .alias(column.name)
                )
                continue
            casts.append(
                pl.when(value == "")
                .then(None)
                .otherwise(value)
                .cast(profiled_polars_type(column), strict=True)
                .alias(column.name)
            )
        if casts:
            scan = scan.with_columns(casts)
        return scan, profiles
    except CsvTimestampPrecisionError as exc:
        raise UnsupportedCsvTimestampError(exc) from exc
    except (OSError, UnicodeError, csv.Error, ValueError) as exc:
        raise ConnectorError(
            TransferErrorCode.UNSUPPORTED_TYPE,
            "The selected Foundry CSV file could not be profiled safely.",
            retryable=False,
        ) from exc


class FoundryConnector:
    capabilities = None  # set by subclass

    def __init__(self, settings: Settings | None = None):
        self.settings = settings or connector_settings()
        self._load_credentials: dict[str, str] = {}

    def _client(self, credentials) -> FoundryClient:
        return FoundryClient(credentials, self.settings)

    def inspect_sensitivity_metadata(
        self, credentials, locator: Locator
    ) -> tuple[tuple[str, ...], dict[str, tuple[str, ...]]]:
        """Refresh Foundry markings without downloading or profiling source files."""

        if not isinstance(locator, FoundryDatasetFilesLocator):
            return (), {}
        client = self._client(credentials)
        try:
            branch = locator.branch or client.default_branch
            configured = configured_marker_values(self.settings.pipeline_sensitive_metadata_markers)
            return client.sensitivity_metadata(locator.dataset_rid, branch, configured)
        finally:
            client.close()

    def create_dataset(
        self, credentials, *, parent_folder_rid: str, name: str
    ) -> ProvisionedDataset:
        client = self._client(credentials)
        try:
            payload = client.create_dataset(parent_folder_rid, name)
            return ProvisionedDataset(
                dataset_rid=str(payload["rid"]),
                name=name,
                parent_folder_rid=parent_folder_rid,
                branch="master",
            )
        finally:
            client.close()

    def create_matrix_dataset(self, credentials, *, parent_folder_rid: str, name: str):
        client = self._client(credentials)
        try:
            payload = client.create_dataset(parent_folder_rid, name)
            parent = payload.get("parentFolderRid")
            returned_name = payload.get("name")
            return {
                "rid": payload.get("rid"),
                "parent_match": parent == parent_folder_rid if parent is not None else None,
                "name_match": returned_name == name if returned_name is not None else None,
            }
        finally:
            client.close()

    def test_connection(self, credentials) -> ConnectionHealth:
        client = self._client(credentials)
        try:
            rid = client.default_rid
            if not rid:
                return ConnectionHealth(
                    status="untested",
                    message="Provide a default dataset RID to verify Foundry access.",
                    latency_ms=0,
                )
            try:
                if credentials.get("_diagnostic_exact_branch"):
                    branch, files = client.resolve_branch(rid, client.default_branch)
                else:
                    branch, files = client.resolve_branch(rid)
            except ConnectorError as exc:
                if (
                    credentials.get("_diagnostic_exact_branch")
                    or exc.code != TransferErrorCode.SOURCE_NOT_FOUND
                ):
                    raise
                return ConnectionHealth(
                    status="connected",
                    message="Authenticated. Default dataset was not found.",
                    latency_ms=1,
                )
            api_version = client.dataset_files_api_version
            api_label = f" · Files API v{api_version}" if api_version is not None else ""
            message = f"Authenticated · branch {branch} · {len(files)} {'file' if len(files) == 1 else 'files'}{api_label}"
            return ConnectionHealth(status="connected", message=message, latency_ms=1)
        finally:
            client.close()

    def test_diagnostic_connection(self, credentials) -> ConnectionHealth:
        """Check one exact default dataset page for the administrator diagnostic run."""
        client = self._client(credentials)
        try:
            rid = client.default_rid.strip()
            if not rid:
                raise DiagnosticConnectorError(
                    TransferErrorCode.SOURCE_NOT_FOUND,
                    "The saved Foundry connection has no default dataset.",
                    diagnostic_code="default_dataset_not_configured",
                    retryable=False,
                )
            branch = client.default_branch
            payload = client.list_files(rid, branch)
            if (
                not isinstance(payload, dict)
                or "data" not in payload
                or not isinstance(payload["data"], list)
            ):
                raise ConnectorError(
                    TransferErrorCode.PROVIDER_UNAVAILABLE,
                    "Foundry returned an invalid file listing.",
                )
            files = payload["data"]
            api_version = client.dataset_files_api_version
            api_label = f" · Files API v{api_version}" if api_version is not None else ""
            return ConnectionHealth(
                status="connected",
                message=f"Authenticated · branch {branch} · {len(files)} {'file' if len(files) == 1 else 'files'}{api_label}",
                latency_ms=1,
            )
        finally:
            client.close()

    def list_namespaces(self, credentials) -> list[RemoteNamespace]:
        client = self._client(credentials)
        try:
            rid = client.default_rid
            if not rid:
                return []
            return [RemoteNamespace(name=rid, display_name=rid, kind="dataset")]
        finally:
            client.close()

    def list_objects(self, credentials, namespace: str, cursor: str | None = None) -> CatalogPage:
        client = self._client(credentials)
        try:
            branch = client.default_branch
            files = supported_files(client.list_all_files(namespace, branch))
            items = []
            for entry in files:
                path = str(entry.get("path") or "")
                locator: Locator
                if self.capabilities and self.capabilities.source:
                    locator = FoundryDatasetFilesLocator(
                        dataset_rid=namespace, branch=branch, file_paths=[path]
                    )
                else:
                    locator = FoundryUploadLocator(
                        dataset_rid=namespace, branch=branch, file_name=path.split("/")[-1]
                    )
                items.append(
                    RemoteObject(
                        name=path,
                        display_name=path,
                        locator=locator,
                        size_bytes=int(entry.get("sizeBytes") or 0) or None,
                        updated_at=str(entry.get("updatedTime") or ""),
                        format="parquet" if path.casefold().endswith(".parquet") else "csv",
                    )
                )
            return CatalogPage(items=tuple(items))
        finally:
            client.close()

    def inspect_object(self, credentials, locator: Locator) -> ObjectSchema:
        if not isinstance(locator, FoundryDatasetFilesLocator):
            return ObjectSchema(locator=locator, columns=(), estimated_rows=None)
        client = self._client(credentials)
        configured = configured_marker_values(self.settings.pipeline_sensitive_metadata_markers)
        spool_root = Path(self.settings.pipeline_spool_root or "/tmp")
        spool_root.mkdir(parents=True, exist_ok=True)
        try:
            branch, listed = client.resolve_branch(locator.dataset_rid, locator.branch)
            if credentials.get("_diagnostic_exact_branch") and branch != locator.branch:
                raise ConnectorError(
                    TransferErrorCode.SOURCE_NOT_FOUND,
                    "The approved diagnostic branch is unavailable.",
                )
            table_markers, column_markers = client.sensitivity_metadata(
                locator.dataset_rid, branch, configured
            )
            if table_markers:
                return ObjectSchema(
                    locator=locator,
                    columns=(),
                    estimated_rows=None,
                    sensitivity_markers=table_markers,
                    column_sensitivity_markers=tuple(sorted(column_markers.items())),
                )
            if not isinstance(locator.file_paths, list) or len(locator.file_paths) != 1:
                return ObjectSchema(
                    locator=locator,
                    columns=(),
                    estimated_rows=None,
                    sensitivity_markers=table_markers,
                    column_sensitivity_markers=tuple(sorted(column_markers.items())),
                )
            file_path = locator.file_paths[0]
            entry = next(
                (item for item in supported_files(listed) if item.get("path") == file_path),
                None,
            )
            if entry is None:
                raise ConnectorError(
                    TransferErrorCode.SOURCE_NOT_FOUND,
                    "A selected dataset file is no longer available.",
                    retryable=False,
                )
            size = int(entry.get("sizeBytes") or 0)
            if size > MAX_FOUNDRY_SCHEMA_PREVIEW_BYTES:
                return ObjectSchema(
                    locator=locator,
                    columns=(),
                    estimated_rows=None,
                    sensitivity_markers=table_markers,
                    column_sensitivity_markers=tuple(sorted(column_markers.items())),
                )
            with tempfile.TemporaryDirectory(prefix="foundry-schema-", dir=spool_root) as temp_dir:
                local_file = Path(temp_dir) / "source"
                try:
                    client.download_file(
                        locator.dataset_rid,
                        branch,
                        file_path,
                        local_file,
                        max_bytes=min(
                            MAX_FOUNDRY_SCHEMA_PREVIEW_BYTES,
                            int(
                                credentials.get(
                                    "_diagnostic_max_bytes", MAX_FOUNDRY_SCHEMA_PREVIEW_BYTES
                                )
                            ),
                        ),
                    )
                except ConnectorError as exc:
                    if exc.code == TransferErrorCode.SOURCE_LIMIT_EXCEEDED:
                        return ObjectSchema(
                            locator=locator,
                            columns=(),
                            estimated_rows=None,
                            sensitivity_markers=table_markers,
                            column_sensitivity_markers=tuple(sorted(column_markers.items())),
                        )
                    raise
                try:
                    profiles: tuple[CsvColumnProfile, ...] = ()
                    if file_path.casefold().endswith(".csv"):
                        scan, profiles = _csv_file_scan(local_file)
                    else:
                        scan = _source_file_scan(local_file, file_path)
                    schema = scan.collect_schema()
                except pl.exceptions.PolarsError as exc:
                    raise ConnectorError(
                        TransferErrorCode.UNSUPPORTED_TYPE,
                        "The selected Foundry file schema could not be read.",
                        retryable=False,
                    ) from exc
            return ObjectSchema(
                locator=locator,
                columns=tuple(
                    ColumnSchema(
                        name=name,
                        data_type=str(dtype),
                        nullable=True,
                        example=profiles[index].example if index < len(profiles) else "",
                        sensitivity_markers=column_markers.get(name, ()),
                    )
                    for index, (name, dtype) in enumerate(schema.items())
                ),
                estimated_rows=None,
                sensitivity_markers=table_markers,
                column_sensitivity_markers=tuple(sorted(column_markers.items())),
            )
        finally:
            client.close()

    def preflight_destination(
        self, credentials, locator: Locator, source_schema: ObjectSchema, write_policy: WritePolicy
    ) -> ObjectSchema | None:
        """Confirm the selected Foundry destination dataset and branch are available."""

        if not isinstance(locator, FoundryUploadLocator):
            raise ConnectorError(
                TransferErrorCode.DESTINATION_NOT_FOUND,
                "Foundry destination locator is invalid.",
                retryable=False,
            )
        client = self._client(credentials)
        try:
            client.resolve_branch(locator.dataset_rid, locator.branch)
        finally:
            client.close()
        return None

    def count_rows(self, credentials, locator: Locator) -> int | None:
        """Foundry file metadata does not provide a portable row-count API."""

        return None

    def extract(
        self, credentials, locator: Locator, *, batch_rows: int, batch_bytes: int
    ) -> Iterator[TransferBatch]:
        if not isinstance(locator, FoundryDatasetFilesLocator):
            raise ConnectorError(
                TransferErrorCode.SOURCE_NOT_FOUND, "Foundry source locator is invalid."
            )
        client = self._client(credentials)
        spool_root = Path(self.settings.pipeline_spool_root or "/tmp")
        spool_root.mkdir(parents=True, exist_ok=True)
        try:
            branch, listed = client.resolve_branch(locator.dataset_rid, locator.branch)
            if credentials.get("_diagnostic_exact_branch") and branch != locator.branch:
                raise ConnectorError(
                    TransferErrorCode.SOURCE_NOT_FOUND,
                    "The approved diagnostic branch is unavailable.",
                )
            available = {str(item.get("path") or ""): item for item in supported_files(listed)}
            if locator.file_paths == "all_supported":
                paths = list(available)
            else:
                paths = list(locator.file_paths)
                missing = [path for path in paths if path not in available]
                if missing:
                    raise ConnectorError(
                        TransferErrorCode.SOURCE_NOT_FOUND,
                        "A selected dataset file is no longer available.",
                    )
            if not paths:
                raise ConnectorError(
                    TransferErrorCode.SOURCE_NOT_FOUND, "The dataset has no CSV or Parquet files."
                )
            sequence = 1
            remaining = (
                int(credentials["_diagnostic_max_bytes"])
                if credentials.get("_diagnostic_max_bytes")
                else None
            )
            with tempfile.TemporaryDirectory(prefix="foundry-extract-", dir=spool_root) as temp_dir:
                extract_root = Path(temp_dir)
                for path in paths:
                    with tempfile.TemporaryDirectory(
                        prefix="source-", dir=extract_root
                    ) as source_dir:
                        dest = Path(source_dir) / "source"
                        client.download_file(
                            locator.dataset_rid,
                            branch,
                            path,
                            dest,
                            max_bytes=remaining,
                        )
                        if remaining is not None:
                            remaining -= dest.stat().st_size
                        scan = _source_file_scan(dest, path)
                        for frame in scan.collect_batches(
                            chunk_size=max(1, batch_rows), maintain_order=True
                        ):
                            if frame.height == 0:
                                continue
                            batches = tuple(
                                bounded_frame_batches(
                                    frame,
                                    batch_rows=batch_rows,
                                    batch_bytes=batch_bytes,
                                    sequence_start=sequence,
                                )
                            )
                            yield from batches
                            sequence += len(batches)
        finally:
            client.close()

    def matrix_file_identity(self, credentials, locator, *, max_bytes):
        """Hash only one approved committed file, subject to the approval byte limit."""
        if isinstance(locator, FoundryUploadLocator):
            dataset, branch, filename = locator.dataset_rid, locator.branch, locator.file_name
        elif (
            isinstance(locator, FoundryDatasetFilesLocator)
            and isinstance(locator.file_paths, list)
            and len(locator.file_paths) == 1
        ):
            dataset, branch, filename = locator.dataset_rid, locator.branch, locator.file_paths[0]
        else:
            raise ConnectorError(
                TransferErrorCode.PERMISSION_DENIED, "The diagnostic file selector is not exact."
            )
        client = self._client(credentials)
        try:
            with tempfile.TemporaryDirectory(
                prefix="dm-diag-file-", dir=self.settings.pipeline_spool_root or None
            ) as directory:
                dest = Path(directory) / "fixture"
                try:
                    client.download_file(dataset, branch, filename, dest, max_bytes=max_bytes)
                except ConnectorError as exc:
                    if exc.code == TransferErrorCode.SOURCE_NOT_FOUND:
                        return None
                    raise
                with dest.open("rb") as handle:
                    return "sha256:" + hashlib.file_digest(handle, "sha256").hexdigest()
        finally:
            client.close()

    def _require_matrix_file(self, credentials, locator, fence):
        current = self.matrix_file_identity(credentials, locator, max_bytes=fence.limits["bytes"])
        if current != fence.expected_identity:
            raise ConnectorError(
                TransferErrorCode.DESTINATION_CONFLICT,
                "The approved scratch file identity changed.",
            )
        if fence.sibling is None or not fence.sibling_identity:
            raise ConnectorError(
                TransferErrorCode.PERMISSION_DENIED, "The approved sibling evidence is unavailable."
            )
        sibling = FoundryDatasetFilesLocator.model_validate(fence.sibling)
        if (
            self.matrix_file_identity(credentials, sibling, max_bytes=fence.limits["bytes"])
            != fence.sibling_identity
        ):
            raise ConnectorError(
                TransferErrorCode.DESTINATION_CONFLICT, "The approved sibling file changed."
            )

    def prepare_matrix_destination(
        self, credentials, locator, schema, write_policy, *, run_id, fence
    ):
        self._require_matrix_file(credentials, locator, fence)
        session = self.prepare_destination(
            credentials, locator, schema, write_policy, run_id=run_id
        )
        self._matrix_fence = fence
        return session

    def prepare_destination(
        self,
        credentials,
        locator: Locator,
        schema: ObjectSchema,
        write_policy: WritePolicy,
        *,
        run_id: str,
    ) -> LoadSession:
        if not isinstance(locator, FoundryUploadLocator):
            raise ConnectorError(
                TransferErrorCode.DESTINATION_NOT_FOUND,
                "Foundry destination locator is invalid.",
                retryable=False,
            )
        self._matrix_fence = None
        self._load_credentials = dict(credentials)
        spool_root = Path(self.settings.pipeline_spool_root or "/tmp")
        spool_root.mkdir(parents=True, exist_ok=True)
        spool = spool_root / f"{run_id}.snappy.parquet"
        chunk_root = spool_root / f"{run_id}.chunks"
        chunk_root.mkdir(exist_ok=True)
        return LoadSession(
            locator=locator,
            write_policy=write_policy,
            staging_name=str(spool),
            columns=tuple(column.name for column in schema.columns),
            metadata={
                "chunk_root": str(chunk_root),
                "schema": json.dumps(
                    [
                        {"name": column.name, "data_type": column.data_type}
                        for column in schema.columns
                    ],
                    separators=(",", ":"),
                ),
            },
        )

    def write_batch(self, load_session: LoadSession, batch: TransferBatch) -> BatchWriteResult:
        path = Path(load_session.staging_name)
        frame: pl.DataFrame = batch.frame
        if path.exists():
            existing = pl.read_parquet(path)
            if set(existing.columns) != set(frame.columns):
                raise ConnectorError(
                    TransferErrorCode.SCHEMA_DRIFT,
                    "The source schema changed during extraction.",
                    retryable=False,
                )
            selected_frame = frame.select(existing.columns)
            decimal_profiles = _merge_decimal_value_profiles(
                _read_decimal_value_profiles(load_session.metadata),
                _decimal_value_profiles([existing, selected_frame]),
            )
            common_schema = _lossless_common_schema(
                [existing.schema, selected_frame.schema], decimal_profiles
            )
            if common_schema is None:
                raise ConnectorError(
                    TransferErrorCode.SCHEMA_DRIFT,
                    "Foundry batches have incompatible column types; no file was published.",
                    retryable=False,
                )
            try:
                frame = pl.concat(
                    [
                        existing.select(_schema_casts(common_schema)),
                        selected_frame.select(_schema_casts(common_schema)),
                    ],
                    how="vertical",
                )
            except pl.exceptions.PolarsError as exc:
                raise ConnectorError(
                    TransferErrorCode.SCHEMA_DRIFT,
                    "Foundry batches have incompatible column types; no file was published.",
                    retryable=False,
                ) from exc
            frame.write_parquet(path, compression="snappy")
            if path.stat().st_size > self.settings.pipeline_max_spool_bytes:
                raise ConnectorError(
                    TransferErrorCode.SPOOL_LIMIT_EXCEEDED,
                    "The destination staging data exceeds the configured spool size limit.",
                    retryable=False,
                )
            _store_decimal_value_profiles(load_session.metadata, decimal_profiles)
        else:
            chunk_root = Path(load_session.metadata["chunk_root"])
            chunk_root.mkdir(parents=True, exist_ok=True)
            load_session.metadata.setdefault("columns", json.dumps(frame.columns))
            chunk_path = chunk_root / f"{batch.sequence:08d}.parquet"
            frame.write_parquet(chunk_path, compression="snappy")
            spool_bytes = int(load_session.metadata.get("spool_bytes", "0"))
            spool_bytes += chunk_path.stat().st_size
            load_session.metadata["spool_bytes"] = str(spool_bytes)
            if spool_bytes > self.settings.pipeline_max_spool_bytes:
                chunk_path.unlink(missing_ok=True)
                raise ConnectorError(
                    TransferErrorCode.SPOOL_LIMIT_EXCEEDED,
                    "The destination staging data exceeds the configured spool size limit.",
                    retryable=False,
                )
            decimal_profiles = _merge_decimal_value_profiles(
                _read_decimal_value_profiles(load_session.metadata),
                _decimal_value_profiles([frame]),
            )
            _store_decimal_value_profiles(load_session.metadata, decimal_profiles)
        load_session.metadata["rows"] = str(
            int(load_session.metadata.get("rows", "0")) + batch.row_count
        )
        return BatchWriteResult(
            rows_acknowledged=batch.row_count, bytes_acknowledged=batch.byte_count
        )

    def finalize(self, load_session: LoadSession) -> DestinationManifest:
        path = Path(load_session.staging_name)
        chunk_root_value = load_session.metadata.get("chunk_root")
        chunk_root = Path(chunk_root_value) if chunk_root_value else None
        client = None
        try:
            if not path.exists() and chunk_root is not None and chunk_root.is_dir():
                chunks = sorted(chunk_root.glob("*.parquet"))
                if chunks:
                    scans = [pl.scan_parquet(chunk) for chunk in chunks]
                    common_schema = _lossless_common_schema(
                        [scan.collect_schema() for scan in scans],
                        _read_decimal_value_profiles(load_session.metadata),
                    )
                    if common_schema is None:
                        raise ConnectorError(
                            TransferErrorCode.SCHEMA_DRIFT,
                            "Foundry batches have incompatible column types; no file was published.",
                            retryable=False,
                        )
                    try:
                        pl.concat(
                            [scan.select(_schema_casts(common_schema)) for scan in scans],
                            how="vertical",
                        ).sink_parquet(path, compression="snappy")
                    except pl.exceptions.PolarsError as exc:
                        raise ConnectorError(
                            TransferErrorCode.SCHEMA_DRIFT,
                            "Foundry batches have incompatible column types; no file was published.",
                            retryable=False,
                        ) from exc
            if not path.exists():
                try:
                    stored_schema = json.loads(load_session.metadata.get("schema", "[]"))
                except (TypeError, ValueError):
                    stored_schema = []
                if stored_schema:
                    empty = pl.DataFrame(
                        schema={
                            str(column["name"]): _polars_dtype(str(column["data_type"]))
                            for column in stored_schema
                        }
                    )
                    empty.write_parquet(path, compression="snappy")
            if not path.exists():
                raise ConnectorError(
                    TransferErrorCode.PARTIAL_WRITE, "No Parquet spool was produced."
                )
            if path.stat().st_size > self.settings.pipeline_max_spool_bytes:
                raise ConnectorError(
                    TransferErrorCode.SPOOL_LIMIT_EXCEEDED,
                    "The destination staging data exceeds the configured spool size limit.",
                    retryable=False,
                )
            locator = load_session.locator
            if not isinstance(locator, FoundryUploadLocator):
                raise ConnectorError(
                    TransferErrorCode.DESTINATION_NOT_FOUND,
                    "Foundry destination locator is invalid.",
                )
            local_size = path.stat().st_size
            rows = int(load_session.metadata.get("rows", "0")) or int(pl.read_parquet(path).height)
            client = FoundryClient(getattr(self, "_load_credentials", {}), self.settings)
            fence = getattr(self, "_matrix_fence", None)
            matrix_identity = ""
            if fence is not None:
                if local_size > fence.limits["bytes"]:
                    raise ConnectorError(
                        TransferErrorCode.SOURCE_LIMIT_EXCEEDED,
                        "The diagnostic Parquet file exceeds its approved byte limit.",
                    )
                # Recheck exact target and sibling at the committed upload boundary.
                self._require_matrix_file(getattr(self, "_load_credentials", {}), locator, fence)
                fence.authorize()
                with path.open("rb") as handle:
                    matrix_identity = "sha256:" + hashlib.file_digest(handle, "sha256").hexdigest()
                payload = client.upload_file(
                    locator.dataset_rid,
                    locator.file_name,
                    path,
                    branch=locator.branch,
                    committed_only=True,
                )
            else:
                payload = client.upload_file(
                    locator.dataset_rid, locator.file_name, path, branch=locator.branch
                )
            try:
                size = int(payload.get("sizeBytes") or local_size)
            except (TypeError, ValueError):
                size = local_size
            return DestinationManifest(
                locator=locator,
                rows=rows,
                bytes=size,
                remote_id=str(payload.get("path") or payload.get("filePath") or locator.file_name),
                details={
                    "publication": str(payload.get("_publication") or locator.publication),
                    **({"matrix_target_identity": matrix_identity} if matrix_identity else {}),
                },
            )
        except ConnectorError as exc:
            if exc.code in {
                TransferErrorCode.CONNECTION_TIMEOUT,
                TransferErrorCode.PROVIDER_UNAVAILABLE,
            }:
                raise ConnectorError(
                    TransferErrorCode.PUBLISH_UNCERTAIN,
                    "The Foundry upload timed out before confirmation.",
                    retryable=False,
                ) from exc
            raise
        finally:
            if client is not None:
                client.close()
            self._load_credentials = {}
            self._cleanup_staging(path, chunk_root)

    def abort(self, load_session: LoadSession) -> AbortResult:
        path = Path(load_session.staging_name)
        chunk_root_value = load_session.metadata.get("chunk_root")
        self._cleanup_staging(path, Path(chunk_root_value) if chunk_root_value else None)
        return AbortResult.ROLLED_BACK

    @staticmethod
    def _cleanup_staging(path: Path, chunk_root: Path | None) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        if chunk_root is not None:
            shutil.rmtree(chunk_root, ignore_errors=True)
