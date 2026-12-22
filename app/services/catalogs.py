"""Provider catalogs sourced from the connector registry."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, cast

from fastapi import Request
from sqlalchemy import delete, select
from sqlalchemy.orm import Session, selectinload

from app.application.ports import CatalogCache, CredentialResolver
from app.config import Settings, get_settings
from app.connectors.base import (
    CatalogBrowser,
    CatalogPage,
    CatalogReader,
    ColumnSchema,
    ObjectSchema,
    ObjectSchemaInspector,
    ProviderCapabilities,
    RemoteNamespace,
    RemoteObject,
    RowCounter,
)
from app.connectors.decimal_validation import validate_decimal_destination_schema
from app.connectors.errors import ConnectorError, TransferErrorCode
from app.connectors.locators import (
    CsvUploadLocator,
    DatabricksTableLocator,
    FoundryDatasetFilesLocator,
    parse_locator,
    validate_locator,
)
from app.connectors.registry import (
    capabilities_for,
    catalog_browser_for,
    connection_tester_for,
    listed_capabilities,
    load_builtin_connectors,
    object_schema_inspector_for,
    row_counter_for,
    source_reader_for,
)
from app.db_compat import insert_for
from app.domain.locators import Locator, PostgresTableLocator, PostgresUpsertPolicy, WritePolicy
from app.domain.pipelines.guardrails import SsnScan
from app.models import (
    FoundryDataset,
    PipelineCatalogCache,
    PipelineUpload,
    User,
    UserSecret,
    new_id,
    utcnow,
)
from app.services.diagnostic_guards import (
    DiagnosticAdministratorUnavailable,
    DiagnosticCredentialsStale,
)
from app.services.guardrail_schema import guardrail_review_hmac_key

CREATE_TABLE_VALUE = "__new__"
NEW_TABLE_VALUE_PREFIX = f"{CREATE_TABLE_VALUE}:"
SensitivityMetadataInspector = Callable[
    [dict[str, str], Locator], tuple[tuple[str, ...], dict[str, tuple[str, ...]]]
]


@dataclass(frozen=True)
class ProviderCatalog:
    name: str
    label: str
    technology: str
    mark: str
    region: str
    namespaces_label: str
    objects_label: str
    source: bool
    destination: bool
    write_modes: tuple[str, ...]
    supports_runtime_wake: bool = False
    schema_inspection: bool = True
    exact_row_counts: bool = True
    verification_level: str = "exact"
    limitations: tuple[str, ...] = ()
    dataset_creation: bool = False


class UserCatalog:
    """Request-scoped, owner-authorized access to connector catalog metadata."""

    def __init__(
        self,
        db: Session,
        settings: Settings,
        user: User,
        *,
        request: Request | None = None,
        connector_resolver: Callable[[str], CatalogReader] | None = None,
        browser_resolver: Callable[[str], CatalogBrowser] | None = None,
        schema_resolver: Callable[[str], ObjectSchemaInspector] | None = None,
        row_counter_resolver: Callable[[str], RowCounter] | None = None,
        cache: CatalogCache | None = None,
        credential_resolver: CredentialResolver | None = None,
        cache_enabled: bool = True,
        allow_compute_start: bool = True,
        require_administrator: bool = False,
        expected_credential_identity: tuple[str, datetime] | None = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.user = user
        self.request = request
        # Resolve module-level defaults at construction time so tests and
        # application composition can replace each narrow connector authority.
        # connector_resolver remains as a compatibility adapter for callers
        # that still provide the legacy composite catalog port.
        legacy_resolver = connector_resolver
        self.browser_resolver = browser_resolver or legacy_resolver or catalog_browser_for
        self.schema_resolver = schema_resolver or legacy_resolver or object_schema_inspector_for
        self.row_counter_resolver = row_counter_resolver or legacy_resolver or row_counter_for
        self.cache = cache
        self.credential_resolver = credential_resolver
        self.cache_enabled = cache_enabled
        self.allow_compute_start = allow_compute_start
        self.require_administrator = require_administrator
        self.expected_credential_identity = expected_credential_identity
        self._credentials: dict[str, dict[str, str]] = {}

    def list_namespaces(self, provider: str) -> list[RemoteNamespace]:
        cached = self._read_cache(provider, "")
        if cached is not None:
            items = [RemoteNamespace(**item) for item in cached.get("items", [])]
        else:
            credentials = self._credentials_for(provider)
            self._check_diagnostic_authorization(credentials)
            items = self.browser_resolver(provider).list_namespaces(credentials)
            self._write_cache(
                provider,
                "",
                {"items": [vars(item) for item in items]},
            )
        if provider.casefold() not in {"mss", "mcscop"}:
            return items
        provisioned = self.db.scalars(
            select(FoundryDataset)
            .where(
                FoundryDataset.user_id == self.user.id,
                FoundryDataset.provider == provider.casefold(),
            )
            .order_by(FoundryDataset.created_at.desc())
        ).all()
        known = {item.name for item in items}
        return [
            *(
                RemoteNamespace(
                    name=item.dataset_rid,
                    display_name=f"{item.name} · {item.dataset_rid}",
                    kind="dataset",
                )
                for item in provisioned
                if item.dataset_rid not in known
            ),
            *items,
        ]

    def list_objects(
        self,
        provider: str,
        namespace: str,
        *,
        diagnostic_probe: bool = False,
    ) -> CatalogPage:
        cached = self._read_cache(provider, namespace)
        if cached is not None:
            return CatalogPage(
                items=tuple(self._remote_object(item) for item in cached.get("items", [])),
                cursor=cached.get("cursor"),
            )
        credentials = self._credentials_for(provider)
        if provider.casefold() in {"mss", "mcscop"}:
            credentials = {
                **credentials,
                "branch": self.branch_for_namespace(provider, namespace),
            }
        browser = self.browser_resolver(provider)
        self._check_diagnostic_authorization(credentials)
        page = browser.list_objects(credentials, namespace)
        if provider.casefold() == "databricks" and not diagnostic_probe:
            items = list(page.items)
            cursor = page.cursor
            while cursor is not None:
                page = browser.list_objects(credentials, namespace, cursor)
                items.extend(page.items)
                cursor = page.cursor
                if len(items) > 10_000:
                    raise ConnectorError(
                        TransferErrorCode.SOURCE_LIMIT_EXCEEDED,
                        "This workspace has too many visible tables for one catalog request.",
                        retryable=False,
                    )
            page = CatalogPage(items=tuple(items), cursor=None)
        self._write_cache(
            provider,
            namespace,
            {
                "items": [self._serialize_remote_object(item) for item in page.items],
                "cursor": page.cursor,
            },
        )
        return page

    @staticmethod
    def _check_diagnostic_authorization(credentials: Mapping[str, Any]) -> None:
        authorization_check = credentials.get("_authorization_check")
        if callable(authorization_check):
            authorization_check()

    def inspect_object(self, provider: str, locator: Locator):
        locator = validate_locator(locator)
        inspector = self.schema_resolver(provider)
        if not inspector.capabilities.schema_inspection:
            raise ConnectorError(
                code=TransferErrorCode.INTERNAL_ERROR,
                summary="The selected provider does not support schema inspection.",
                retryable=False,
            )
        refresh_sensitivity: SensitivityMetadataInspector | None = None
        if provider.casefold() in {"mss", "mcscop"}:
            refresh_sensitivity = cast(
                SensitivityMetadataInspector | None,
                getattr(inspector, "inspect_sensitivity_metadata", None),
            )
            if not callable(refresh_sensitivity):
                raise self._missing_foundry_metadata_refresh()
        cache_namespace = ""
        if (
            provider.casefold() in {"mss", "mcscop"}
            and isinstance(locator, FoundryDatasetFilesLocator)
            and isinstance(locator.file_paths, list)
            and len(locator.file_paths) == 1
        ):
            locator_digest = hashlib.sha256(locator.model_dump_json().encode()).hexdigest()
            cache_namespace = f"schema:{locator_digest}"
            cached = self._read_cache(provider, cache_namespace)
            if cached is not None and isinstance(cached.get("columns"), list):
                try:
                    cached_columns = tuple(
                        ColumnSchema(
                            **{
                                **item,
                                "example": "",
                                "sensitivity_markers": tuple(item.get("sensitivity_markers") or ()),
                            }
                        )
                        for item in cached["columns"]
                    )
                    cached_schema = ObjectSchema(
                        locator=locator,
                        columns=cached_columns,
                        sensitivity_markers=tuple(cached.get("sensitivity_markers") or ()),
                        column_sensitivity_markers=tuple(
                            (str(name), tuple(markers or ()))
                            for name, markers in (
                                cached.get("column_sensitivity_markers") or {}
                            ).items()
                        ),
                    )
                    assert refresh_sensitivity is not None
                    table_markers, column_markers = refresh_sensitivity(
                        self._credentials_for(provider), locator
                    )
                    cached_schema = ObjectSchema(
                        locator=locator,
                        columns=(
                            ()
                            if table_markers
                            else tuple(
                                ColumnSchema(
                                    name=column.name,
                                    data_type=column.data_type,
                                    nullable=column.nullable,
                                    example="",
                                    sensitivity_markers=column_markers.get(column.name, ()),
                                )
                                for column in cached_schema.columns
                            )
                        ),
                        sensitivity_markers=tuple(table_markers),
                        column_sensitivity_markers=tuple(sorted(column_markers.items())),
                    )
                    # Scrub examples from schema cache rows written by earlier
                    # versions before they can be reused by a later request.
                    self._write_cache(
                        provider,
                        cache_namespace,
                        {
                            "columns": [vars(column) for column in cached_schema.columns],
                            "sensitivity_markers": list(cached_schema.sensitivity_markers),
                            "column_sensitivity_markers": {
                                name: list(markers)
                                for name, markers in cached_schema.column_sensitivity_markers
                            },
                        },
                        preserve_expiry=True,
                    )
                    return cached_schema
                except (TypeError, ValueError):
                    pass
        credentials = self._credentials_for(provider)
        if provider.casefold() == "databricks" and isinstance(locator, DatabricksTableLocator):
            locator = locator.model_copy(
                update={"connection_generation": credentials.get("connection_generation", "")}
            )
        inspected = inspector.inspect_object(credentials, locator)
        if provider.casefold() == "databricks" and isinstance(
            inspected.locator, DatabricksTableLocator
        ):
            inspected = replace(
                inspected,
                locator=inspected.locator.model_copy(
                    update={
                        "connection_generation": credentials.get("connection_generation", ""),
                        "schema_fingerprint": inspected.schema_fingerprint,
                        "sensitivity_fingerprint": inspected.sensitivity_fingerprint,
                    }
                ),
            )
        if cache_namespace:
            self._write_cache(
                provider,
                cache_namespace,
                {
                    "columns": [{**vars(column), "example": ""} for column in inspected.columns],
                    "sensitivity_markers": list(inspected.sensitivity_markers),
                    "column_sensitivity_markers": {
                        name: list(markers)
                        for name, markers in inspected.column_sensitivity_markers
                    },
                },
            )
        return inspected

    def scan_sensitive_content(
        self,
        provider: str,
        locator: Locator,
        *,
        source_upload_id: str = "",
    ) -> list[dict[str, object]]:
        """Scan a complete source through bounded batches; return counts and review keys only."""

        locator = validate_locator(locator)
        provider_id = provider.casefold()
        ignored_sensitive_columns: set[str] = set()
        if provider_id == "csv":
            if not isinstance(locator, CsvUploadLocator):
                raise ConnectorError(
                    TransferErrorCode.SOURCE_NOT_FOUND,
                    "The CSV source selection is no longer available.",
                    retryable=False,
                )
            upload = self.db.get(PipelineUpload, source_upload_id or locator.upload_id)
            if (
                upload is None
                or upload.user_id != self.user.id
                or upload.checksum_sha256 != locator.checksum_sha256
            ):
                raise ConnectorError(
                    TransferErrorCode.SOURCE_NOT_FOUND,
                    "The CSV source selection is no longer available.",
                    retryable=False,
                )
            from app.services.csv_uploads import inspection_from_upload

            inspection = inspection_from_upload(upload)
            content = upload.content
            credentials = {
                "content": content.decode("utf-8") if isinstance(content, bytes) else "",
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
        else:
            credentials = self._credentials_for(provider_id)
            if provider_id in {"mss", "mcscop"}:
                inspector = self.schema_resolver(provider_id)
                inspect_sensitivity = cast(
                    SensitivityMetadataInspector | None,
                    getattr(inspector, "inspect_sensitivity_metadata", None),
                )
                if not callable(inspect_sensitivity):
                    raise self._missing_foundry_metadata_refresh()
                table_markers, column_markers = inspect_sensitivity(credentials, locator)
                if table_markers:
                    raise ConnectorError(
                        TransferErrorCode.SENSITIVE_DATA_GUARDRAIL_BLOCKED,
                        "A table-level Foundry sensitivity marking blocks content scanning.",
                        retryable=False,
                    )
                ignored_sensitive_columns = set(column_markers)
            elif provider_id == "databricks":
                inspected = self.inspect_object(provider_id, locator)
                if inspected.metadata_coverage != "verified":
                    raise ConnectorError(
                        TransferErrorCode.METADATA_INCOMPLETE,
                        "Databricks sensitivity metadata coverage could not be verified.",
                        retryable=False,
                    )
                if inspected.sensitivity_markers:
                    raise ConnectorError(
                        TransferErrorCode.SENSITIVE_DATA_GUARDRAIL_BLOCKED,
                        "A table-level Databricks sensitivity marking blocks content scanning.",
                        retryable=False,
                    )
                ignored_sensitive_columns = {
                    column.name for column in inspected.columns if column.sensitivity_markers
                }
                locator = inspected.locator

        source = source_reader_for(provider_id)
        scan = SsnScan(
            guardrail_review_hmac_key(self.settings, self.user.id),
            ignored_columns=ignored_sensitive_columns,
        )
        total_bytes = 0
        started = time.monotonic()
        iterator = source.extract(
            credentials,
            locator,
            batch_rows=self.settings.pipeline_batch_rows,
            batch_bytes=self.settings.pipeline_batch_target_bytes,
        )
        try:
            for batch in iterator:
                total_bytes += int(batch.byte_count)
                if total_bytes > self.settings.pipeline_max_source_bytes:
                    raise ConnectorError(
                        TransferErrorCode.SOURCE_LIMIT_EXCEEDED,
                        "The source exceeded the configured scan limit.",
                        retryable=False,
                    )
                if time.monotonic() - started > self.settings.pipeline_max_run_seconds:
                    raise ConnectorError(
                        TransferErrorCode.RUN_TIMEOUT,
                        "The sensitive-data scan exceeded its time limit.",
                        retryable=False,
                    )
                scan.add(batch.frame)
        finally:
            close = getattr(iterator, "close", None)
            if close is not None:
                close()
        return scan.findings()

    @staticmethod
    def _missing_foundry_metadata_refresh() -> ConnectorError:
        return ConnectorError(
            TransferErrorCode.SENSITIVE_DATA_GUARDRAIL_BLOCKED,
            "Foundry sensitivity metadata could not be verified for this source.",
            retryable=False,
        )

    def inspect_object_fresh(self, provider: str, locator: Locator) -> ObjectSchema:
        """Inspect live provider metadata without using the catalog cache."""

        locator = validate_locator(locator)
        inspector = self.schema_resolver(provider)
        if not inspector.capabilities.schema_inspection:
            raise ConnectorError(
                code=TransferErrorCode.INTERNAL_ERROR,
                summary="The selected provider does not support schema inspection.",
                retryable=False,
            )
        return inspector.inspect_object(self._credentials_for(provider), locator)

    def preflight_source(self, provider: str, locator: Locator) -> ObjectSchema:
        """Run connector-specific source permission checks, then read live metadata."""

        locator = validate_locator(locator)
        inspector = self.schema_resolver(provider)
        preflight = getattr(inspector, "preflight_source", None)
        if callable(preflight):
            schema = preflight(self._credentials_for(provider), locator)
            if not isinstance(schema, ObjectSchema):
                raise ConnectorError(
                    TransferErrorCode.SCHEMA_DRIFT,
                    "The source connector returned invalid schema metadata.",
                    retryable=False,
                )
            return schema
        return self.inspect_object_fresh(provider, locator)

    def preflight_destination(
        self,
        provider: str,
        locator: Locator,
        source_schema: ObjectSchema,
        write_policy: WritePolicy,
    ) -> ObjectSchema | None:
        """Run a connector-owned, read-only readiness check when available."""

        locator = validate_locator(locator)
        connector = self.schema_resolver(provider)
        preflight = getattr(connector, "preflight_destination", None)
        if callable(preflight):
            result = preflight(
                self._credentials_for(provider), locator, source_schema, write_policy
            )
            if result is not None and not isinstance(result, ObjectSchema):
                raise ConnectorError(
                    TransferErrorCode.SCHEMA_DRIFT,
                    "The destination connector returned invalid schema metadata.",
                    retryable=False,
                )
            return result
        if isinstance(locator, PostgresTableLocator):
            try:
                destination_schema = self.inspect_object(provider, locator)
                validate_decimal_destination_schema(
                    source_schema.columns, destination_schema.columns
                )
                return destination_schema
            except ConnectorError as exc:
                if exc.code == TransferErrorCode.SOURCE_NOT_FOUND and not isinstance(
                    write_policy, PostgresUpsertPolicy
                ):
                    if getattr(write_policy, "allow_create", None) is False:
                        raise ConnectorError(
                            TransferErrorCode.DESTINATION_NOT_FOUND,
                            "The selected PostgreSQL destination table no longer exists.",
                            retryable=False,
                        ) from exc
                    return None
                raise
        return None

    def count_rows(self, provider: str, locator: Locator) -> int | None:
        locator = validate_locator(locator)
        counter = self.row_counter_resolver(provider)
        if not counter.capabilities.exact_row_counts:
            raise ConnectorError(
                code=TransferErrorCode.INTERNAL_ERROR,
                summary="The selected provider does not support exact row counts.",
                retryable=False,
            )
        return counter.count_rows(self._credentials_for(provider), locator)

    def default_branch(self, provider: str) -> str:
        """Return the branch bound to this user's validated Foundry connection."""

        if provider.casefold() in {"mss", "mcscop"}:
            return self._credentials_for(provider).get("branch", "") or "master"
        return ""

    def databricks_locator(self, namespace: str, table: str, *, inspect: bool = True):
        """Build an owner-bound table locator and capture its stable provider ID."""

        try:
            identity = json.loads(namespace)
        except (TypeError, ValueError):
            identity = None
        if (
            not isinstance(identity, list)
            or len(identity) != 3
            or not all(isinstance(item, str) and item for item in identity)
        ):
            raise ConnectorError(
                TransferErrorCode.SCHEMA_DRIFT,
                "Select a current Databricks catalog and schema.",
                retryable=False,
            )
        from app.domain.locators import DatabricksTableLocator, databricks_workspace_id

        credentials = self._credentials_for("databricks")
        workspace_id = databricks_workspace_id(credentials["workspace_url"])
        if identity[0] != workspace_id:
            raise ConnectorError(
                TransferErrorCode.SCHEMA_DRIFT,
                "This Databricks schema belongs to a different workspace; select it again.",
                retryable=False,
            )
        locator = DatabricksTableLocator(
            workspace_id=workspace_id,
            catalog=identity[1],
            schema=identity[2],
            table=table,
            connection_generation=credentials.get("connection_generation", ""),
        )
        if not inspect:
            return locator
        inspected = self.inspect_object("databricks", locator)
        if not isinstance(inspected.locator, DatabricksTableLocator):
            raise ConnectorError(
                TransferErrorCode.SCHEMA_DRIFT,
                "Databricks returned an invalid table identity.",
                retryable=False,
            )
        return inspected.locator

    def branch_for_namespace(self, provider: str, namespace: str) -> str:
        """Resolve the branch for a saved or newly provisioned destination dataset."""

        provider_id = provider.casefold()
        if provider_id not in {"mss", "mcscop"}:
            return ""
        provisioned = self.db.scalar(
            select(FoundryDataset).where(
                FoundryDataset.user_id == self.user.id,
                FoundryDataset.provider == provider_id,
                FoundryDataset.dataset_rid == namespace,
            )
        )
        if provisioned is not None:
            return provisioned.branch
        return self.default_branch(provider_id)

    def _credentials_for(self, provider: str) -> dict[str, str]:
        provider_id = provider.casefold()
        if provider_id not in self._credentials:
            # Demo adapters still receive the saved bundle. They use its
            # endpoint/database as an isolation key and its Foundry branch when
            # producing locators, but never perform network I/O.
            if self.credential_resolver is None:
                from app.infrastructure.security.credentials import SqlAlchemyCredentialResolver

                self.credential_resolver = SqlAlchemyCredentialResolver(
                    self.db, self.settings, self.user, self.request
                )
            credentials = self.credential_resolver(
                user_id=self.user.id,
                provider=provider_id,
                purpose="catalog",
            )
            actual_identity: tuple[str, datetime] | None = None
            if self.expected_credential_identity is not None or provider_id == "databricks":
                stored_identity = self.db.execute(
                    select(UserSecret.id, UserSecret.updated_at).where(
                        UserSecret.user_id == self.user.id,
                        UserSecret.provider == provider_id,
                    )
                ).one_or_none()
                if stored_identity is not None:
                    actual_identity = (stored_identity.id, stored_identity.updated_at)
                if stored_identity is None:
                    if self.expected_credential_identity is not None:
                        raise DiagnosticCredentialsStale()
                    if provider_id == "databricks":
                        raise ConnectorError(
                            TransferErrorCode.CREDENTIALS_MISSING,
                            "The Databricks connection is no longer available.",
                            retryable=False,
                        )
                if (
                    self.expected_credential_identity is not None
                    and actual_identity != self.expected_credential_identity
                ):
                    raise DiagnosticCredentialsStale()
                if provider_id == "databricks" and actual_identity is not None:
                    # The resolver returns the generation decrypted with the bundle.
                    # Never relabel an older token with a subsequently saved revision.
                    if credentials.get("connection_generation") != actual_identity[1].isoformat(
                        timespec="microseconds"
                    ):
                        raise DiagnosticCredentialsStale()

            if self.expected_credential_identity is not None or provider_id == "databricks":
                pinned_identity = self.expected_credential_identity or actual_identity
                assert pinned_identity is not None

                def require_current_identity() -> None:
                    if self.require_administrator:
                        current_user = self.db.scalar(
                            select(User)
                            .options(selectinload(User.roles))
                            .where(User.id == self.user.id)
                            .execution_options(populate_existing=True)
                        )
                        if (
                            current_user is None
                            or not current_user.is_active
                            or "administrator" not in current_user.role_names
                        ):
                            raise DiagnosticAdministratorUnavailable()
                    current_identity = self.db.execute(
                        select(UserSecret.id, UserSecret.updated_at).where(
                            UserSecret.user_id == self.user.id,
                            UserSecret.provider == provider_id,
                        )
                    ).one_or_none()
                    if (
                        current_identity is None
                        or (current_identity.id, current_identity.updated_at) != pinned_identity
                    ):
                        raise DiagnosticCredentialsStale()

                cast(dict[str, Any], credentials)["_authorization_check"] = require_current_identity

            if provider_id == "databricks":
                if not self.allow_compute_start:
                    credentials["startup_policy"] = "manual"
                if credentials.get("startup_policy") == "allow_start":

                    def request_databricks_start(observed_state: str) -> dict[str, str]:
                        from app.services.databricks_compute import request_compute_start

                        return request_compute_start(
                            self.db,
                            settings=self.settings,
                            user=self.user,
                            credentials=credentials,
                            connector_resolver=connection_tester_for,
                            observed_state=observed_state,
                            require_opt_in=True,
                        )

                    cast(dict[str, Any], credentials)["_startup_request"] = request_databricks_start
            self._credentials[provider_id] = credentials
        return self._credentials[provider_id]

    def _read_cache(self, provider: str, namespace: str) -> dict[str, Any] | None:
        if not self.cache_enabled:
            return None
        if self.cache is not None:
            return self.cache.get(provider, namespace)
        now = utcnow()
        row = self.db.scalar(
            select(PipelineCatalogCache).where(
                PipelineCatalogCache.user_id == self.user.id,
                PipelineCatalogCache.provider == provider.casefold(),
                PipelineCatalogCache.namespace == namespace,
                PipelineCatalogCache.expires_at > now,
            )
        )
        if row is None:
            return None
        try:
            payload = json.loads(row.payload_json)
        except (TypeError, ValueError):
            return None
        return payload if isinstance(payload, dict) else None

    def _write_cache(
        self,
        provider: str,
        namespace: str,
        payload: dict[str, Any],
        *,
        preserve_expiry: bool = False,
    ) -> None:
        if not self.cache_enabled:
            return
        if self.cache is not None:
            self.cache.put(provider, namespace, payload, preserve_expiry=preserve_expiry)
            return
        provider_id = provider.casefold()
        now = utcnow()
        cached_row = None
        if preserve_expiry:
            cached_row = self.db.scalar(
                select(PipelineCatalogCache).where(
                    PipelineCatalogCache.user_id == self.user.id,
                    PipelineCatalogCache.provider == provider_id,
                    PipelineCatalogCache.namespace == namespace,
                )
            )
        fetched_at = cached_row.fetched_at if cached_row is not None else now
        expires_at = (
            cached_row.expires_at
            if cached_row is not None
            else now + timedelta(seconds=self.settings.pipeline_catalog_ttl_seconds)
        )
        values = {
            "id": new_id(),
            "user_id": self.user.id,
            "provider": provider_id,
            "namespace": namespace,
            "payload_json": json.dumps(payload, separators=(",", ":")),
            "fetched_at": fetched_at,
            "expires_at": expires_at,
        }
        if not isinstance(self.db.get_bind().dialect.name, str):
            # Lightweight test doubles have no SQL dialect and cannot build a native upsert.
            row = self.db.scalar(
                select(PipelineCatalogCache).where(
                    PipelineCatalogCache.user_id == self.user.id,
                    PipelineCatalogCache.provider == provider_id,
                    PipelineCatalogCache.namespace == namespace,
                )
            )
            if row is None:
                row = PipelineCatalogCache(**values)
                self.db.add(row)
            else:
                row.payload_json = values["payload_json"]
                row.fetched_at = now
                row.expires_at = values["expires_at"]
            self.db.commit()
            return
        statement = insert_for(self.db, PipelineCatalogCache).values(**values)
        self.db.execute(
            statement.on_conflict_do_update(
                index_elements=[
                    PipelineCatalogCache.user_id,
                    PipelineCatalogCache.provider,
                    PipelineCatalogCache.namespace,
                ],
                set_={
                    "payload_json": values["payload_json"],
                    "fetched_at": now,
                    "expires_at": values["expires_at"],
                },
            )
        )
        self.db.commit()

    @staticmethod
    def _serialize_remote_object(item: RemoteObject) -> dict[str, Any]:
        return {
            "name": item.name,
            "display_name": item.display_name,
            "locator": item.locator.model_dump(by_alias=True),
            "estimated_rows": item.estimated_rows,
            "size_bytes": item.size_bytes,
            "updated_at": item.updated_at,
            "format": item.format,
        }

    @staticmethod
    def _remote_object(payload: dict[str, Any]) -> RemoteObject:
        return RemoteObject(
            name=str(payload.get("name") or ""),
            display_name=str(payload.get("display_name") or payload.get("name") or ""),
            locator=parse_locator(payload.get("locator")),
            estimated_rows=payload.get("estimated_rows"),
            size_bytes=payload.get("size_bytes"),
            updated_at=str(payload.get("updated_at") or ""),
            format=str(payload.get("format") or ""),
        )


