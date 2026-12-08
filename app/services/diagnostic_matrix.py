"""Immutable plan admission and generated ordinary pipeline bindings for LD-6."""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import asdict
from datetime import timedelta
from typing import Any, cast

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings
from app.connectors.locators import parse_locator
from app.connectors.registry import route_allowed, writer_enabled
from app.domain.locators import CsvUploadLocator, DatabricksTableLocator, DefinitionSnapshot
from app.models import (
    LiveDiagnosticMatrixPlan,
    LiveDiagnosticPreview,
    LiveDiagnosticRun,
    PipelineDefinition,
    PipelineUpload,
    User,
    UserSecret,
    utcnow,
)
from app.services.csv_uploads import inspect_csv
from app.services.diagnostic_matrix_catalog import (
    PREFIX,
    PROVISION_CASES,
    SCENARIOS,
    SUITE,
    Scenario,
    scenario_for_check,
    selected_cases,
)
from app.services.diagnostic_scratch import (
    ScratchApproval,
    _application_database_fingerprint,
    _canonical_digest,
    _require_unheld_target,
    _resource_identity,
    allocate_destination,
    endpoint_fingerprint,
    scratch_approvals,
    validate_approved_locator,
)
from app.services.secret_crypto import CredentialEnvelope, CredentialEnvelopeError

SCENARIO_PREFIX = "route-matrix:"
PLAN_TTL = timedelta(minutes=20)


def is_matrix_preview(preview: LiveDiagnosticPreview) -> bool:
    return preview.scenario_id.startswith(SCENARIO_PREFIX)


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _admin(db: Session, owner: str) -> User:
    from app.services.live_diagnostics import _active_administrator

    user = _active_administrator(db, owner)
    if user is None:
        raise PermissionError("An active administrator is required.")
    return user


def _approval_digest(approval: ScratchApproval) -> str:
    return hashlib.sha256(approval.model_dump_json().encode()).hexdigest()


def _configured_enabled(settings: Settings, case: Scenario) -> bool:
    if "databricks" in (case.source, case.destination) and not settings.pipeline_enable_databricks:
        return False
    return bool(
        getattr(settings, f"pipeline_enable_{case.destination}_writer", False)
        and (
            case.destination != "databricks"
            or (
                settings.pipeline_databricks_metadata_visibility_verified
                and settings.pipeline_databricks_writer_live_acceptance_verified
            )
        )
    )


def _enabled(settings: Settings, case: Scenario) -> bool:
    return _configured_enabled(settings, case) and writer_enabled(
        case.destination, settings=settings
    )


def _connection(db: Session, settings: Settings, user_id: str, provider: str):
    stored = db.scalar(
        select(UserSecret)
        .where(UserSecret.user_id == user_id, UserSecret.provider == provider)
        .execution_options(populate_existing=True)
    )
    if stored is None:
        return None
    credentials = CredentialEnvelope.decrypt(settings, stored)
    if provider == "databricks":
        credentials["connection_generation"] = stored.updated_at.isoformat(timespec="microseconds")
    return stored, credentials


def _matching_approval(
    approvals: list[ScratchApproval], provider: str, credentials: dict[str, str]
):
    try:
        endpoint = endpoint_fingerprint(provider, credentials)
    except ValueError:
        return None
    return next(
        (
            item
            for item in approvals
            if item.provider == provider and item.endpoint_fingerprint == endpoint
        ),
        None,
    )


def _compute_matches(approval: ScratchApproval, credentials: dict[str, str]) -> bool:
    return approval.provider != "databricks" or all(
        approval.namespace[k] == credentials.get(k) for k in ("compute_kind", "compute_id")
    )


def _grant_reason(
    settings: Settings, case: Scenario, dest: ScratchApproval, src: ScratchApproval | None
) -> str:
    options = dest.matrix
    if (
        options is not None
        and options.source_only
        or not case.required_modes <= set(dest.write_modes)
    ):
        return "matrix_mode_unapproved"
    if (
        dest.provider == "postgres"
        and dest.endpoint_fingerprint == _application_database_fingerprint(settings)
    ):
        return "matrix_destination_unapproved"
    if (
        src is not None
        and src.provider == "postgres"
        and src.endpoint_fingerprint == _application_database_fingerprint(settings)
    ):
        return "matrix_source_unapproved"
    if case.mode == "recreate" and not (options and options.allow_recreate):
        return "matrix_mode_unapproved"
    if case.destination in {"mss", "mcscop"} and not (options and options.sibling):
        return "matrix_sibling_unapproved"
    if case.destination == "databricks" and not (
        options
        and options.staging_schema
        and options.staging_schema == settings.pipeline_databricks_staging_schema
        and options.staging_schema != f"{dest.namespace['catalog']}.{dest.namespace['schema']}"
    ):
        return "matrix_staging_unapproved"
    if case.source != "csv" and not (src and src.matrix and src.matrix.source_fixture):
        return "matrix_source_unapproved"
    return ""


