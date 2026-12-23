"""Operator-owned scratch approvals and immutable diagnostic preview bindings.

This module deliberately does not launch writes. LD-5 consumes the persisted
preview and must revalidate its bindings immediately before dispatch.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Callable
from datetime import timedelta
from typing import Literal, cast
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_serializer,
    model_validator,
)
from sqlalchemy.orm import Session

from app.config import Settings
from app.connectors.locators import parse_locator
from app.domain.locators import (
    DatabricksTableLocator,
    FoundryDatasetFilesLocator,
    FoundryUploadLocator,
    PostgresTableLocator,
    databricks_workspace_id,
)
from app.models import LiveDiagnosticPreview
from app.services.diagnostic_guards import (
    DiagnosticCleanupUnavailable,
    SmokeSettlementLeaseLost,
    diagnostic_cleanup_lock,
)


def _now():
    from app.models import utcnow

    return utcnow()


class MatrixApproval(BaseModel):
    """Explicit LD-6 extensions; absent on existing smoke/source grants."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    source_only: bool = False
    source_fixture: dict[str, object] | None = None
    sibling: dict[str, object] | None = None
    staging_schema: str = Field(default="", max_length=520)
    allow_recreate: bool = False
    parent_folder: str = Field(default="", max_length=256)


class ScratchApproval(BaseModel):
    """One exact operator-approved provider endpoint and scratch namespace."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    approval_id: str = Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")
    provider: Literal["postgres", "mss", "mcscop", "databricks"]
    endpoint_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    namespace: dict[str, str] = Field(min_length=1, max_length=8)
    source_selectors: list[dict[str, object]] = Field(default_factory=list, max_length=100)
    write_modes: list[str] = Field(default_factory=lambda: ["create"], max_length=8)
    max_rows: int = Field(default=100, ge=1, le=10_000)
    max_bytes: int = Field(default=1_048_576, ge=1, le=20_971_520)
    cleanup: Literal["automatic", "manual"] = "automatic"
    matrix: MatrixApproval | None = None

    @model_serializer(mode="wrap")
    def serialize_approval(self, handler):
        result = handler(self)
        # Existing LD-5 grants keep their exact historical digest.
        if self.matrix is None:
            result.pop("matrix", None)
        return result

    @field_validator("write_modes")
    @classmethod
    def unique_modes(cls, value: list[str]) -> list[str]:
        allowed = {"create", "append", "upsert", "replace"}
        if len(set(value)) != len(value) or not set(value) <= allowed:
            raise ValueError("Scratch approvals contain an unsupported or duplicate write mode.")
        return value

    @field_validator("namespace", "source_selectors")
    @classmethod
    def reject_blank_values(cls, value):
        entries = value if isinstance(value, list) else [value]
        for entry in entries:
            if (
                not isinstance(entry, dict)
                or not entry
                or any(
                    not isinstance(key, str)
                    or not key.strip()
                    or item is None
                    or (isinstance(item, str) and not item.strip())
                    for key, item in entry.items()
                )
            ):
                raise ValueError("Scratch approval resource selectors must be explicit.")
        return value

    @model_validator(mode="after")
    def validate_provider_contract(self):
        if self.cleanup == "automatic" and self.provider != "postgres":
            raise ValueError(
                "Automatic cleanup is currently available only for PostgreSQL scratch tables."
            )
        namespace_keys = {
            "postgres": {"schema"},
            "mss": {"dataset_rid", "branch"},
            "mcscop": {"dataset_rid", "branch"},
            "databricks": {"workspace_id", "catalog", "schema", "compute_kind", "compute_id"},
        }[self.provider]
        if set(self.namespace) != namespace_keys:
            raise ValueError("The scratch namespace does not match its provider contract.")
        if self.provider == "postgres":
            PostgresTableLocator.model_validate(
                {
                    "kind": "postgres_table",
                    "schema": self.namespace["schema"],
                    "table": "dm_diag_probe",
                }
            )
        elif self.provider in {"mss", "mcscop"}:
            FoundryUploadLocator.model_validate(
                {
                    "kind": "foundry_upload",
                    "dataset_rid": self.namespace["dataset_rid"],
                    "branch": self.namespace["branch"],
                    "file_name": "dm_diag_probe.parquet",
                }
            )
        else:
            if self.namespace["compute_kind"] not in {"warehouse", "classic_cluster"}:
                raise ValueError("The Databricks scratch compute type is invalid.")
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", self.namespace["compute_id"]):
                raise ValueError("The Databricks scratch compute ID is invalid.")
            DatabricksTableLocator.model_validate(
                {
                    "kind": "databricks_table",
                    "workspace_id": self.namespace["workspace_id"],
                    "catalog": self.namespace["catalog"],
                    "schema": self.namespace["schema"],
                    "table": "dm_diag_probe",
                }
            )

        for selector in self.source_selectors:
            if self.provider == "postgres":
                expected_keys = {"kind", "schema", "table"}
                parsed = PostgresTableLocator.model_validate(selector)
            elif self.provider in {"mss", "mcscop"}:
                expected_keys = {"kind", "dataset_rid", "branch", "file_paths"}
                parsed = FoundryDatasetFilesLocator.model_validate(selector)
                if parsed.file_paths == "all_supported":
                    raise ValueError("Foundry source approvals must select exact fixture files.")
            else:
                expected_keys = {"kind", "workspace_id", "catalog", "schema", "table"}
                parsed = DatabricksTableLocator.model_validate(selector)
            if set(selector) != expected_keys:
                raise ValueError("Each source approval must identify one exact provider fixture.")
            if _source_identity(parsed, self.provider) != selector:
                raise ValueError("A source approval contains non-canonical locator fields.")
        options = self.matrix
        if not self.write_modes and not (options and options.source_only):
            raise ValueError("Scratch approvals contain an unsupported or duplicate write mode.")
        if options is not None:
            if options.source_only and (not options.source_fixture or self.write_modes):
                raise ValueError("Source-only grants require a fixture and no destination modes.")
            if (
                options.source_fixture is not None
                and options.source_fixture not in self.source_selectors
            ):
                raise ValueError("The matrix fixture must be an exact approved source selector.")
            if options.allow_recreate and self.provider != "postgres":
                raise ValueError("Schema recreation is PostgreSQL-only.")
            if options.staging_schema and self.provider != "databricks":
                raise ValueError("The staging namespace is Databricks-only.")
            if options.sibling is not None:
                if self.provider not in {"mss", "mcscop"}:
                    raise ValueError("A sibling fixture is Foundry-only.")
                sibling = FoundryDatasetFilesLocator.model_validate(options.sibling)
                if (
                    _source_identity(sibling, self.provider) != options.sibling
                    or sibling.dataset_rid != self.namespace["dataset_rid"]
                    or sibling.branch != self.namespace["branch"]
                    or not isinstance(sibling.file_paths, list)
                    or len(sibling.file_paths) != 1
                ):
                    raise ValueError(
                        "The sibling must be one exact file in the approved dataset and branch."
                    )
            if options.parent_folder:
                from app.services.foundry_datasets import validate_parent_folder_rid

                if (
                    self.provider not in {"mss", "mcscop"}
                    or validate_parent_folder_rid(options.parent_folder) != options.parent_folder
                ):
                    raise ValueError("The provisioning grant requires an exact Foundry folder RID.")
        return self


def scratch_approvals(settings: Settings) -> list[ScratchApproval]:
    """Read the strict operator manifest, returning no grants for malformed input."""
    try:
        raw = json.loads(settings.diagnostic_scratch_approvals)
        if not isinstance(raw, list):
            return []
        approvals = [ScratchApproval.model_validate(item) for item in raw]
        ids = [item.approval_id for item in approvals]
        endpoint_grants = [(item.provider, item.endpoint_fingerprint) for item in approvals]
        if len(ids) != len(set(ids)) or len(endpoint_grants) != len(set(endpoint_grants)):
            return []
        return approvals
    except (TypeError, ValueError, ValidationError):
        return []


def endpoint_fingerprint(provider: str, credentials: dict[str, str]) -> str:
    """Hash the provider's canonical endpoint facts, excluding credentials."""
    provider = provider.casefold()
    if provider == "postgres":
        from app.services.destination_identity import (
            destination_connection_identity_from_credentials,
        )

        result = destination_connection_identity_from_credentials(provider, credentials)
        if result:
            return result
    elif provider == "databricks":
        host = _canonical_host(credentials.get("workspace_url"))
        try:
            workspace_id = databricks_workspace_id(credentials.get("workspace_url", ""))
        except ValueError:
            workspace_id = ""
        if host and workspace_id:
            canonical = json.dumps(
                {"host": host, "workspace_id": workspace_id}, sort_keys=True, separators=(",", ":")
            )
            return hashlib.sha256(f"databricks:{canonical}".encode()).hexdigest()
    elif provider in {"mss", "mcscop"}:
        endpoint = _canonical_endpoint(credentials.get("endpoint") or credentials.get("url"))
        if endpoint:
            return hashlib.sha256(f"{provider}:{endpoint}".encode()).hexdigest()
    raise ValueError("The saved connection does not expose a verifiable provider endpoint.")