def clear_demo_catalog_cache(db: Session) -> int:
    """Discard cached remote state when the process-local emulator restarts."""

    result = db.execute(delete(PipelineCatalogCache))
    db.commit()
    return max(0, int(getattr(result, "rowcount", 0) or 0))


def invalidate_published_foundry_file_cache(
    db: Session,
    *,
    user_id: str,
    provider: str,
    dataset_rid: str,
    branch: str,
    file_name: str,
) -> None:
    """Refresh a published file and its dataset listing in the next editor view."""

    locator = FoundryDatasetFilesLocator(
        dataset_rid=dataset_rid, branch=branch, file_paths=[file_name]
    )
    schema_key = f"schema:{hashlib.sha256(locator.model_dump_json().encode()).hexdigest()}"
    db.execute(
        delete(PipelineCatalogCache).where(
            PipelineCatalogCache.user_id == user_id,
            PipelineCatalogCache.provider == provider.casefold(),
            PipelineCatalogCache.namespace.in_((dataset_rid, schema_key)),
        )
    )
    db.commit()


def invalidate_published_databricks_table_cache(
    db: Session, *, user_id: str, locator: DatabricksTableLocator
) -> None:
    """Refresh the owner's table listing after a confirmed Delta publication."""

    namespace = json.dumps(
        [locator.workspace_id, locator.catalog, locator.schema_name],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    db.execute(
        delete(PipelineCatalogCache).where(
            PipelineCatalogCache.user_id == user_id,
            PipelineCatalogCache.provider == "databricks",
            PipelineCatalogCache.namespace == namespace,
        )
    )
    db.commit()


def _ensure_registry() -> None:
    from app.connectors.registry import listed_capabilities as listed

    if listed():
        return
    load_builtin_connectors(demo=get_settings().is_demo_mode)


def provider_catalog(capabilities: ProviderCapabilities) -> ProviderCatalog:
    return ProviderCatalog(
        name=capabilities.provider,
        label=capabilities.label,
        technology=capabilities.technology,
        mark=capabilities.mark,
        region="",
        namespaces_label=capabilities.namespaces_label,
        objects_label=capabilities.objects_label,
        source=capabilities.source,
        destination=capabilities.destination,
        write_modes=capabilities.write_modes,
        schema_inspection=capabilities.schema_inspection,
        exact_row_counts=capabilities.exact_row_counts,
        verification_level=capabilities.verification_level,
        limitations=capabilities.limitations,
        dataset_creation=capabilities.dataset_creation,
    )


def all_provider_catalogs() -> tuple[ProviderCatalog, ...]:
    _ensure_registry()
    return tuple(provider_catalog(item) for item in listed_capabilities() if item.provider != "csv")


CSV_SOURCE_CATALOG = ProviderCatalog(
    name="csv",
    label="CSV file",
    technology="Delimited file",
    mark="CSV",
    region="Browser upload",
    namespaces_label="Upload",
    objects_label="File",
    source=True,
    destination=False,
    write_modes=(),
    schema_inspection=True,
    exact_row_counts=False,
    verification_level="local_manifest",
    limitations=("Scan the upload to inspect schema and exact row counts.",),
)


def require_catalog_provider(provider: str) -> ProviderCatalog:
    if provider.casefold() == "csv":
        return CSV_SOURCE_CATALOG
    _ensure_registry()
    try:
        return provider_catalog(capabilities_for(provider))
    except Exception as exc:
        raise ValueError("Select a supported source and destination.") from exc