def _limits(
    settings: Settings, case: Scenario, dest: ScratchApproval, src: ScratchApproval | None
) -> dict[str, int]:
    rows = min(dest.max_rows, src.max_rows if src else dest.max_rows)
    size = min(
        dest.max_bytes, src.max_bytes if src else dest.max_bytes, settings.pipeline_max_source_bytes
    )
    fixture_sets = (case.input_rows(), case.expected(), case.input_rows(seed=True))
    # PostgreSQL measures a conservative per-row overhead plus UTF-8 text.
    # Use the same bound for every typed fixture, including the combined output.
    typed_bytes = max(
        sum(
            64 + sum(len(value.encode("utf-8")) for value in row if isinstance(value, str))
            for row in fixture
        )
        for fixture in fixture_sets
    )
    required = max(typed_bytes, len(case.content()), len(case.content(seed=True)))
    if case.destination in {"mss", "mcscop"}:
        import io

        import polars as pl

        for seed in (False, True):
            types = {
                "integer": pl.Int64,
                "text": pl.String,
                "decimal": pl.Decimal(5, 2),
                "boolean": pl.Boolean,
            }
            schema = {
                name: types[kind]
                for name, kind in zip(case.columns(seed=seed), case.types(seed=seed), strict=True)
            }
            frame = pl.DataFrame(case.expected(seed=seed), schema=schema, orient="row")
            encoded = io.BytesIO()
            frame.write_parquet(encoded, compression="snappy")
            required = max(required, encoded.tell())
    if rows < max(map(len, fixture_sets)) or size < required:
        raise ValueError("The approved fixture limits are too small.")
    return {"rows": rows, "bytes": size}


def _preview_for_case(
    db: Session,
    *,
    user: User,
    settings: Settings,
    plan_id: str,
    case: Scenario,
    approvals: list[ScratchApproval],
    connections: dict,
    expires,
    startup: bool,
) -> tuple[LiveDiagnosticPreview | None, str]:
    if not _configured_enabled(settings, case):
        return None, "provider_disabled"
    if not route_allowed(case.source, case.destination):
        return None, "matrix_route_unsupported"
    if not _enabled(settings, case):
        return None, "provider_disabled"
    if not connections.get(case.destination) or (
        case.source != "csv" and not connections.get(case.source)
    ):
        return None, "credentials_not_configured"
    dsecret, dcredentials = connections[case.destination]
    dest = _matching_approval(approvals, case.destination, dcredentials)
    if dest is None or not _compute_matches(dest, dcredentials):
        return None, "matrix_destination_unapproved"
    ssecret = None
    src = None
    if case.source != "csv":
        ssecret, scredentials = connections[case.source]
        src = _matching_approval(approvals, case.source, scredentials)
        if src is None or not _compute_matches(src, scredentials):
            return None, "matrix_source_unapproved"
    reason = _grant_reason(settings, case, dest, src)
    if reason:
        return None, reason
    try:
        limits = _limits(settings, case, dest, src)
    except ValueError:
        return None, "fixture_limits_exceeded"
    preview_id = str(uuid.uuid5(uuid.UUID(plan_id), case.key))
    target = allocate_destination(dest, suite_id=preview_id, scenario="matrix-v1")
    validate_approved_locator(dest, role="destination", locator=target)
    identity = _resource_identity(dest.provider, target, dest.endpoint_fingerprint)
    from app.services.live_diagnostics import require_diagnostic_target_available

    try:
        _require_unheld_target(db, resource_identity=identity)
        require_diagnostic_target_available(
            db,
            user_id=user.id,
            provider=dest.provider,
            resource_identity=identity,
            destination_locator=target,
        )
    except ValueError:
        return None, "matrix_target_conflict"
    options = dest.matrix
    source_locator = src.matrix.source_fixture if src and src.matrix else None
    if src is not None and case.source == case.destination and source_locator == target:
        return None, "matrix_source_unapproved"
    if case.destination in {"mss", "mcscop"}:
        selectors = [source_locator, options.sibling if options else None]
        if any(
            isinstance(selector, dict)
            and selector.get("dataset_rid") == target["dataset_rid"]
            and selector.get("branch") == target["branch"]
            and isinstance(selector.get("file_paths"), list)
            and target["file_name"] in cast(list, selector["file_paths"])
            for selector in selectors
        ):
            return None, "matrix_destination_unapproved"
        sibling = options.sibling if options else None
        if (
            isinstance(source_locator, dict)
            and isinstance(sibling, dict)
            and source_locator.get("dataset_rid") == sibling.get("dataset_rid")
            and source_locator.get("branch") == sibling.get("branch")
            and set(cast(list, source_locator.get("file_paths", [])))
            & set(cast(list, sibling.get("file_paths", [])))
        ):
            # A RID/branch/file alias is disallowed even if two saved provider
            # slots have different labels or endpoints.
            return None, "matrix_source_unapproved"
    bindings = {
        "matrix_version": SUITE,
        "plan_id": plan_id,
        "case": case.key,
        "owner_id": user.id,
        "execution_mode": "demo" if settings.is_demo_mode else "live",
        "approval_id": dest.approval_id,
        "approval_digest": _approval_digest(dest),
        "endpoint_fingerprint": dest.endpoint_fingerprint,
        "destination_provider": dest.provider,
        "destination_secret_id": dsecret.id,
        "destination_revision": dsecret.updated_at.isoformat(),
        "destination_compute_id": dcredentials.get("compute_id", ""),
        "destination_compute_kind": dcredentials.get("compute_kind", ""),
        "databricks_staging_schema": options.staging_schema if options else "",
        "source_provider": case.source,
        "source_locator": source_locator,
        "source_approval_id": src.approval_id if src else None,
        "source_approval_digest": _approval_digest(src) if src else None,
        "source_endpoint_fingerprint": src.endpoint_fingerprint if src else None,
        "source_secret_id": ssecret.id if ssecret else None,
        "source_revision": ssecret.updated_at.isoformat() if ssecret else None,
        "target_locator": target,
        "limits": limits,
        "cleanup": dest.cleanup,
        "startup": startup,
        "fixture": "ld3-synthetic-v1",
        "sibling": options.sibling if options else None,
    }
    preview = LiveDiagnosticPreview(
        id=preview_id,
        user_id=user.id,
        approval_id=dest.approval_id,
        approval_digest=bindings["approval_digest"],
        scenario_id=SCENARIO_PREFIX + case.key.removeprefix(PREFIX),
        submission_key=preview_id,
        request_digest=_canonical_digest(bindings),
        provider=case.destination,
        bindings_json=_json(bindings),
        target_locator_json=_json(target),
        resource_identity=identity,
        preflight_json='{"status":"deferred"}',
        preview_digest=_canonical_digest(
            {"bindings": bindings, "target": target, "preflight": {"status": "deferred"}}
        ),
        status="previewed",
        expires_at=expires,
    )
    db.add(preview)
    return preview, ""


