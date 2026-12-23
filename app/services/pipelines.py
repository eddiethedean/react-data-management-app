"""Persistence and ownership rules for reusable data-movement pipelines."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Collection

from fastapi import Request
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, selectinload

from app.application.ports import RequestMetadata
from app.connectors.locators import (
    CsvUploadLocator,
    DatabricksAppendPolicy,
    DatabricksCreatePolicy,
    DatabricksReplacePolicy,
    DatabricksTableLocator,
    FoundryDatasetFilesLocator,
    FoundryReplaceFilePolicy,
    FoundryUploadLocator,
    Locator,
    PostgresAppendPolicy,
    PostgresReplacePolicy,
    PostgresTableLocator,
    PostgresUpsertPolicy,
    normalize_foundry_source_paths,
    parse_locator,
    parse_write_policy,
    postgres_table,
)
from app.connectors.registry import capabilities_for, route_allowed, writer_enabled
from app.domain.pipelines import (
    PipelineDraft,
    PipelinePolicy,
    PipelinePolicyError,
    normalize_pipeline_name,
)
from app.domain.pipelines.guardrails import GuardrailAction
from app.models import PipelineDefinition, PipelineRun, PipelineUpload, User, new_id
from app.services.audit import record_event
from app.services.catalogs import (
    CREATE_TABLE_VALUE,
    NEW_TABLE_VALUE_PREFIX,
    require_catalog_provider,
)
from app.services.pipeline_state import ACTIVE_STATUSES

_NEW_TABLE_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,62}$")
_RID_PATTERN = re.compile(r"^ri\.[A-Za-z0-9._-]+\.[A-Za-z0-9._-]+\.dataset\.[A-Za-z0-9._-]+$")


def list_pipelines(db: Session, user: User) -> list[PipelineDefinition]:
    return list(
        db.scalars(
            select(PipelineDefinition)
            .where(
                PipelineDefinition.user_id == user.id,
                PipelineDefinition.legacy_unsupported.is_(False),
                PipelineDefinition.diagnostic_suite_id.is_(None),
            )
            .options(selectinload(PipelineDefinition.source_upload))
            .order_by(PipelineDefinition.updated_at.desc())
        ).all()
    )


def latest_pipeline_runs(db: Session, pipeline_ids: Collection[str]) -> dict[str, PipelineRun]:
    """Return the newest run of each pipeline that has one."""
    newest = (
        select(
            PipelineRun.id,
            func.row_number()
            .over(
                partition_by=PipelineRun.pipeline_definition_id,
                order_by=(PipelineRun.created_at.desc(), PipelineRun.id.desc()),
            )
            .label("position"),
        )
        .where(
            PipelineRun.pipeline_definition_id.in_(pipeline_ids),
            PipelineRun.is_diagnostic.is_(False),
        )
        .subquery()
    )
    runs = db.scalars(
        select(PipelineRun)
        .join(newest, newest.c.id == PipelineRun.id)
        .where(newest.c.position == 1)
    )
    return {str(run.pipeline_definition_id): run for run in runs}


def pipelines_with_active_runs(db: Session, pipeline_ids: Collection[str]) -> set[str]:
    return {
        str(pipeline_id)
        for pipeline_id in db.scalars(
            select(PipelineRun.pipeline_definition_id).where(
                PipelineRun.pipeline_definition_id.in_(pipeline_ids),
                PipelineRun.is_diagnostic.is_(False),
                PipelineRun.status.in_(ACTIVE_STATUSES),
            )
        )
    }


def rename_pipeline(
    db: Session,
    *,
    user: User,
    pipeline_id: str,
    name: str,
    request: Request | RequestMetadata | None = None,
) -> PipelineDefinition | None:
    """Change only the label of a saved pipeline. Its reviewed route stays as it is."""
    normalized_name = normalize_pipeline_name(name)
    pipeline = db.scalar(
        select(PipelineDefinition).where(
            PipelineDefinition.id == pipeline_id,
            PipelineDefinition.user_id == user.id,
            PipelineDefinition.diagnostic_suite_id.is_(None),
        )
    )
    if pipeline is None:
        return None
    previous_name = pipeline.name
    if normalized_name != previous_name:
        # Queued runs compare updated_at to tell whether the route changed after they
        # were submitted, so a new label must not move it.
        db.execute(
            update(PipelineDefinition)
            .where(PipelineDefinition.id == pipeline.id)
            .values(name=normalized_name, updated_at=PipelineDefinition.updated_at)
        )
        record_event(
            db,
            "pipeline.renamed",
            request=request,
            actor=user,
            target=user,
            detail={
                "pipeline_id": pipeline.id,
                "previous_name": previous_name,
                "name": normalized_name,
            },
        )
        db.commit()
        db.refresh(pipeline)
    return pipeline


def save_pipeline(
    db: Session,
    *,
    user: User,
    name: str,
    source_provider: str,
    destination_provider: str,
    write_mode: str,
    available_providers: set[str],
    source_namespace: str = "",
    source_object: str = "",
    source_branch: str = "master",
    destination_namespace: str = "",
    destination_object: str = "",
    destination_branch: str = "master",
    destination_table_new: str = "",
    source_upload_id: str = "",
    conflict_columns: str = "",
    column_type_overrides: dict[str, str] | None = None,
    guardrail_actions: list[GuardrailAction] | None = None,
    primary_key_columns: str = "",
    auto_increment_primary_key: str = "",
    upsert_action: str = "ignore",
    pipeline_id: str = "",
    source_locator: Locator | None = None,
    destination_locator: Locator | None = None,
    request: Request | RequestMetadata | None = None,
    # legacy aliases used by existing forms
    source_schema: str = "",
    source_table: str = "",
    destination_schema: str = "",
    destination_table: str = "",
    route_policy: Callable[[str, str], bool] | None = None,
    writer_policy: Callable[[str], bool] | None = None,
) -> PipelineDefinition:
    source_namespace = source_namespace or source_schema
    source_object = source_object or source_table
    destination_namespace = destination_namespace or destination_schema
    destination_object = destination_object or destination_table
    # Keep the compatibility service as a persistence adapter, but centralize
    # its common policy in a framework-neutral value object. Provider-specific
    # locator construction remains below because it needs the database-backed
    # upload record and connector capabilities.
    try:
        policy = PipelinePolicy(
            route_allowed=route_policy or route_allowed,
            writer_enabled=writer_policy or writer_enabled,
            write_modes_for=lambda provider: capabilities_for(provider).write_modes,
        )
        validated = policy.validate(
            PipelineDraft(
                name=name,
                source_provider=source_provider,
                destination_provider=destination_provider,
                write_mode=write_mode,
                available_providers=frozenset(available_providers),
            )
        )
    except PipelinePolicyError as exc:
        raise ValueError(str(exc)) from exc
    normalized_name = validated.name
    source_provider = validated.source_provider
    destination_provider = validated.destination_provider
    write_mode = validated.write_mode

    source_upload = None
    destination_create = False
    if source_provider == "csv":
        if not source_upload_id:
            raise ValueError("Upload and inspect a CSV file before saving this pipeline.")
        source_upload = db.scalar(
            select(PipelineUpload).where(
                PipelineUpload.id == source_upload_id,
                PipelineUpload.user_id == user.id,
            )
        )
        if source_upload is None or (source_upload.storage_key or "").startswith(
            "diagnostic-smoke:"
        ):
            raise ValueError("That CSV upload is no longer available.")
        source_locator = CsvUploadLocator(
            upload_id=source_upload.id, checksum_sha256=source_upload.checksum_sha256
        )
        final_source_schema = "uploaded"
        final_source_table = source_upload.filename[:80]
    elif source_provider == "postgres":
        source_locator = postgres_table(source_namespace, source_object)
        final_source_schema = source_locator.schema_name
        final_source_table = source_locator.table
    elif source_provider == "databricks":
        source_locator = _require_databricks_locator(
            source_namespace, source_object, source_locator
        )
        if not all(
            (
                source_locator.connection_generation,
                source_locator.object_id,
                source_locator.schema_fingerprint,
                source_locator.sensitivity_fingerprint,
            )
        ):
            raise ValueError("Inspect the Databricks source again before saving this pipeline.")
        final_source_schema = f"{source_locator.catalog}.{source_locator.schema_name}"
        final_source_table = source_locator.table
    else:
        paths = normalize_foundry_source_paths(source_object)
        source_locator = FoundryDatasetFilesLocator(
            dataset_rid=_require_rid(source_namespace, "source dataset"),
            branch=source_branch or "master",
            file_paths=paths,
        )
        final_source_schema = source_locator.dataset_rid
        final_source_table = ", ".join(paths) if isinstance(paths, list) else "all_supported"

    if source_locator is None:
        raise ValueError("Choose a valid pipeline source.")

    dest_caps = capabilities_for(destination_provider)
    if write_mode not in dest_caps.write_modes:
        supported = ", ".join(dest_caps.write_modes) or "no write modes"
        raise ValueError(f"{dest_caps.label} supports {supported}.")
    destination_create = destination_object == CREATE_TABLE_VALUE or destination_object.startswith(
        NEW_TABLE_VALUE_PREFIX
    )
    if destination_create:
        final_destination_table = (
            destination_object.removeprefix(NEW_TABLE_VALUE_PREFIX)
            if destination_object.startswith(NEW_TABLE_VALUE_PREFIX)
            else destination_table_new.strip()
        )
        if not _NEW_TABLE_PATTERN.fullmatch(final_destination_table):
            raise ValueError(
                "New names must be 1–63 characters and use only letters, numbers, or underscores."
            )
        destination_object = final_destination_table
    else:
        final_destination_table = destination_object

    create_primary_key_columns = [
        item.strip() for item in primary_key_columns.split(",") if item.strip()
    ]
    create_column_type_overrides = dict(column_type_overrides or {})
    create_auto_increment_primary_key = auto_increment_primary_key.strip()
    if (create_primary_key_columns or create_auto_increment_primary_key) and not (
        destination_provider == "postgres" and destination_create
    ):
        raise ValueError("New-table primary-key options apply only to new PostgreSQL tables.")

    if destination_provider == "postgres":
        destination_locator = postgres_table(destination_namespace, destination_object)
        final_destination_schema = destination_locator.schema_name
        if write_mode == "upsert":
            if destination_create:
                raise ValueError("Create the PostgreSQL table before configuring an upsert.")
            columns = [item.strip() for item in conflict_columns.split(",") if item.strip()]
            if not columns:
                raise ValueError(
                    "The selected PostgreSQL table needs a primary or unique key for upsert."
                )
            write_policy = PostgresUpsertPolicy(
                conflict_columns=columns,
                action="ignore" if upsert_action != "update" else "update",
                column_type_overrides=create_column_type_overrides,
            )
        elif write_mode == "replace":
            write_policy = PostgresReplacePolicy(
                schema_policy="recreate" if destination_create else "require_compatible",
                column_type_overrides=create_column_type_overrides,
                primary_key_columns=create_primary_key_columns,
                auto_increment_primary_key=create_auto_increment_primary_key,
            )
        else:
            write_policy = PostgresAppendPolicy(
                column_type_overrides=create_column_type_overrides,
                primary_key_columns=create_primary_key_columns,
                auto_increment_primary_key=create_auto_increment_primary_key,
            )
    elif destination_provider == "databricks":
        destination_locator = _require_databricks_locator(
            destination_namespace, destination_object, destination_locator
        )
        if not destination_locator.connection_generation or (
            not destination_create
            and not all(
                (
                    destination_locator.object_id,
                    destination_locator.schema_fingerprint,
                    destination_locator.sensitivity_fingerprint,
                )
            )
        ):
            raise ValueError(
                "Inspect the Databricks destination again before saving this pipeline."
            )
        final_destination_schema = (
            f"{destination_locator.catalog}.{destination_locator.schema_name}"
        )
        final_destination_table = destination_locator.table
        if destination_create:
            if write_mode not in {"create", "replace"}:
                raise ValueError("Choose Create for a new Databricks Delta table.")
            write_policy = DatabricksCreatePolicy(
                column_type_overrides=create_column_type_overrides
            )
        elif write_mode == "append":
            write_policy = DatabricksAppendPolicy(
                column_type_overrides=create_column_type_overrides
            )
        elif write_mode == "replace":
            write_policy = DatabricksReplacePolicy(
                column_type_overrides=create_column_type_overrides
            )
        else:
            raise ValueError("Create applies only to a new Databricks table.")
    else:
        if write_mode != "replace":
            raise ValueError("Foundry destinations support replace of a named file.")
        file_name = destination_object
        if not file_name.endswith(".parquet"):
            file_name = f"{file_name}.snappy.parquet"
        destination_locator = FoundryUploadLocator(
            dataset_rid=_require_rid(destination_namespace, "destination dataset"),
            branch=destination_branch or "master",
            file_name=file_name,
        )
        write_policy = FoundryReplaceFilePolicy(column_type_overrides=create_column_type_overrides)
        final_destination_schema = destination_locator.dataset_rid
        final_destination_table = destination_locator.file_name

    if destination_locator is None:
        raise ValueError("Choose a valid pipeline destination.")

    if locators_overlap(
        source_provider,
        source_locator,
        destination_provider,
        destination_locator,
    ):
        raise ValueError("Choose a destination object different from the source object.")
    parse_locator(source_locator.model_dump(by_alias=True))
    parse_locator(destination_locator.model_dump(by_alias=True))
    parse_write_policy(write_policy.model_dump())
    _ = dest_caps
    _ = require_catalog_provider(destination_provider)

    pipeline = None
    if pipeline_id:
        pipeline = db.scalar(
            select(PipelineDefinition).where(
                PipelineDefinition.id == pipeline_id,
                PipelineDefinition.user_id == user.id,
            )
        )
        if pipeline is None or pipeline.diagnostic_suite_id is not None:
            raise ValueError("That saved pipeline is no longer available.")
    event_type = "pipeline.updated" if pipeline else "pipeline.created"
    if pipeline is None:
        pipeline = PipelineDefinition(id=new_id(), user_id=user.id)
        db.add(pipeline)
    pipeline.name = normalized_name[:120]
    pipeline.source_provider = source_provider
    pipeline.source_schema = final_source_schema
    pipeline.source_table = final_source_table
    pipeline.source_dataset = final_source_table
    pipeline.source_upload_id = source_upload.id if source_upload is not None else None
    pipeline.destination_provider = destination_provider
    pipeline.destination_schema = final_destination_schema
    pipeline.destination_table = final_destination_table
    pipeline.destination_create = destination_create
    pipeline.write_mode = write_mode
    pipeline.definition_version = 5
    pipeline.source_locator_json = source_locator.model_dump_json(by_alias=True)
    pipeline.destination_locator_json = destination_locator.model_dump_json(by_alias=True)
    pipeline.write_policy_json = write_policy.model_dump_json()
    actions = guardrail_actions or []
    if len({(item.detector, item.column) for item in actions}) != len(actions):
        raise ValueError("Each detector and column can have only one sensitive-data action.")
    pipeline.guardrail_actions_json = json.dumps(
        [item.model_dump(mode="json") for item in actions], separators=(",", ":")
    )
    pipeline.legacy_unsupported = False
    record_event(
        db,
        event_type,
        request=request,
        actor=user,
        target=user,
        detail={
            "pipeline_id": pipeline.id,
            "source": f"{source_provider}:{final_source_schema}.{final_source_table}",
            "destination": f"{destination_provider}:{final_destination_schema}.{final_destination_table}",
            "destination_create": destination_create,
            "kept_sensitive_columns": sorted(
                item.column for item in actions if item.action == "keep"
            ),
        },
    )
    db.commit()
    db.refresh(pipeline)
    return pipeline


def _require_rid(value: str, label: str) -> str:
    if not _RID_PATTERN.fullmatch(value):
        raise ValueError(f"Enter a valid {label} RID.")
    return value


def _require_databricks_locator(
    namespace: str, table: str, locator: object
) -> DatabricksTableLocator:
    try:
        parts = json.loads(namespace)
    except (TypeError, ValueError):
        parts = []
    if (
        not isinstance(parts, list)
        or len(parts) != 3
        or not all(isinstance(item, str) and item for item in parts)
        or not table
        or not isinstance(locator, DatabricksTableLocator)
    ):
        raise ValueError("Choose a Databricks catalog, schema, and table.")
    workspace_id, catalog, schema = parts
    if (
        locator.workspace_id != workspace_id
        or locator.catalog != catalog
        or locator.schema_name != schema
        or locator.table != table
    ):
        raise ValueError("The selected Databricks table identity is stale. Select it again.")
    return locator


def locators_overlap(
    source_provider: str,
    source_locator: object,
    destination_provider: str,
    destination_locator: object,
) -> bool:
    """Return whether a route can read and write the same remote object."""

    if source_provider != destination_provider:
        return False
    if isinstance(source_locator, PostgresTableLocator) and isinstance(
        destination_locator, PostgresTableLocator
    ):
        return (
            source_locator.schema_name == destination_locator.schema_name
            and source_locator.table == destination_locator.table
        )
    if isinstance(source_locator, DatabricksTableLocator) and isinstance(
        destination_locator, DatabricksTableLocator
    ):
        return (
            source_locator.workspace_id == destination_locator.workspace_id
            and source_locator.catalog == destination_locator.catalog
            and source_locator.schema_name == destination_locator.schema_name
            and source_locator.table == destination_locator.table
            and (
                not source_locator.object_id
                or not destination_locator.object_id
                or source_locator.object_id == destination_locator.object_id
            )
        )
    if isinstance(source_locator, FoundryDatasetFilesLocator) and isinstance(
        destination_locator, FoundryUploadLocator
    ):
        if (
            source_locator.dataset_rid != destination_locator.dataset_rid
            or source_locator.branch != destination_locator.branch
        ):
            return False
        if source_locator.file_paths == "all_supported":
            return True
        return destination_locator.file_name in source_locator.file_paths
    return False