def _canonical_host(raw: str | None) -> str:
    value = (raw or "").strip()
    if not value:
        return ""
    parsed = urlsplit(value if "://" in value else f"https://{value}")
    return (parsed.hostname or "").casefold().rstrip(".")


def _canonical_endpoint(raw: str | None) -> str:
    value = (raw or "").strip()
    if not value:
        return ""
    parsed = urlsplit(value if "://" in value else f"https://{value}")
    if not parsed.hostname:
        return ""
    host = parsed.hostname.casefold().rstrip(".")
    port = f":{parsed.port}" if parsed.port else ""
    path = parsed.path.rstrip("/")
    return f"{parsed.scheme.casefold()}://{host}{port}{path}"


def approval_for_endpoint(
    settings: Settings, *, provider: str, credentials: dict[str, str]
) -> ScratchApproval:
    fingerprint = endpoint_fingerprint(provider, credentials)
    matches = [
        approval
        for approval in scratch_approvals(settings)
        if approval.provider == provider.casefold() and approval.endpoint_fingerprint == fingerprint
    ]
    if len(matches) != 1:
        raise ValueError("No unique operator approval matches this saved connection.")
    return matches[0]


def validate_approved_locator(
    approval: ScratchApproval, *, role: Literal["source", "destination"], locator: object
) -> object:
    """Validate a typed locator against the approved exact fixture or namespace."""
    namespace = approval.namespace
    if role == "destination":
        if approval.matrix is not None and approval.matrix.source_only:
            raise ValueError("A source-only grant cannot authorize destination writes.")
        if approval.provider == "postgres":
            parsed = PostgresTableLocator.model_validate(locator)
            if parsed.schema_name != namespace.get("schema"):
                raise ValueError("The PostgreSQL destination is outside its approved schema.")
            return parsed
        if approval.provider in {"mss", "mcscop"}:
            parsed = FoundryUploadLocator.model_validate(locator)
            if parsed.dataset_rid != namespace.get("dataset_rid") or parsed.branch != namespace.get(
                "branch"
            ):
                raise ValueError("The Foundry destination is outside its approved dataset.")
            return parsed
        if approval.provider == "databricks":
            parsed = DatabricksTableLocator.model_validate(locator)
            if (
                parsed.workspace_id != namespace.get("workspace_id")
                or parsed.catalog != namespace.get("catalog")
                or parsed.schema_name != namespace.get("schema")
            ):
                raise ValueError("The Databricks destination is outside its approved schema.")
            return parsed
    else:
        parsed = (
            FoundryDatasetFilesLocator.model_validate(locator)
            if approval.provider in {"mss", "mcscop"}
            else PostgresTableLocator.model_validate(locator)
            if approval.provider == "postgres"
            else DatabricksTableLocator.model_validate(locator)
        )
        candidate = _source_identity(parsed, approval.provider)
        if not any(candidate == selector for selector in approval.source_selectors):
            raise ValueError("The source is not an operator-approved diagnostic fixture.")
        return parsed
    raise ValueError("The provider role is not supported by this scratch approval.")


def _source_identity(locator: BaseModel, provider: str) -> dict[str, object]:
    """Return the exact source fields approved for a provider fixture."""
    values = locator.model_dump(mode="json", by_alias=True)
    fields = {
        "postgres": ("kind", "schema", "table"),
        "mss": ("kind", "dataset_rid", "branch", "file_paths"),
        "mcscop": ("kind", "dataset_rid", "branch", "file_paths"),
        "databricks": ("kind", "workspace_id", "catalog", "schema", "table"),
    }.get(provider)
    if fields is None:
        raise ValueError("The source provider is not supported by this scratch approval.")
    return {field: values[field] for field in fields}


def allocate_destination(
    approval: ScratchApproval, *, suite_id: str, scenario: str
) -> dict[str, str]:
    """Generate a deterministic unique target inside the approved namespace."""
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", scenario):
        raise ValueError("The diagnostic scenario identifier is invalid.")
    suffix = hashlib.sha256(f"{suite_id}:{scenario}".encode()).hexdigest()[:16]
    if approval.provider == "postgres":
        return {
            "kind": "postgres_table",
            "schema": approval.namespace["schema"],
            "table": f"dm_diag_{suffix}",
        }
    if approval.provider in {"mss", "mcscop"}:
        return {
            "kind": "foundry_upload",
            "dataset_rid": approval.namespace["dataset_rid"],
            "branch": approval.namespace["branch"],
            "file_name": f"dm_diag_{suffix}.parquet",
            "publication": "committed_upload",
        }
    if approval.provider == "databricks":
        return {
            "kind": "databricks_table",
            "workspace_id": approval.namespace["workspace_id"],
            "catalog": approval.namespace["catalog"],
            "schema": approval.namespace["schema"],
            "table": f"dm_diag_{suffix}",
        }
    raise ValueError("No diagnostic target allocator is available for this provider.")