def _provision_binding(settings: Settings, *, provider: str, connection, approvals, plan_id: str):
    from app.connectors.registry import capabilities_for
    from app.services.foundry_datasets import normalize_dataset_name, validate_parent_folder_rid

    if not getattr(settings, f"pipeline_enable_{provider}_writer", False) or not writer_enabled(
        provider, settings=settings
    ):
        return None, "provider_disabled"
    if not capabilities_for(provider).dataset_creation:
        return None, "matrix_route_unsupported"
    if connection is None:
        return None, "credentials_not_configured"
    secret, creds = connection
    approval = _matching_approval(approvals, provider, creds)
    if (
        approval is None
        or approval.matrix is None
        or approval.matrix.source_only
        or not approval.matrix.parent_folder
        or "create" not in approval.write_modes
    ):
        return None, "matrix_folder_unapproved"
    name = normalize_dataset_name(
        "dm_diag_" + hashlib.sha256(f"{plan_id}:{provider}:dataset".encode()).hexdigest()[:24]
    )
    return {
        "provider": provider,
        "approval_id": approval.approval_id,
        "approval_digest": _approval_digest(approval),
        "endpoint_fingerprint": approval.endpoint_fingerprint,
        "secret_id": secret.id,
        "revision": secret.updated_at.isoformat(),
        "parent_folder": validate_parent_folder_rid(approval.matrix.parent_folder),
        "name": name,
    }, ""


def require_provision_binding(
    db: Session, *, plan: LiveDiagnosticMatrixPlan, settings: Settings, key: str
) -> dict:
    _admin(db, plan.user_id)
    provider = PROVISION_CASES[key]
    manifest = plan_manifest(plan)
    if manifest["mode"] != ("demo" if settings.is_demo_mode else "live"):
        raise ValueError("The deployment mode changed.")
    item = next(item for item in manifest["provision"] if item["key"] == key)
    if item["status"] != "pending":
        raise ValueError("The dataset creation was not approved in this plan.")
    actual, reason = _provision_binding(
        settings,
        provider=provider,
        connection=_connection(db, settings, plan.user_id, provider),
        approvals=scratch_approvals(settings),
        plan_id=plan.id,
    )
    if reason or actual != item["binding"]:
        raise ValueError("The approved folder or saved connection changed.")
    return item["binding"]


