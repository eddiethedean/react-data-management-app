"""Connector protocols, capabilities, and transfer value types."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from app.connectors.errors import ConnectorError, TransferErrorCode
from app.connectors.locators import Locator, WritePolicy
from app.domain.catalogs import (
    CatalogPage,
    ColumnSchema,
    ObjectSchema,
    ProvisionedDataset,
    RemoteNamespace,
    RemoteObject,
)
from app.domain.token_expiry import TokenExpiry

Credentials = Mapping[str, str]

__all__ = [
    "CatalogPage",
    "ColumnSchema",
    "ObjectSchema",
    "ProvisionedDataset",
    "RemoteNamespace",
    "RemoteObject",
]


@dataclass(frozen=True)
class ProviderCapabilities:
    provider: str
    label: str
    technology: str
    mark: str
    source: bool
    destination: bool
    object_model: str
    write_modes: tuple[str, ...]
    namespaces_label: str
    objects_label: str
    writer_enabled: bool = False
    writer_setting: str | None = None
    schema_inspection: bool = True
    exact_row_counts: bool = True
    verification_level: str = "exact"
    limitations: tuple[str, ...] = ()
    dataset_creation: bool = False


class AbortResult(StrEnum):
    ROLLED_BACK = "rolled_back"
    UNCERTAIN = "uncertain"


class RegisteredConnector(Protocol):
    """Minimal contract required for registry discovery and capability lookup."""

    capabilities: ProviderCapabilities


@dataclass(frozen=True)
class ConnectionHealth:
    status: str
    message: str
    latency_ms: int
    server_identity: str = ""
    runtime_status: str = ""
    token_expiry: TokenExpiry = field(default_factory=TokenExpiry)
    compute_kind: str = ""


@dataclass(frozen=True)
class TransferBatch:
    frame: Any
    row_count: int
    byte_count: int
    sequence: int


@dataclass(frozen=True)
class BatchWriteResult:
    rows_acknowledged: int
    bytes_acknowledged: int


@dataclass
class LoadSession:
    locator: Locator
    write_policy: WritePolicy
    staging_name: str = ""
    columns: tuple[str, ...] = ()
    metadata: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class DestinationManifest:
    locator: Locator
    rows: int
    bytes: int
    checksum: str = ""
    remote_id: str = ""
    details: Mapping[str, str] = field(default_factory=dict)


def bounded_frame_batches(
    frame: Any,
    *,
    batch_rows: int,
    batch_bytes: int,
    sequence_start: int = 1,
) -> Iterator[TransferBatch]:
    """Split a Polars frame so every emitted batch honors row and byte limits.

    Connectors may have to materialize a driver/file chunk before its size is
    known, but the shared transfer boundary never emits an oversized batch. A
    single row larger than the byte ceiling cannot be subdivided safely and is
    rejected explicitly.
    """

    start = 0
    sequence = sequence_start
    while start < frame.height:
        length = min(batch_rows, frame.height - start)
        candidate = frame.slice(start, length)
        size = int(candidate.estimated_size())
        while size > batch_bytes and length > 1:
            length = max(1, length // 2)
            candidate = frame.slice(start, length)
            size = int(candidate.estimated_size())
        if size > batch_bytes:
            raise ConnectorError(
                TransferErrorCode.SOURCE_LIMIT_EXCEEDED,
                "A single source row exceeds the configured batch-size limit.",
                retryable=False,
            )
        yield TransferBatch(
            frame=candidate,
            row_count=candidate.height,
            byte_count=size,
            sequence=sequence,
        )
        start += length
        sequence += 1


@runtime_checkable
class ConnectionTester(Protocol):
    capabilities: ProviderCapabilities

    def test_connection(self, credentials: Credentials) -> ConnectionHealth: ...


@runtime_checkable
class CatalogBrowser(Protocol):
    capabilities: ProviderCapabilities

    def list_namespaces(self, credentials: Credentials) -> list[RemoteNamespace]: ...

    def list_objects(
        self,
        credentials: Credentials,
        namespace: str,
        cursor: str | None = None,
    ) -> CatalogPage: ...


@runtime_checkable
class ObjectSchemaInspector(Protocol):
    capabilities: ProviderCapabilities

    def inspect_object(self, credentials: Credentials, locator: Locator) -> ObjectSchema: ...


@runtime_checkable
class RowCounter(Protocol):
    capabilities: ProviderCapabilities

    def count_rows(self, credentials: Credentials, locator: Locator) -> int | None: ...


@runtime_checkable
class CatalogReader(CatalogBrowser, ObjectSchemaInspector, RowCounter, Protocol):
    """Composite port for callers that need the complete catalog surface."""


@runtime_checkable
class SourceReader(ConnectionTester, ObjectSchemaInspector, Protocol):
    def extract(
        self,
        credentials: Credentials,
        locator: Locator,
        *,
        batch_rows: int,
        batch_bytes: int,
    ) -> Iterator[TransferBatch]: ...


@runtime_checkable
class DestinationWriter(ConnectionTester, Protocol):
    def prepare_destination(
        self,
        credentials: Credentials,
        locator: Locator,
        schema: ObjectSchema,
        write_policy: WritePolicy,
        *,
        run_id: str,
    ) -> LoadSession: ...

    def write_batch(self, load_session: LoadSession, batch: TransferBatch) -> BatchWriteResult: ...

    def finalize(self, load_session: LoadSession) -> DestinationManifest: ...

    def abort(self, load_session: LoadSession) -> AbortResult: ...


@runtime_checkable
class DiagnosticScratchCleaner(Protocol):
    """Identity-conditional cleanup for a provider-owned diagnostic target."""

    capabilities: ProviderCapabilities

    def identify_diagnostic_target(self, credentials: Credentials, locator: Locator) -> str | None:
        """Return a stable remote object identity, or None when the target is absent."""
        ...

    def delete_diagnostic_target(
        self,
        credentials: Credentials,
        locator: Locator,
        *,
        expected_identity: str,
    ) -> bool:
        """Delete only when the current remote object still has expected_identity."""
        ...


@runtime_checkable
class DestinationSchemaInspector(ObjectSchemaInspector, Protocol):
    """Optional destination schema metadata used for verification and upsert checks."""

    capabilities: ProviderCapabilities

    def inspect_object(self, credentials: Credentials, locator: Locator) -> ObjectSchema: ...


@runtime_checkable
class DestinationRowCounter(RowCounter, Protocol):
    """Optional destination row counts used for verification telemetry."""

    capabilities: ProviderCapabilities

    def count_rows(self, credentials: Credentials, locator: Locator) -> int | None: ...


@runtime_checkable
class DestinationInspector(DestinationSchemaInspector, DestinationRowCounter, Protocol):
    """Deprecated combined metadata port retained for import compatibility."""


@runtime_checkable
class DatasetProvisioner(Protocol):
    capabilities: ProviderCapabilities

    def create_dataset(
        self,
        credentials: Credentials,
        *,
        parent_folder_rid: str,
        name: str,
    ) -> ProvisionedDataset: ...


class Connector(Protocol):
    capabilities: ProviderCapabilities

    def test_connection(self, credentials: Credentials) -> ConnectionHealth: ...

    def list_namespaces(self, credentials: Credentials) -> list[RemoteNamespace]: ...

    def list_objects(
        self,
        credentials: Credentials,
        namespace: str,
        cursor: str | None = None,
    ) -> CatalogPage: ...

    def inspect_object(self, credentials: Credentials, locator: Locator) -> ObjectSchema: ...

    def count_rows(self, credentials: Credentials, locator: Locator) -> int | None: ...

    def extract(
        self,
        credentials: Credentials,
        locator: Locator,
        *,
        batch_rows: int,
        batch_bytes: int,
    ) -> Iterator[TransferBatch]: ...

    def prepare_destination(
        self,
        credentials: Credentials,
        locator: Locator,
        schema: ObjectSchema,
        write_policy: WritePolicy,
        *,
        run_id: str,
    ) -> LoadSession: ...

    def write_batch(self, load_session: LoadSession, batch: TransferBatch) -> BatchWriteResult: ...

    def finalize(self, load_session: LoadSession) -> DestinationManifest: ...

    def abort(self, load_session: LoadSession) -> None: ...


def map_http_status(status_code: int, *, for_destination: bool = False) -> TransferErrorCode:
    if status_code in {401}:
        return TransferErrorCode.AUTHENTICATION_FAILED
    if status_code in {403}:
        return TransferErrorCode.PERMISSION_DENIED
    if status_code == 404:
        return (
            TransferErrorCode.DESTINATION_NOT_FOUND
            if for_destination
            else TransferErrorCode.SOURCE_NOT_FOUND
        )
    if status_code == 409:
        return TransferErrorCode.DESTINATION_CONFLICT
    if status_code == 429:
        return TransferErrorCode.RATE_LIMITED
    if status_code >= 500:
        return TransferErrorCode.PROVIDER_UNAVAILABLE
    return TransferErrorCode.INTERNAL_ERROR


def fail(code: TransferErrorCode, summary: str, **kwargs: Any) -> ConnectorError:
    return ConnectorError(code=code, summary=summary, **kwargs)