def _canonical_digest(value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode()).hexdigest()


def _read_only_target_preflight(
    *,
    approval: ScratchApproval,
    target: dict[str, str],
    credentials: dict[str, str],
    settings: Settings,
) -> dict[str, object]:
    """Check connectivity and bounded target visibility without starting compute or writing."""
    from app.connectors.errors import ConnectorError, TransferErrorCode
    from app.connectors.registry import (
        catalog_browser_for,
        connection_tester_for,
        destination_writer_for,
        object_schema_inspector_for,
    )
    from app.services.diagnostic_reports import safe_http_status, safe_sqlstate

    def failed(exc: ConnectorError) -> dict:
        evidence: dict[str, object] = {"status": "failed", "code": str(exc.code)}
        http = safe_http_status(exc.http_status)
        sql = safe_sqlstate(exc.sqlstate)
        if http is not None:
            evidence["http_status"] = http
        if sql:
            evidence["sqlstate"] = sql
        return evidence

    result: dict[str, object] = {
        "connection": {"status": "not_checked"},
        "namespace": {"status": "not_checked"},
        "target": {"status": "not_checked"},
        "staging": {"status": "not_applicable"},
        "write_permission": {
            "status": "not_tested",
            "message": "Write permission is checked only by the approved transfer; preview performs no write.",
        },
        "compute": {"status": "not_applicable"},
    }
    try:
        health = connection_tester_for(approval.provider).test_connection(credentials)
    except ConnectorError as exc:
        result["connection"] = failed(exc)
        return result
    except Exception:
        result["connection"] = {"status": "failed", "code": "provider_unavailable"}
        return result
    if health.status != "connected":
        result["connection"] = {"status": "failed", "code": "connection_incomplete"}
        return result
    result["connection"] = {"status": "passed"}

    if approval.provider == "databricks":
        state = str(health.runtime_status or "UNKNOWN").upper()
        result["compute"] = {"status": state.casefold(), "kind": approval.namespace["compute_kind"]}
        if approval.namespace["compute_id"] != credentials.get("compute_id") or approval.namespace[
            "compute_kind"
        ] != credentials.get("compute_kind"):
            result["compute"] = {"status": "failed", "code": "approved_compute_changed"}
            return result
        if state not in {"RUNNING", "RESIZING"}:
            result["namespace"] = {"status": "not_checked", "code": "compute_not_ready"}
            return result

    scoped_credentials = dict(credentials)
    if approval.provider == "postgres":
        target_locator = PostgresTableLocator.model_validate(
            {
                "kind": "postgres_table",
                "schema": target["schema"],
                "table": target["table"],
            }
        )
        try:
            target_preflight = getattr(
                destination_writer_for(approval.provider), "preflight_diagnostic_target", None
            )
            if not callable(target_preflight):
                result["namespace"] = {
                    "status": "failed",
                    "code": "target_preflight_unavailable",
                }
                return result
            preflight = cast(dict[str, bool], target_preflight(scoped_credentials, target_locator))
        except ConnectorError as exc:
            result["namespace"] = failed(exc)
            return result
        except Exception:
            result["namespace"] = {"status": "failed", "code": "provider_unavailable"}
            return result
        result["namespace"] = (
            {"status": "passed"}
            if preflight["namespace_visible"]
            else {"status": "failed", "code": "approved_namespace_not_visible"}
        )
        result["target"] = (
            {"status": "failed", "code": "target_already_exists"}
            if preflight["target_exists"]
            else {"status": "available"}
        )
        result["write_permission"] = (
            {"status": "passed"}
            if preflight["can_create"]
            else {"status": "failed", "code": "scratch_schema_create_denied"}
        )
        return result
    if approval.provider in {"mss", "mcscop"}:
        scoped_credentials["branch"] = target["branch"]
    try:
        if approval.provider == "databricks":
            visible = {
                item.name
                for item in catalog_browser_for(approval.provider).list_namespaces(
                    scoped_credentials
                )
            }
            namespace_visible = (
                json.dumps(
                    [target["workspace_id"], target["catalog"], target["schema"]],
                    separators=(",", ":"),
                )
                in visible
            )
        else:
            # This enumerates only the approved dataset and branch. The connector enforces
            # bounded HTTP timeouts and a maximum file count.
            page = catalog_browser_for(approval.provider).list_objects(
                scoped_credentials, target["dataset_rid"]
            )
            result["namespace"] = {"status": "passed"}
            if any(item.name == target["file_name"] for item in page.items):
                result["target"] = {"status": "failed", "code": "target_already_exists"}
                return result
            result["target"] = {"status": "available"}
            return result
    except ConnectorError as exc:
        result["namespace"] = failed(exc)
        return result
    except Exception:
        result["namespace"] = {"status": "failed", "code": "provider_unavailable"}
        return result

    if not namespace_visible:
        result["namespace"] = {"status": "failed", "code": "approved_namespace_not_visible"}
        return result
    result["namespace"] = {"status": "passed"}
    if approval.provider == "databricks":
        staging_parts = settings.pipeline_databricks_staging_schema.split(".")
        if len(staging_parts) != 2 or any(
            not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", part) for part in staging_parts
        ):
            result["staging"] = {"status": "failed", "code": "staging_schema_not_configured"}
            return result
        staging_identity = json.dumps(
            [target["workspace_id"], *staging_parts], separators=(",", ":")
        )
        if staging_identity not in visible:
            result["staging"] = {
                "status": "failed",
                "code": "staging_schema_not_visible",
                "namespace": ".".join(staging_parts),
            }
            return result
        result["staging"] = {
            "status": "passed",
            "namespace": ".".join(staging_parts),
        }
    locator = (
        {"kind": "postgres_table", "schema": target["schema"], "table": target["table"]}
        if approval.provider == "postgres"
        else {
            "kind": "databricks_table",
            "workspace_id": target["workspace_id"],
            "catalog": target["catalog"],
            "schema": target["schema"],
            "table": target["table"],
        }
    )
    try:
        object_schema_inspector_for(approval.provider).inspect_object(
            credentials, parse_locator(locator)
        )
    except ConnectorError as exc:
        if exc.code == TransferErrorCode.SOURCE_NOT_FOUND:
            result["target"] = {"status": "available"}
        else:
            result["target"] = failed(exc)
    except Exception:
        result["target"] = {"status": "failed", "code": "provider_unavailable"}
    else:
        result["target"] = {"status": "failed", "code": "target_already_exists"}
    return result


def _preflight_ready(preflight: dict[str, object], *, provider: str) -> bool:
    for key, allowed in (
        ("connection", {"passed"}),
        ("namespace", {"passed"}),
        ("target", {"available"}),
        (
            "write_permission",
            {"passed"} if provider == "postgres" else {"not_tested"},
        ),
    ):
        result = preflight.get(key)
        if not isinstance(result, dict) or result.get("status") not in allowed:
            return False
    if "fixture" in preflight and preflight["fixture"] != {"status": "passed"}:
        return False
    expected_staging = "passed" if provider == "databricks" else "not_applicable"
    staging = preflight.get("staging")
    if not isinstance(staging, dict) or staging.get("status") != expected_staging:
        return False
    if provider == "databricks":
        compute = preflight.get("compute")
        if not isinstance(compute, dict) or compute.get("status") not in {"running", "resizing"}:
            return False
    elif preflight.get("compute") != {"status": "not_applicable"}:
        return False
    return True