def create_matrix_plan(
    db: Session,
    *,
    user: User,
    settings: Settings,
    submission_key: str,
    selection: str,
    reference: str = "",
    subset: tuple[str, ...] = (),
    startup: bool = False,
    provision: tuple[str, ...] = (),
) -> LiveDiagnosticMatrixPlan:
    _admin(db, user.id)
    if str(uuid.UUID(submission_key)) != submission_key:
        raise ValueError("The matrix submission key is invalid.")
    from app.services.diagnostic_matrix_catalog import DESTINATIONS

    if reference and reference not in DESTINATIONS:
        raise ValueError("Select a supported reference destination.")
    selected = selected_cases(selection, reference, subset)
    if len(set(provision)) != len(provision) or not set(provision) <= set(PROVISION_CASES.values()):
        raise ValueError("Select only the supported optional provisioning cases.")
    request_digest = _canonical_digest(
        {
            "selection": selection,
            "reference": reference,
            "selected": sorted(selected),
            "startup": startup,
            "provision": sorted(provision),
        }
    )
    existing = db.scalar(
        select(LiveDiagnosticMatrixPlan).where(
            LiveDiagnosticMatrixPlan.user_id == user.id,
            LiveDiagnosticMatrixPlan.submission_key == submission_key,
        )
    )
    if existing is not None:
        if existing.request_digest != request_digest:
            raise ValueError("This submission key was used for a different plan.")
        return existing
    plan_id = str(uuid.uuid4())
    expires = utcnow() + PLAN_TTL
    approvals = scratch_approvals(settings)
    connections: dict[str, Any] = {}
    providers = {
        p for key in selected for p in (SCENARIOS[key].source, SCENARIOS[key].destination)
    } - {"csv"}
    providers.update(provision)
    for provider in providers:
        try:
            connections[provider] = _connection(db, settings, user.id, provider)
        except (CredentialEnvelopeError, ValueError):
            connections[provider] = None
    cases = []
    for case in SCENARIOS.values():
        if case.key not in selected:
            cases.append({"key": case.key, "status": "skipped", "code": "matrix_case_unselected"})
            continue
        preview, reason = _preview_for_case(
            db,
            user=user,
            settings=settings,
            plan_id=plan_id,
            case=case,
            approvals=approvals,
            connections=connections,
            expires=expires,
            startup=startup,
        )
        if preview is None:
            cases.append(
                {
                    "key": case.key,
                    "status": "blocked" if reason != "provider_disabled" else "disabled",
                    "code": reason,
                }
            )
        else:
            cases.append(
                {
                    "key": case.key,
                    "status": "pending",
                    "preview_id": preview.id,
                    "preview_digest": preview.preview_digest,
                }
            )
    provisions = []
    for key, provider in PROVISION_CASES.items():
        if provider not in provision:
            provisions.append({"key": key, "status": "skipped", "code": "matrix_case_unselected"})
            continue
        binding, reason = _provision_binding(
            settings,
            provider=provider,
            connection=connections.get(provider),
            approvals=approvals,
            plan_id=plan_id,
        )
        provisions.append(
            {"key": key, "status": "pending", "binding": binding}
            if binding
            else {
                "key": key,
                "status": "blocked" if reason != "provider_disabled" else "disabled",
                "code": reason,
            }
        )
    manifest = {
        "version": SUITE,
        "owner_id": user.id,
        "selection": selection,
        "reference": reference,
        "mode": "demo" if settings.is_demo_mode else "live",
        "startup": startup,
        "cases": cases,
        "provision": provisions,
    }
    plan = LiveDiagnosticMatrixPlan(
        id=plan_id,
        user_id=user.id,
        submission_key=submission_key,
        plan_json=_json(manifest),
        plan_digest=_canonical_digest(manifest),
        request_digest=request_digest,
        status="previewed",
        expires_at=expires,
    )
    db.add(plan)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.scalar(
            select(LiveDiagnosticMatrixPlan).where(
                LiveDiagnosticMatrixPlan.user_id == user.id,
                LiveDiagnosticMatrixPlan.submission_key == submission_key,
            )
        )
        if existing is not None and existing.request_digest == request_digest:
            return existing
        raise ValueError("The matrix plan conflicts with another request.") from None
    return plan


def owned_plan(
    db: Session, *, user_id: str, plan_id: str, lock: bool = False
) -> LiveDiagnosticMatrixPlan:
    query = (
        select(LiveDiagnosticMatrixPlan)
        .where(LiveDiagnosticMatrixPlan.id == plan_id, LiveDiagnosticMatrixPlan.user_id == user_id)
        .execution_options(populate_existing=True)
    )
    plan = db.scalar(query.with_for_update() if lock else query)
    if plan is None:
        raise LookupError("The diagnostic matrix plan was not found.")
    plan_manifest(plan)
    return plan


def plan_manifest(plan: LiveDiagnosticMatrixPlan) -> dict:
    data = json.loads(plan.plan_json)
    if (
        not isinstance(data, dict)
        or data.get("version") != SUITE
        or data.get("owner_id") != plan.user_id
        or _canonical_digest(data) != plan.plan_digest
        or data.get("selection") not in ("full", "fanout", "remote")
        or data.get("mode") not in ("demo", "live")
        or type(data.get("startup")) is not bool
    ):
        raise ValueError("The saved diagnostic matrix plan is invalid.")
    for field, expected_keys in (("cases", list(SCENARIOS)), ("provision", list(PROVISION_CASES))):
        items = data.get(field)
        if (
            not isinstance(items, list)
            or any(not isinstance(item, dict) for item in items)
            or [item.get("key") for item in items] != expected_keys
        ):
            raise ValueError("The saved diagnostic matrix case catalog changed.")
        for item in items:
            status = item.get("status")
            if status not in ("pending", "skipped", "blocked", "disabled"):
                raise ValueError("The saved diagnostic matrix case state is invalid.")
            if status == "pending":
                if field == "cases" and not all(
                    isinstance(item.get(key), str) for key in ("preview_id", "preview_digest")
                ):
                    raise ValueError("The saved diagnostic matrix case membership is invalid.")
                if field == "provision" and not isinstance(item.get("binding"), dict):
                    raise ValueError("The dataset creation binding is invalid.")
            elif not isinstance(item.get("code"), str):
                raise ValueError("The saved diagnostic matrix outcome has no reason.")
    return data


def _preview_member(
    plan: LiveDiagnosticMatrixPlan, preview: LiveDiagnosticPreview, case: Scenario
) -> bool:
    return any(
        item["key"] == case.key
        and item["status"] == "pending"
        and item.get("preview_id") == preview.id
        and item.get("preview_digest") == preview.preview_digest
        for item in plan_manifest(plan)["cases"]
    )


def require_matrix_preview(
    db: Session,
    *,
    preview: LiveDiagnosticPreview,
    user_id: str,
    settings: Settings,
    allow_expired_linked_run: bool = False,
) -> LiveDiagnosticPreview:
    _admin(db, user_id)
    bindings = json.loads(preview.bindings_json)
    case, seed = scenario_for_check(bindings["case"])
    if seed:
        raise ValueError("A case preview cannot be a seed phase.")
    plan = owned_plan(db, user_id=user_id, plan_id=bindings["plan_id"])
    manifest = plan_manifest(plan)
    target = json.loads(preview.target_locator_json)
    if (
        preview.status not in {"previewed", "accepted"}
        or preview.user_id != user_id
        or (
            preview.expires_at <= utcnow()
            and not (allow_expired_linked_run and preview.accepted_suite_id)
        )
        or not _preview_member(plan, preview, case)
        or preview.scenario_id != SCENARIO_PREFIX + case.key.removeprefix(PREFIX)
        or preview.request_digest != _canonical_digest(bindings)
        or preview.preview_digest
        != _canonical_digest(
            {
                "bindings": bindings,
                "target": target,
                "preflight": json.loads(preview.preflight_json),
            }
        )
        or bindings.get("matrix_version") != SUITE
        or bindings.get("owner_id") != user_id
        or bindings.get("target_locator") != target
        or bindings.get("startup") != manifest["startup"]
        or bindings.get("execution_mode") != manifest["mode"]
        or manifest["mode"] != ("demo" if settings.is_demo_mode else "live")
        or bindings.get("source_provider") != case.source
        or bindings.get("destination_provider") != case.destination
        or case.destination != preview.provider
        or not route_allowed(case.source, case.destination)
        or not _enabled(settings, case)
    ):
        raise ValueError("The approved matrix case no longer matches the saved plan.")
    approvals = {item.approval_id: item for item in scratch_approvals(settings)}
    dest = approvals.get(preview.approval_id)
    src = approvals.get(bindings.get("source_approval_id"))
    if (
        dest is None
        or dest.provider != case.destination
        or _approval_digest(dest) != preview.approval_digest
        or preview.approval_digest != bindings.get("approval_digest")
        or bindings.get("endpoint_fingerprint") != dest.endpoint_fingerprint
        or (
            case.source != "csv"
            and (
                src is None
                or src.provider != case.source
                or _approval_digest(src) != bindings.get("source_approval_digest")
                or src.endpoint_fingerprint != bindings.get("source_endpoint_fingerprint")
            )
        )
    ):
        raise ValueError("A matrix source or destination approval changed.")
    if _grant_reason(settings, case, dest, src) or bindings.get("limits") != _limits(
        settings, case, dest, src
    ):
        raise ValueError("The matrix policy or limits changed.")
    if target != allocate_destination(dest, suite_id=preview.id, scenario="matrix-v1"):
        raise ValueError("The matrix target was changed.")
    validate_approved_locator(dest, role="destination", locator=target)
    if preview.resource_identity != _resource_identity(
        dest.provider, target, dest.endpoint_fingerprint
    ):
        raise ValueError("The matrix target reservation changed.")
    if src is not None:
        if src.matrix is None or src.matrix.source_fixture != bindings.get("source_locator"):
            raise ValueError("The matrix source fixture changed.")
        validate_approved_locator(src, role="source", locator=bindings["source_locator"])
    for slot, approval in (("destination", dest), ("source", src)):
        if approval is None:
            continue
        saved = db.execute(
            select(UserSecret.id, UserSecret.updated_at).where(
                UserSecret.user_id == user_id, UserSecret.provider == approval.provider
            )
        ).one_or_none()
        if (
            saved is None
            or saved.id != bindings.get(f"{slot}_secret_id")
            or saved.updated_at.isoformat() != bindings.get(f"{slot}_revision")
        ):
            raise ValueError("A saved connection changed after the plan was created.")
    if (
        preview.accepted_suite_id is not None
        and plan.accepted_suite_id != preview.accepted_suite_id
    ):
        raise ValueError("The matrix preview belongs to another suite.")
    return preview