def reserved_preview_query(resource_identity: str, *, now=None):
    """Keep a preview reservation continuous until its bound suite is terminal."""
    from sqlalchemy import and_, or_, select

    from app.models import LiveDiagnosticRun

    moment = now or _now()
    return (
        select(LiveDiagnosticPreview.id)
        .outerjoin(
            LiveDiagnosticRun, LiveDiagnosticRun.id == LiveDiagnosticPreview.accepted_suite_id
        )
        .where(
            LiveDiagnosticPreview.resource_identity == resource_identity,
            LiveDiagnosticPreview.status.in_({"previewed", "accepted"}),
            or_(
                and_(
                    LiveDiagnosticPreview.accepted_suite_id.is_(None),
                    LiveDiagnosticPreview.expires_at > moment,
                ),
                and_(
                    LiveDiagnosticPreview.accepted_suite_id.is_not(None),
                    LiveDiagnosticRun.status.in_({"queued", "running", "waiting_child"}),
                ),
            ),
        )
    )


def _require_unheld_target(
    db: Session, *, resource_identity: str, now=None, exclude_preview_id: str | None = None
) -> None:
    from sqlalchemy import select

    from app.models import LiveDiagnosticResource

    moment = now or _now()
    resource = db.scalar(
        select(LiveDiagnosticResource.id)
        .where(
            LiveDiagnosticResource.resource_identity == resource_identity,
            LiveDiagnosticResource.state.in_(ACTIVE_RESOURCE_STATES),
        )
        .limit(1)
    )
    if resource is not None:
        raise ValueError(
            "The approved diagnostic target is already held for a live run or cleanup."
        )
    preview_query = reserved_preview_query(resource_identity, now=moment)
    if exclude_preview_id:
        preview_query = preview_query.where(LiveDiagnosticPreview.id != exclude_preview_id)
    if db.scalar(preview_query.limit(1)) is not None:
        raise ValueError("Another active diagnostic preview has reserved this target.")