def accept_matrix_plan(
    db: Session, *, user_id: str, settings: Settings, plan_id: str
) -> LiveDiagnosticMatrixPlan:
    _admin(db, user_id)
    plan = owned_plan(db, user_id=user_id, plan_id=plan_id, lock=True)
    if plan.status == "launched":
        return plan
    if plan.expires_at <= utcnow() or plan.status not in {"previewed", "accepted"}:
        raise ValueError("This matrix plan expired. Preview a new plan.")
    for item in plan_manifest(plan)["cases"]:
        if item["status"] == "pending":
            preview = db.get(LiveDiagnosticPreview, item["preview_id"])
            if preview is None:
                raise ValueError("A case preview is no longer available.")
            require_matrix_preview(db, preview=preview, user_id=user_id, settings=settings)
            preview.status = "accepted"
    for item in plan_manifest(plan)["provision"]:
        if item["status"] == "pending":
            require_provision_binding(db, plan=plan, settings=settings, key=item["key"])
    plan.status = "accepted"
    db.commit()
    return plan


def launch_matrix_plan(
    db: Session, *, user: User, settings: Settings, plan_id: str
) -> LiveDiagnosticRun:
    from app.services.diagnostic_reports import report_gates
    from app.services.live_diagnostics import (
        APP_VERSION,
        RUN_DEADLINE,
        DiagnosticRunBusy,
        reconcile_stale_diagnostic_runs,
    )

    _admin(db, user.id)
    reconcile_stale_diagnostic_runs(db)
    plan = owned_plan(db, user_id=user.id, plan_id=plan_id, lock=True)
    if plan.status == "launched":
        existing = (
            db.get(LiveDiagnosticRun, plan.accepted_suite_id) if plan.accepted_suite_id else None
        )
        if (
            existing is None
            or existing.approval_digest != plan.plan_digest
            or existing.user_id != user.id
        ):
            raise ValueError("The original matrix suite is no longer available.")
        return existing
    if plan.status != "accepted" or plan.expires_at <= utcnow():
        raise ValueError("Accept a current matrix plan before launching.")
    manifest = plan_manifest(plan)
    if manifest["mode"] != ("demo" if settings.is_demo_mode else "live"):
        raise ValueError("The deployment mode changed.")
    checks = [
        {
            "key": "deployment.database",
            "label": "Application database",
            "status": "pending",
            "report_gates": report_gates(settings),
        },
        {"key": "deployment.spool", "label": "Private transfer storage", "status": "pending"},
        {"key": "deployment.schema", "label": "Database schema", "status": "pending"},
    ]
    previews: list[LiveDiagnosticPreview] = []
    for item in manifest["cases"]:
        case = SCENARIOS[item["key"]]
        if item["status"] == "pending":
            preview = db.get(LiveDiagnosticPreview, item["preview_id"])
            if preview is None or preview.status != "accepted" or preview.accepted_suite_id:
                raise ValueError("An accepted case preview is no longer available.")
            require_matrix_preview(db, preview=preview, user_id=user.id, settings=settings)
            previews.append(preview)
            if case.seed:
                checks.append(
                    {
                        "key": case.key + ".seed",
                        "label": case.label + " — seed",
                        "status": "pending",
                    }
                )
        checks.append(
            {
                "key": case.key,
                "label": case.label,
                "status": item["status"],
                **({"code": item["code"]} if "code" in item else {}),
            }
        )
    if any(
        row["status"] == "pending"
        and "databricks" in (SCENARIOS[row["key"]].source, SCENARIOS[row["key"]].destination)
        for row in manifest["cases"]
    ):
        checks.insert(
            3,
            {
                "key": "databricks.compute",
                "label": "Databricks compute readiness",
                "status": "pending",
            },
        )
        checks.insert(
            4,
            {
                "key": "databricks.catalog",
                "label": "Databricks SQL endpoint and catalog access",
                "status": "pending",
            },
        )
    from app.services.diagnostic_matrix_catalog import REPORT_CASE_LABELS

    for item in manifest["provision"]:
        if item["status"] == "pending":
            require_provision_binding(db, plan=plan, settings=settings, key=item["key"])
        checks.append(
            {
                "key": item["key"],
                "label": REPORT_CASE_LABELS[item["key"]],
                "status": item["status"],
                **({"code": item["code"]} if "code" in item else {}),
            }
        )
    if len(checks) > 256:
        raise ValueError("The plan exceeds the diagnostic evidence budget.")
    from app.services.submission_admission import require_new_submission

    require_new_submission(db)
    run = LiveDiagnosticRun(
        id=str(uuid.uuid4()),
        user_id=user.id,
        app_version=APP_VERSION,
        mode=manifest["mode"],
        suite_version=SUITE,
        submission_key=f"matrix:{plan.id}",
        status="queued",
        active_slot="deployment",
        deadline_at=utcnow() + RUN_DEADLINE,
        approval_digest=plan.plan_digest,
        credential_bindings_json=_json({"plan_id": plan.id, "plan_digest": plan.plan_digest}),
        checks_json=_json(checks),
    )
    db.add(run)
    try:
        db.flush()
        for preview in previews:
            preview.accepted_suite_id = run.id
        plan.accepted_suite_id = run.id
        plan.status = "launched"
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.scalar(
            select(LiveDiagnosticRun).where(
                LiveDiagnosticRun.user_id == user.id,
                LiveDiagnosticRun.submission_key == f"matrix:{plan_id}",
            )
        )
        if existing is not None and existing.approval_digest == plan.plan_digest:
            return existing
        raise DiagnosticRunBusy() from None
    return run


def preview_for_phase(
    db: Session, run: LiveDiagnosticRun, check_key: str, settings: Settings
) -> LiveDiagnosticPreview:
    case, _ = scenario_for_check(check_key)
    authority = json.loads(run.credential_bindings_json)
    plan = owned_plan(db, user_id=run.user_id, plan_id=authority["plan_id"])
    if (
        run.suite_version != SUITE
        or plan.status != "launched"
        or plan.accepted_suite_id != run.id
        or authority["plan_digest"] != plan.plan_digest
        or run.approval_digest != plan.plan_digest
    ):
        raise ValueError("The diagnostic matrix suite binding changed.")
    item = next(item for item in plan_manifest(plan)["cases"] if item["key"] == case.key)
    preview = (
        db.get(LiveDiagnosticPreview, item.get("preview_id")) if item.get("preview_id") else None
    )
    if preview is None or preview.status != "accepted" or preview.accepted_suite_id != run.id:
        raise ValueError("The accepted matrix case preview is unavailable.")
    return require_matrix_preview(
        db, preview=preview, user_id=run.user_id, settings=settings, allow_expired_linked_run=True
    )


def phase_id(suite_id: str, check_key: str, kind: str) -> str:
    return str(uuid.uuid5(uuid.UUID(suite_id), f"{check_key}:{kind}:v1"))


def _upload_fields(run: LiveDiagnosticRun, check: str, case: Scenario, seed: bool) -> dict:
    content = case.content(seed=seed)
    filename = "diagnostic-matrix-v1.csv"
    inspected = inspect_csv(filename, content)
    if tuple(col.name for col in inspected.columns) != case.columns(seed=seed) or tuple(
        col.inferred_type for col in inspected.columns
    ) != case.types(seed=seed):
        raise ValueError("The fixed matrix fixture schema changed.")
    profile = json.dumps(
        {
            "delimiter": inspected.delimiter,
            "quote_char": inspected.quote_char,
            "skip_initial_space": inspected.skip_initial_space,
            "columns": [asdict(col) for col in inspected.columns],
        },
        separators=(",", ":"),
    )
    return dict(
        user_id=run.user_id,
        filename=filename,
        storage_key=f"diagnostic-smoke:{run.id}",
        content_type="text/csv",
        size_bytes=len(content),
        row_count=len(case.input_rows(seed=seed)),
        column_count=len(case.columns(seed=seed)),
        checksum_sha256=hashlib.sha256(content).hexdigest(),
        content=content,
        columns_json=profile,
    )


def fixture_locator(
    db: Session, run: LiveDiagnosticRun, check: str, *, create: bool = False
) -> CsvUploadLocator:
    case, seed = scenario_for_check(check)
    fields = _upload_fields(run, check, case, seed)
    upload_id = phase_id(run.id, check, "upload")
    upload = db.get(PipelineUpload, upload_id)
    if upload is None and create:
        upload = PipelineUpload(id=upload_id, **fields)
        db.add(upload)
        db.flush()
    if upload is None or any(getattr(upload, key) != value for key, value in fields.items()):
        raise ValueError("The generated matrix CSV fixture changed.")
    return CsvUploadLocator(upload_id=upload_id, checksum_sha256=fields["checksum_sha256"])


def _locator_identity(locator) -> dict:
    if isinstance(locator, DatabricksTableLocator):
        return locator.model_dump(
            mode="json",
            by_alias=True,
            exclude={
                "object_id",
                "connection_generation",
                "schema_fingerprint",
                "sensitivity_fingerprint",
            },
        )
    return locator.model_dump(mode="json", by_alias=True)