def create_resource_intent(
    db: Session,
    *,
    run_id: str,
    check_key: str,
    provider: str,
    kind: str,
    intent: dict[str, object],
    binding_digest: str,
    resource_identity: str,
    preview_id: str | None = None,
):
    """Insert-before-effect resource intent and make retries return the same ledger row."""
    from sqlalchemy import select

    from app.models import LiveDiagnosticResource, LiveDiagnosticRun

    if (
        db.scalar(
            select(LiveDiagnosticRun)
            .where(LiveDiagnosticRun.id == run_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        is None
    ):
        raise LookupError("Diagnostic suite not found while reserving its scratch target.")
    existing = db.scalar(
        select(LiveDiagnosticResource).where(
            LiveDiagnosticResource.run_id == run_id,
            LiveDiagnosticResource.check_key == check_key,
            LiveDiagnosticResource.resource_kind == kind,
        )
    )
    encoded = json.dumps(intent, sort_keys=True, separators=(",", ":"))
    if existing is not None:
        if (
            existing.resource_intent != encoded
            or existing.approval_digest != binding_digest
            or existing.resource_identity != resource_identity
            or existing.preview_id != preview_id
        ):
            raise ValueError(
                "The diagnostic resource intent is bound to different approved inputs."
            )
        return existing
    resource = LiveDiagnosticResource(
        run_id=run_id,
        check_key=check_key,
        provider=provider,
        resource_kind=kind,
        resource_intent=encoded,
        resource_identity=resource_identity,
        approval_digest=binding_digest,
        preview_id=preview_id,
        state="planned",
    )
    db.add(resource)
    db.commit()
    db.refresh(resource)
    return resource


_RESOURCE_TRANSITIONS = {
    "planned": {"creating", "cleanup_not_required", "manual_cleanup", "failed", "uncertain"},
    "creating": {"created", "uncertain", "failed", "manual_cleanup"},
    "created": {"cleanup_due", "cleaning", "manual_cleanup", "reconciliation_required"},
    "cleanup_due": {"cleaning", "manual_cleanup", "reconciliation_required"},
    "cleaning": {"removed", "cleanup_failed", "reconciliation_required", "manual_cleanup"},
    "cleanup_failed": {"cleaning", "manual_cleanup", "reconciliation_required"},
    "uncertain": {"created", "cleanup_due", "reconciliation_required", "manual_cleanup"},
    "reconciliation_required": {"created", "cleanup_due", "removed", "manual_cleanup"},
    "manual_cleanup": {"removed", "cleanup_failed", "reconciliation_required"},
    "removed": set(),
    "cleanup_not_required": set(),
    "failed": set(),
}

ACTIVE_RESOURCE_STATES = frozenset(
    {
        "planned",
        "creating",
        "created",
        "cleanup_due",
        "cleaning",
        "cleanup_failed",
        "uncertain",
        "reconciliation_required",
        "manual_cleanup",
    }
)
TERMINAL_RESOURCE_STATES = frozenset({"removed", "resolved", "cleanup_not_required", "failed"})


def transition_resource(
    db: Session,
    *,
    resource_id: str,
    to_state: str,
    remote_identity: str | None = None,
    cleanup_status: str | None = None,
    expected_approval_digest: str,
):
    """Apply a legal resource lifecycle transition with a matching approval binding."""
    from sqlalchemy import select

    from app.models import LiveDiagnosticResource

    resource = db.scalar(
        select(LiveDiagnosticResource)
        .where(LiveDiagnosticResource.id == resource_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if resource is None:
        raise LookupError("Diagnostic scratch resource not found.")
    if resource.approval_digest != expected_approval_digest:
        raise ValueError("The resource no longer matches its approved scratch mapping.")
    if to_state not in _RESOURCE_TRANSITIONS.get(resource.state, set()):
        raise ValueError(f"Invalid scratch resource transition: {resource.state} to {to_state}.")
    if to_state in {"created", "removed"} and not remote_identity:
        raise ValueError("A confirmed remote resource identity is required for this transition.")
    if to_state == "removed" and resource.remote_identity != remote_identity:
        raise ValueError("The remote resource identity changed; cleanup cannot be confirmed.")
    resource.state = to_state
    if remote_identity is not None:
        resource.remote_identity = remote_identity
    if cleanup_status is not None:
        if cleanup_status not in {
            "not_started",
            "pending",
            "in_progress",
            "removed",
            "failed",
            "manual_action",
            "needs_reconciliation",
        }:
            raise ValueError("The scratch cleanup status is invalid.")
        resource.cleanup_status = cleanup_status
    db.commit()
    db.refresh(resource)
    return resource


def cleanup_tracked_resource(
    db: Session,
    *,
    resource_id: str,
    user_id: str,
    settings: Settings,
    destination_credentials: dict[str, str],
    destination_secret_id: str,
    destination_revision: str,
    expected_approval_digest: str,
    settlement_guard: Callable[[bool], None] | None = None,
):
    """Run a provider's identity-conditional cleanup under current authorization."""
    with diagnostic_cleanup_lock(db, resource_id, automatic=True) as require_lock:

        def fence(lock: bool = False) -> None:
            if settlement_guard is not None:
                settlement_guard(lock)
            require_lock()

        return _cleanup_tracked_resource(
            db,
            resource_id=resource_id,
            user_id=user_id,
            settings=settings,
            destination_credentials=destination_credentials,
            destination_secret_id=destination_secret_id,
            destination_revision=destination_revision,
            expected_approval_digest=expected_approval_digest,
            fence=fence,
            settling_suite=settlement_guard is not None,
        )


def _cleanup_tracked_resource(
    db: Session,
    *,
    resource_id: str,
    user_id: str,
    settings: Settings,
    destination_credentials: dict[str, str],
    destination_secret_id: str,
    destination_revision: str,
    expected_approval_digest: str,
    fence: Callable[[bool], None],
    settling_suite: bool,
):
    from sqlalchemy import select

    from app.connectors.base import DiagnosticScratchCleaner
    from app.connectors.registry import destination_writer_for
    from app.models import (
        LiveDiagnosticPreview,
        LiveDiagnosticResource,
        LiveDiagnosticRun,
        User,
        UserSecret,
    )

    fence(False)

    resource = db.scalar(
        select(LiveDiagnosticResource)
        .where(LiveDiagnosticResource.id == resource_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if resource is None:
        raise LookupError("Diagnostic scratch resource not found.")
    if (
        resource.check_key == "diagnostic.transfer.csv_postgres_smoke"
        or resource.check_key.startswith("matrix.")
    ) and not settling_suite:
        suite = db.get(LiveDiagnosticRun, resource.run_id)
        if suite is not None and suite.status in {"queued", "running", "waiting_child"}:
            raise ValueError("Wait until the smoke diagnostic finishes before requesting cleanup.")
    if (
        resource.preview_id is None
        or resource.approval_digest != expected_approval_digest
        or resource.state
        not in {"created", "cleanup_due", "cleaning", "cleanup_failed", "manual_cleanup"}
        or not resource.remote_identity
    ):
        raise ValueError("Only a confirmed resource in its approved namespace can be cleaned up.")
    user = db.scalar(
        select(User).where(User.id == user_id).execution_options(populate_existing=True)
    )
    if user is not None:
        db.expire(user, ["roles"])
    preview = db.get(LiveDiagnosticPreview, resource.preview_id)
    if (
        user is None
        or not user.is_active
        or "administrator" not in user.role_names
        or preview is None
        or preview.user_id != user_id
        or preview.approval_digest != expected_approval_digest
    ):
        raise PermissionError(
            "Current administrator and preview approval are required for cleanup."
        )
    current_preview = require_current_preview(
        db,
        preview_id=preview.id,
        user_id=user_id,
        settings=settings,
        allow_expired_linked_run=True,
    )
    bindings = json.loads(current_preview.bindings_json)
    if (
        bindings.get("destination_secret_id") != destination_secret_id
        or bindings.get("destination_revision") != destination_revision
    ):
        raise ValueError(
            "The saved destination connection changed after this resource was created."
        )
    if bindings.get("cleanup") != "automatic":
        raise ValueError("This scratch approval requires manual cleanup.")
    secret = db.scalar(
        select(UserSecret).where(
            UserSecret.id == destination_secret_id,
            UserSecret.user_id == user_id,
            UserSecret.provider == preview.provider,
        )
    )
    if secret is None or secret.updated_at.isoformat() != destination_revision:
        raise ValueError(
            "The saved destination connection changed after this resource was created."
        )
    validate_preview_credentials(current_preview, destination_credentials=destination_credentials)
    try:
        intent = json.loads(resource.resource_intent)
    except (TypeError, ValueError):
        raise ValueError("The tracked scratch resource intent is invalid.") from None
    if (
        resource.provider != preview.provider
        or resource.resource_identity != preview.resource_identity
        or intent.get("preview_id") != preview.id
        or intent.get("target_locator") != json.loads(preview.target_locator_json)
    ):
        raise ValueError("The tracked resource is outside the approved preview target.")
    locator_raw = json.loads(preview.target_locator_json)
    locator = (
        PostgresTableLocator.model_validate(locator_raw)
        if preview.provider == "postgres"
        else FoundryUploadLocator.model_validate(locator_raw)
        if preview.provider in {"mss", "mcscop"}
        else DatabricksTableLocator.model_validate(locator_raw)
    )
    cleaner = destination_writer_for(preview.provider)
    if not isinstance(cleaner, DiagnosticScratchCleaner):
        raise ValueError(
            "This provider has no identity-conditional cleanup adapter. Remove the scratch target manually."
        )
    try:
        current_preview = require_current_preview(
            db,
            preview_id=preview.id,
            user_id=user_id,
            settings=settings,
            allow_expired_linked_run=True,
        )
        validate_preview_credentials(
            current_preview, destination_credentials=destination_credentials
        )
        fence(False)
        observed_identity = cleaner.identify_diagnostic_target(destination_credentials, locator)
        fence(True)
        if observed_identity is None:
            resource.state = "removed"
            resource.cleanup_status = "removed"
            db.commit()
            db.refresh(resource)
            return resource
        if observed_identity != resource.remote_identity:
            resource.state = "reconciliation_required"
            resource.cleanup_status = "needs_reconciliation"
            db.commit()
            return resource
        resource.state = "cleaning"
        resource.cleanup_status = "in_progress"
        db.commit()
        db.refresh(resource)
        current_preview = require_current_preview(
            db,
            preview_id=preview.id,
            user_id=user_id,
            settings=settings,
            allow_expired_linked_run=True,
        )
        validate_preview_credentials(
            current_preview, destination_credentials=destination_credentials
        )
        fence(False)
        deleted = cleaner.delete_diagnostic_target(
            destination_credentials,
            locator,
            expected_identity=resource.remote_identity,
        )
        fence(False)
        after_identity = cleaner.identify_diagnostic_target(destination_credentials, locator)
        fence(True)
        if deleted is not True or after_identity is not None:
            resource.state = "reconciliation_required"
            resource.cleanup_status = "needs_reconciliation"
        else:
            resource.state = "removed"
            resource.cleanup_status = "removed"
    except (DiagnosticCleanupUnavailable, SmokeSettlementLeaseLost):
        db.rollback()
        raise
    except Exception:
        db.rollback()
        fence(True)
        resource = db.get(LiveDiagnosticResource, resource_id)
        if resource is None:
            raise
        resource.state = "reconciliation_required"
        resource.cleanup_status = "needs_reconciliation"
    db.commit()
    db.refresh(resource)
    return resource


def create_scratch_preview(
    db: Session,
    *,
    user_id: str,
    settings: Settings,
    approval_id: str,
    submission_key: str,
    scenario_id: str,
    destination_credentials: dict[str, str],
    destination_secret_id: str,
    destination_revision: str,
    source_provider: str,
    source_locator: object,
    source_secret_id: str | None = None,
    source_revision: str | None = None,
) -> tuple[LiveDiagnosticPreview, dict[str, object]]:
    """Persist a preview bound to operator approval and current credential revisions."""
    from sqlalchemy import select

    from app.models import User

    user = db.scalar(
        select(User).where(User.id == user_id).execution_options(populate_existing=True)
    )
    if user is not None:
        db.expire(user, ["roles"])
    if user is None or not user.is_active or "administrator" not in user.role_names:
        raise PermissionError("An active administrator is required.")
    if not re.fullmatch(r"[a-f0-9-]{36}", submission_key):
        raise ValueError("The diagnostic preview submission is invalid.")
    approval = next(
        (item for item in scratch_approvals(settings) if item.approval_id == approval_id), None
    )
    if approval is None:
        raise ValueError("The selected operator approval is unavailable.")
    if (
        endpoint_fingerprint(approval.provider, destination_credentials)
        != approval.endpoint_fingerprint
    ):
        raise ValueError("The saved destination does not match its operator approval.")
    app_database_fingerprint = (
        _application_database_fingerprint(settings) if approval.provider == "postgres" else None
    )
    if app_database_fingerprint and approval.endpoint_fingerprint == app_database_fingerprint:
        raise ValueError("The application database cannot be used as a diagnostic scratch target.")
    if approval.provider == "databricks":
        workspace_id = databricks_workspace_id(destination_credentials.get("workspace_url", ""))
        if (
            approval.namespace["workspace_id"] != workspace_id
            or approval.namespace["compute_id"] != destination_credentials.get("compute_id")
            or approval.namespace["compute_kind"] != destination_credentials.get("compute_kind")
        ):
            raise ValueError(
                "The saved Databricks workspace or compute does not match its approval."
            )
    if "create" not in approval.write_modes:
        raise ValueError("The operator approval does not allow diagnostic target creation.")
    writer_enabled = {
        "postgres": settings.pipeline_enable_postgres_writer,
        "mss": settings.pipeline_enable_mss_writer,
        "mcscop": settings.pipeline_enable_mcscop_writer,
        "databricks": settings.pipeline_enable_databricks_writer
        and settings.pipeline_databricks_metadata_visibility_verified
        and settings.pipeline_databricks_writer_live_acceptance_verified,
    }[approval.provider]
    if not writer_enabled:
        raise ValueError("The provider writer is disabled or has not passed its deployment gates.")
    bound_source_locator = source_locator
    if source_provider == "csv":
        fixture = source_locator if isinstance(source_locator, dict) else {}
        if fixture != {"fixture_id": "ld3-synthetic-v1", "version": "1"}:
            raise ValueError("Select the built-in versioned diagnostic CSV fixture.")
    else:
        if source_provider != approval.provider:
            raise ValueError(
                "A source provider requires its own operator-approved fixture mapping."
            )
        parsed_source = validate_approved_locator(approval, role="source", locator=source_locator)
        if not isinstance(parsed_source, BaseModel):
            raise ValueError("The selected source fixture is invalid.")
        bound_source_locator = _source_identity(parsed_source, approval.provider)
        if not source_secret_id or not source_revision:
            raise ValueError("The saved source credential revision is unavailable.")
    from app.services.diagnostic_smoke_fixture import MANIFEST, SCENARIO

    executable_fixture = (
        approval.provider == "postgres" and source_provider == "csv" and scenario_id == SCENARIO
    )
    fixture_binding = (
        {
            "fixture_manifest": MANIFEST,
            "execution_mode": "demo" if settings.is_demo_mode else "live",
        }
        if executable_fixture
        else {}
    )
    approval_digest = hashlib.sha256(approval.model_dump_json().encode()).hexdigest()
    request_digest = _canonical_digest(
        {
            "approval_digest": approval_digest,
            "endpoint_fingerprint": approval.endpoint_fingerprint,
            "destination_secret_id": destination_secret_id,
            "destination_revision": destination_revision,
            "source_provider": source_provider,
            "source_secret_id": source_secret_id,
            "source_revision": source_revision,
            "source_locator": bound_source_locator,
            "scenario_id": scenario_id,
            **fixture_binding,
            "databricks_staging_schema": (
                settings.pipeline_databricks_staging_schema
                if approval.provider == "databricks"
                else ""
            ),
        }
    )
    existing = db.scalar(
        select(LiveDiagnosticPreview).where(
            LiveDiagnosticPreview.user_id == user_id,
            LiveDiagnosticPreview.submission_key == submission_key,
        )
    )
    if existing is not None:
        if existing.request_digest != request_digest:
            raise ValueError("This preview submission key was already used with different inputs.")
        if existing.expires_at <= _now() and existing.accepted_suite_id is None:
            raise ValueError("This preview expired. Submit a new preview request.")
        return existing, json.loads(existing.bindings_json)
    preview_id = str(uuid.uuid4())
    target = allocate_destination(approval, suite_id=preview_id, scenario=scenario_id)
    validate_approved_locator(approval, role="destination", locator=target)
    preflight = _read_only_target_preflight(
        approval=approval,
        target=target,
        credentials=destination_credentials,
        settings=settings,
    )
    if executable_fixture:
        preflight["fixture"] = (
            {"status": "passed"}
            if approval.max_rows >= MANIFEST["rows"]
            and min(approval.max_bytes, settings.pipeline_max_source_bytes) >= MANIFEST["bytes"]
            else {"status": "failed", "code": "fixture_limits_exceeded"}
        )
    from app.services.live_diagnostics import diagnostic_resource_identity_for

    resource_identity = diagnostic_resource_identity_for(
        approval.provider,
        target,
        approval.endpoint_fingerprint if approval.provider == "postgres" else None,
    )
    try:
        _require_unheld_target(db, resource_identity=resource_identity)
    except ValueError:
        # The deterministic target is derived from a random preview ID. A collision or an
        # existing reservation is a hard stop, not an invitation to overwrite it.
        raise
    binding = {
        **fixture_binding,
        "owner_id": user_id,
        "approval_id": approval.approval_id,
        "approval_digest": approval_digest,
        "endpoint_fingerprint": approval.endpoint_fingerprint,
        "destination_provider": approval.provider,
        "destination_secret_id": destination_secret_id,
        "destination_revision": destination_revision,
        "destination_compute_id": destination_credentials.get("compute_id", ""),
        "destination_compute_kind": destination_credentials.get("compute_kind", ""),
        "databricks_staging_schema": (
            settings.pipeline_databricks_staging_schema if approval.provider == "databricks" else ""
        ),
        "source_provider": source_provider,
        "source_secret_id": source_secret_id,
        "source_revision": source_revision,
        "source_locator": bound_source_locator,
        "scenario_id": scenario_id,
        "limits": {"rows": approval.max_rows, "bytes": approval.max_bytes},
        "cleanup": approval.cleanup,
        "write_modes": approval.write_modes,
        "target_locator": target,
    }
    binding_json = json.dumps(binding, sort_keys=True, separators=(",", ":"), default=str)
    target_json = json.dumps(target, sort_keys=True, separators=(",", ":"))
    digest = _canonical_digest({"bindings": binding, "target": target, "preflight": preflight})
    preview = LiveDiagnosticPreview(
        id=preview_id,
        user_id=user_id,
        approval_id=approval.approval_id,
        approval_digest=approval_digest,
        scenario_id=scenario_id,
        submission_key=submission_key,
        request_digest=request_digest,
        provider=approval.provider,
        bindings_json=binding_json,
        target_locator_json=target_json,
        resource_identity=resource_identity,
        preflight_json=json.dumps(preflight, sort_keys=True, separators=(",", ":")),
        preview_digest=digest,
        status="previewed"
        if _preflight_ready(preflight, provider=approval.provider)
        else "blocked",
        expires_at=_now() + timedelta(minutes=15),
    )
    db.add(preview)
    try:
        db.commit()
    except Exception as exc:
        from sqlalchemy.exc import IntegrityError

        if not isinstance(exc, IntegrityError):
            raise
        db.rollback()
        existing = db.scalar(
            select(LiveDiagnosticPreview).where(
                LiveDiagnosticPreview.user_id == user_id,
                LiveDiagnosticPreview.submission_key == submission_key,
            )
        )
        if existing is None:
            raise
        if existing.request_digest != request_digest:
            raise ValueError(
                "This preview submission key was already used with different inputs."
            ) from exc
        if existing.expires_at <= _now() and existing.accepted_suite_id is None:
            raise ValueError("This preview expired. Submit a new preview request.") from exc
        return existing, json.loads(existing.bindings_json)
    db.refresh(preview)
    return preview, binding


def _application_database_fingerprint(settings: Settings) -> str | None:
    """Return a stable endpoint identity for the app database, if it is PostgreSQL."""
    from sqlalchemy.engine import make_url

    from app.services.destination_identity import (
        destination_connection_identity_from_credentials,
    )

    try:
        url = make_url(settings.database_url)
    except (TypeError, ValueError):
        return None
    if not url.drivername.startswith("postgresql") or not url.host or not url.database:
        return None
    return destination_connection_identity_from_credentials(
        "postgres",
        {"host": url.host, "port": str(url.port or 5432), "database": url.database},
    )


def require_current_preview(
    db: Session,
    *,
    preview_id: str,
    user_id: str,
    settings: Settings,
    allow_expired_linked_run: bool = False,
) -> LiveDiagnosticPreview:
    """Revalidate owner, approval, and secret generations at confirmation."""
    from sqlalchemy import select

    from app.models import User, UserSecret

    preview = db.scalar(
        select(LiveDiagnosticPreview).where(
            LiveDiagnosticPreview.id == preview_id,
            LiveDiagnosticPreview.user_id == user_id,
        )
    )
    if preview is None:
        raise LookupError("The approved diagnostic preview was not found.")
    from app.services.diagnostic_matrix import is_matrix_preview, require_matrix_preview

    if is_matrix_preview(preview):
        return require_matrix_preview(
            db,
            preview=preview,
            user_id=user_id,
            settings=settings,
            allow_expired_linked_run=allow_expired_linked_run,
        )
    if preview.status not in {"previewed", "accepted"}:
        raise ValueError("The diagnostic preview expired or was already accepted.")
    if preview.expires_at <= _now() and not (
        allow_expired_linked_run and preview.status == "accepted" and preview.accepted_suite_id
    ):
        raise ValueError("The diagnostic preview expired or was already accepted.")
    user = db.scalar(
        select(User).where(User.id == user_id).execution_options(populate_existing=True)
    )
    if user is not None:
        db.expire(user, ["roles"])
    if user is None or not user.is_active or "administrator" not in user.role_names:
        raise PermissionError("An active administrator is required.")
    approval = next(
        (item for item in scratch_approvals(settings) if item.approval_id == preview.approval_id),
        None,
    )
    if (
        approval is None
        or hashlib.sha256(approval.model_dump_json().encode()).hexdigest()
        != preview.approval_digest
    ):
        raise ValueError("The operator approval changed after the preview was created.")
    if approval.provider == "postgres":
        app_database_fingerprint = _application_database_fingerprint(settings)
        if app_database_fingerprint and approval.endpoint_fingerprint == app_database_fingerprint:
            raise ValueError(
                "The application database cannot be used as a diagnostic scratch target."
            )
    writer_enabled = {
        "postgres": settings.pipeline_enable_postgres_writer,
        "mss": settings.pipeline_enable_mss_writer,
        "mcscop": settings.pipeline_enable_mcscop_writer,
        "databricks": settings.pipeline_enable_databricks_writer
        and settings.pipeline_databricks_metadata_visibility_verified
        and settings.pipeline_databricks_writer_live_acceptance_verified,
    }[preview.provider]
    if not writer_enabled:
        raise ValueError("The provider writer is disabled or has not passed its deployment gates.")
    try:
        bindings = json.loads(preview.bindings_json)
        target = json.loads(preview.target_locator_json)
        preflight = json.loads(preview.preflight_json)
    except (TypeError, ValueError):
        raise ValueError("The saved diagnostic preview integrity check failed.") from None
    if (
        not isinstance(bindings, dict)
        or not isinstance(target, dict)
        or not isinstance(preflight, dict)
    ):
        raise ValueError("The saved diagnostic preview integrity check failed.")
    if (
        bindings.get("owner_id") != user_id
        or bindings.get("approval_id") != approval.approval_id
        or bindings.get("approval_digest") != preview.approval_digest
        or bindings.get("target_locator") != target
        or preview.provider != approval.provider
        or preview.scenario_id != bindings.get("scenario_id")
        or _canonical_digest({"bindings": bindings, "target": target, "preflight": preflight})
        != preview.preview_digest
    ):
        raise ValueError("The saved diagnostic preview integrity check failed.")
    validate_approved_locator(approval, role="destination", locator=target)
    if (
        bindings.get("endpoint_fingerprint") != approval.endpoint_fingerprint
        or bindings.get("destination_provider") != approval.provider
        or preview.resource_identity
        != _resource_identity(approval.provider, target, approval.endpoint_fingerprint)
    ):
        raise ValueError("The diagnostic preview no longer matches its approved destination.")
    if (
        preview.provider == "databricks"
        and bindings.get("databricks_staging_schema") != settings.pipeline_databricks_staging_schema
    ):
        raise ValueError("The Databricks staging namespace changed after the preview.")
    request_digest = _canonical_digest(
        {
            "approval_digest": preview.approval_digest,
            "endpoint_fingerprint": approval.endpoint_fingerprint,
            "destination_secret_id": bindings.get("destination_secret_id"),
            "destination_revision": bindings.get("destination_revision"),
            "source_provider": bindings.get("source_provider"),
            "source_secret_id": bindings.get("source_secret_id"),
            "source_revision": bindings.get("source_revision"),
            "source_locator": bindings.get("source_locator"),
            "scenario_id": preview.scenario_id,
            **(
                {
                    "fixture_manifest": bindings["fixture_manifest"],
                    **(
                        {"execution_mode": bindings["execution_mode"]}
                        if "execution_mode" in bindings
                        else {}
                    ),
                }
                if "fixture_manifest" in bindings
                else {}
            ),
            "databricks_staging_schema": bindings.get("databricks_staging_schema", ""),
        }
    )
    if request_digest != preview.request_digest:
        raise ValueError("The diagnostic preview request binding was changed.")
    if "execution_mode" in bindings and bindings["execution_mode"] != (
        "demo" if settings.is_demo_mode else "live"
    ):
        raise ValueError("The deployment mode changed after this preview was created.")
    if preview.status == "blocked" or not _preflight_ready(preflight, provider=preview.provider):
        raise ValueError("The read-only connection and target checks did not all pass.")
    for slot in ("destination", "source"):
        provider = bindings.get(f"{slot}_provider", "") if slot == "source" else preview.provider
        secret_id = bindings.get(f"{slot}_secret_id")
        expected_revision = bindings.get(f"{slot}_revision")
        if provider == "csv":
            continue
        if not isinstance(provider, str) or not provider or not secret_id or not expected_revision:
            raise ValueError("The saved diagnostic connection binding is invalid.")
        secret_revision = db.execute(
            select(UserSecret.id, UserSecret.updated_at).where(
                UserSecret.id == secret_id,
                UserSecret.user_id == user_id,
                UserSecret.provider == provider,
            )
        ).one_or_none()
        if secret_revision is None or secret_revision.updated_at.isoformat() != expected_revision:
            raise ValueError("A saved connection changed after the preview was created.")
    return preview


def _resource_identity(provider: str, target: object, endpoint_identity: str) -> str:
    from app.services.live_diagnostics import diagnostic_resource_identity_for

    return diagnostic_resource_identity_for(
        provider,
        target,
        endpoint_identity if provider.casefold() == "postgres" else None,
    )


def validate_preview_credentials(
    preview: LiveDiagnosticPreview,
    *,
    destination_credentials: dict[str, str],
    source_credentials: dict[str, str] | None = None,
) -> None:
    """Recheck decrypted credentials at dispatch and worker boundaries."""
    bindings = json.loads(preview.bindings_json)
    if endpoint_fingerprint(preview.provider, destination_credentials) != bindings.get(
        "endpoint_fingerprint"
    ):
        raise ValueError("The destination connection no longer matches the accepted preview.")
    if preview.provider == "databricks" and (
        destination_credentials.get("compute_id") != bindings.get("destination_compute_id")
        or destination_credentials.get("compute_kind") != bindings.get("destination_compute_kind")
    ):
        raise ValueError("The Databricks compute changed after the preview was accepted.")
    source_provider = str(bindings.get("source_provider", ""))
    if bindings.get("matrix_version") == "route-matrix-v1":
        if source_credentials is not None and (
            endpoint_fingerprint(source_provider, source_credentials)
            != bindings.get("source_endpoint_fingerprint")
        ):
            raise ValueError("The source connection no longer matches its matrix approval.")
        return
    if source_provider == "csv":
        return
    if not source_credentials or endpoint_fingerprint(source_provider, source_credentials) != (
        bindings.get("endpoint_fingerprint")
    ):
        raise ValueError("The source connection no longer matches its approved fixture.")


def require_preview_matches_pipeline(
    preview: LiveDiagnosticPreview,
    *,
    approval: ScratchApproval,
    user_id: str,
    source_provider: str,
    source_locator: object,
    destination_provider: str,
    destination_locator: object,
    write_mode: str | None = None,
    destination_create: bool = True,
) -> None:
    """Bind an executable diagnostic pipeline to the exact accepted preview."""
    if preview.user_id != user_id or preview.status != "accepted":
        raise ValueError("An accepted owner-matched diagnostic preview is required.")
    bindings = json.loads(preview.bindings_json)
    if (
        source_provider.casefold() != str(bindings.get("source_provider", "")).casefold()
        or destination_provider.casefold() != preview.provider
    ):
        raise ValueError("The pipeline providers do not match the accepted diagnostic preview.")
    operation_modes = {
        "postgres": {"replace"},
        "mss": {"replace"},
        "mcscop": {"replace"},
        "databricks": {"create", "replace"},
    }
    if (
        not destination_create
        or write_mode not in operation_modes[preview.provider]
        or "create" not in approval.write_modes
    ):
        raise ValueError("The pipeline write mode is outside the approved scratch operation.")
    if source_provider.casefold() == "csv":
        source_matches = source_locator == bindings.get("source_locator")
        if not source_matches and preview.provider == "postgres" and preview.accepted_suite_id:
            from app.services.diagnostic_smoke_fixture import fixture_locator, manifest_matches

            source_matches = manifest_matches(bindings) and source_locator == fixture_locator(
                preview.accepted_suite_id
            ).model_dump(mode="json", by_alias=True)
    else:
        parsed_source = (
            FoundryDatasetFilesLocator.model_validate(source_locator)
            if source_provider.casefold() in {"mss", "mcscop"}
            else PostgresTableLocator.model_validate(source_locator)
            if source_provider.casefold() == "postgres"
            else DatabricksTableLocator.model_validate(source_locator)
        )
        source_identity = _source_identity(parsed_source, source_provider.casefold())
        source_matches = source_identity == bindings.get("source_locator") and any(
            source_identity == selector for selector in approval.source_selectors
        )
    if not source_matches:
        raise ValueError("The pipeline source is not the fixture bound to this preview.")
    try:
        dest = json.loads(preview.target_locator_json)
    except (TypeError, ValueError):
        raise ValueError("The accepted preview target is invalid.") from None
    provider = destination_provider.casefold()
    if provider == "postgres":
        fields = ("kind", "schema", "table")
        normalized = PostgresTableLocator.model_validate(destination_locator).model_dump(
            mode="json", by_alias=True
        )
        expected = PostgresTableLocator.model_validate(dest).model_dump(mode="json", by_alias=True)
    elif provider in {"mss", "mcscop"}:
        fields = ("kind", "dataset_rid", "branch", "file_name", "publication")
        normalized = FoundryUploadLocator.model_validate(destination_locator).model_dump(
            mode="json", by_alias=True
        )
        expected = FoundryUploadLocator.model_validate(dest).model_dump(mode="json", by_alias=True)
    else:
        fields = ("kind", "workspace_id", "catalog", "schema", "table")
        normalized = DatabricksTableLocator.model_validate(destination_locator).model_dump(
            mode="json", by_alias=True
        )
        expected = DatabricksTableLocator.model_validate(dest).model_dump(
            mode="json", by_alias=True
        )
    normalized = {field: normalized[field] for field in fields}
    expected = {field: expected[field] for field in fields}
    if normalized != expected:
        raise ValueError("The pipeline destination differs from the accepted preview target.")