def _generation_matches(locator, revision: str | None) -> bool:
    if not isinstance(locator, DatabricksTableLocator):
        return True
    if revision is None:
        return False
    from datetime import datetime

    return locator.connection_generation == datetime.fromisoformat(revision).isoformat(
        timespec="microseconds"
    )


def validate_phase(
    db: Session,
    *,
    run: LiveDiagnosticRun,
    check: str,
    preview: LiveDiagnosticPreview,
    definition: PipelineDefinition,
    settings: Settings,
    snapshot: DefinitionSnapshot | None = None,
) -> None:
    from app.services.pipeline_runs import snapshot_from_definition

    case, seed = scenario_for_check(check)
    current = preview_for_phase(db, run, check, settings)
    if current.id != preview.id:
        raise ValueError("The matrix child does not match its accepted case.")
    actual = snapshot_from_definition(definition)
    bindings = json.loads(preview.bindings_json)
    source = "csv" if seed else case.source
    if (
        definition.id != phase_id(run.id, check, "definition")
        or definition.user_id != run.user_id
        or definition.diagnostic_suite_id != run.id
        or definition.diagnostic_check_key != check
        or definition.destination_create != (seed or not case.seed)
        or definition.write_mode
        != (
            "replace"
            if case.destination == "postgres" and (seed or not case.seed)
            else "create"
            if case.destination == "databricks" and seed
            else case.write_mode
        )
        or actual.source_provider != source
        or actual.destination_provider != case.destination
        or actual.guardrail_actions
        or actual.write_policy != case.policy(seed=seed)
        or _locator_identity(actual.destination) != bindings["target_locator"]
        or not _generation_matches(actual.destination, bindings["destination_revision"])
        or (snapshot is not None and snapshot != actual)
    ):
        raise ValueError("The generated matrix pipeline policy or destination changed.")
    if source == "csv":
        expected = fixture_locator(db, run, check)
        if actual.source != expected or actual.source_upload_id != expected.upload_id:
            raise ValueError("The generated matrix pipeline CSV changed.")
    elif (
        _locator_identity(actual.source) != bindings["source_locator"]
        or actual.source_upload_id is not None
        or not _generation_matches(actual.source, bindings["source_revision"])
    ):
        raise ValueError("The approved remote matrix fixture changed.")


def materialize_phase(
    db: Session,
    *,
    run: LiveDiagnosticRun,
    preview: LiveDiagnosticPreview,
    check: str,
    settings: Settings,
    catalog,
) -> PipelineDefinition:
    case, seed = scenario_for_check(check)
    existing = db.get(PipelineDefinition, phase_id(run.id, check, "definition"))
    if existing is not None:
        validate_phase(
            db, run=run, check=check, preview=preview, definition=existing, settings=settings
        )
        return existing
    bindings = json.loads(preview.bindings_json)
    source_provider = "csv" if seed else case.source
    source = (
        fixture_locator(db, run, check, create=True)
        if source_provider == "csv"
        else parse_locator(bindings["source_locator"])
    )
    target = parse_locator(bindings["target_locator"])
    for slot, locator in (("source", source), ("destination", target)):
        if isinstance(locator, DatabricksTableLocator):
            namespace = _json([locator.workspace_id, locator.catalog, locator.schema_name])
            enriched = catalog.databricks_locator(
                namespace, locator.table, inspect=slot == "source" or (not seed and case.seed)
            )
            if slot == "source":
                source = enriched
            else:
                target = enriched
    policy = case.policy(seed=seed)
    definition = PipelineDefinition(
        id=phase_id(run.id, check, "definition"),
        user_id=run.user_id,
        name=case.label + (" — seed" if seed else ""),
        source_provider=source_provider,
        source_dataset="",
        source_schema=str(getattr(source, "schema_name", "")),
        source_table=str(getattr(source, "table", "")),
        source_upload_id=source.upload_id if isinstance(source, CsvUploadLocator) else None,
        destination_provider=case.destination,
        destination_schema=str(getattr(target, "schema_name", "")),
        destination_table=str(getattr(target, "table", getattr(target, "file_name", ""))),
        destination_create=seed or not case.seed,
        write_mode=(
            "replace"
            if case.destination == "postgres" and (seed or not case.seed)
            else "create"
            if case.destination == "databricks" and seed
            else case.write_mode
        ),
        definition_version=5,
        source_locator_json=source.model_dump_json(by_alias=True),
        destination_locator_json=target.model_dump_json(by_alias=True),
        write_policy_json=policy.model_dump_json(),
        diagnostic_suite_id=run.id,
        diagnostic_check_key=check,
    )
    db.add(definition)
    db.flush()
    validate_phase(
        db, run=run, check=check, preview=preview, definition=definition, settings=settings
    )
    db.commit()
    return definition
