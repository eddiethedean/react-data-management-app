"""Administrator live connection diagnostics page and actions."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC
from typing import Annotated, Literal

from fastapi import Form as FormField
from fastapi import HTTPException, Request, status
from fastapi.responses import PlainTextResponse, RedirectResponse
from hedron import Badge, Button, Form, Hedron, HedronRouter, Inline, OobUpdate, Stack, Text, html
from hedron.htmx import is_htmx_request
from hedron_core import NodeLike
from starlette.responses import Response

from app.dependencies import AdminAuth, DbSession, RequireCsrf, SettingsDep
from app.models import LiveDiagnosticPreview, LiveDiagnosticRun, utcnow
from app.services.diagnostic_reports import (
    REPORT_LABELS,
    REPORT_MESSAGES,
    child_display_facts,
    report_schema_revision,
    smoke_readback_summary,
    verified_child_runs,
)
from app.services.diagnostic_scratch import (
    cleanup_tracked_resource,
    create_scratch_preview,
    require_current_preview,
    scratch_approvals,
)
from app.services.live_diagnostics import (
    DiagnosticRunBusy,
    active_diagnostic_run,
    create_diagnostic_run,
    deployment_diagnostic_run,
    diagnostic_check_counts,
    diagnostic_checks_for_display,
    diagnostic_run_status,
    format_readiness_report,
    list_diagnostic_resources,
    list_diagnostic_runs,
    owned_diagnostic_run,
    reconcile_stale_diagnostic_runs,
    request_diagnostic_cancel,
    resolve_diagnostic_resource,
)
from app.services.secrets import decrypt_user_credentials_for_run_with_revision
from app.ui.design_system import surface_card
from app.ui.forms import csrf_hidden
from app.ui.http import render_authenticated_view
from app.ui.layout import INDICATOR, page_heading
from app.ui.regions import (
    DIAGNOSTIC_ANNOUNCEMENT,
    DIAGNOSTIC_CHECKS,
    DIAGNOSTIC_CONTROL,
    DIAGNOSTIC_HISTORY,
    DIAGNOSTIC_RESOURCES,
    DIAGNOSTIC_RUN,
    MAIN_PANEL,
    REQUEST_FEEDBACK,
    SIDE_NAV,
    TOAST_HOST,
)
from app.ui.urls import form_action, hx_attrs, page_href, redirect_path

_STATUS_TONES: dict[str, Literal["neutral", "info", "success", "warning", "danger"]] = {
    "passed": "success",
    "succeeded": "success",
    "running": "info",
    "queued": "info",
    "waiting_child": "info",
    "missing": "warning",
    "disabled": "warning",
    "blocked": "warning",
    "failed": "danger",
    "completed_with_failures": "danger",
    "completed_with_gaps": "warning",
    "interrupted": "warning",
    "cancelled": "warning",
    "skipped": "warning",
}


def _scratch_setup(request: Request, settings, preview, *, csrf_token: str):
    approvals = scratch_approvals(settings)
    if not approvals:
        return surface_card(
            Stack(
                Text("Approved diagnostic scratch connections"),
                Text(
                    "No scratch mapping is configured. An operator must add a valid "
                    "DIAGNOSTIC_SCRATCH_APPROVALS manifest before an administrator can preview a transfer."
                ),
                gap="sm",
            )
        )
    choices = [
        html.option(
            f"{item.approval_id} · {item.provider} · {item.cleanup} cleanup",
            value=item.approval_id,
        )
        for item in approvals
    ]
    children = [
        Text("Preview an approved diagnostic target"),
        Text(
            "This preview uses the built-in synthetic CSV fixture and allocates a unique target "
            "inside an operator-approved namespace. Previewing does not write data or start compute. "
            "Only the approved PostgreSQL smoke scenario can currently be launched."
        ),
        Form(
            csrf_hidden(csrf_token),
            html.input(
                type="hidden",
                name="submission_key",
                value=str(uuid.uuid4()),
            ),
            html.label("Approved destination", for_="diagnostic-scratch-approval"),
            html.select(
                *choices, id="diagnostic-scratch-approval", name="approval_id", required=True
            ),
            Button("Create preview", type="submit", variant="secondary"),
            action=form_action(request, "/admin/diagnostics/scratch/preview"),
            method="post",
        ),
    ]
    if preview is not None:
        try:
            target = json.loads(preview.target_locator_json)
            bindings = json.loads(preview.bindings_json)
            preflight = json.loads(preview.preflight_json)
        except (TypeError, ValueError):
            target = {}
            bindings = {}
            preflight = {}
        if preview.provider == "postgres":
            target_label = f"{target.get('schema', '')}.{target.get('table', '')}"
            staging_label = (
                f"PostgreSQL temporary table dm_stage_<run-id> in {target.get('schema', '')}; "
                "removed with the transfer transaction."
            )
        elif preview.provider in {"mss", "mcscop"}:
            target_label = (
                f"dataset {target.get('dataset_rid', '')} · branch {target.get('branch', '')} · "
                f"file {target.get('file_name', '')}"
            )
            staging_label = "Temporary Parquet file in the deployment's private transfer spool."
        else:
            target_label = (
                f"{target.get('catalog', '')}.{target.get('schema', '')}.{target.get('table', '')} "
                f"· workspace {target.get('workspace_id', '')}"
            )
            staging_label = (
                f"Private staging schema {settings.pipeline_databricks_staging_schema} · "
                "table data_mover_<run-id>."
            )
        source = bindings.get("source_locator", {})
        if isinstance(source, dict) and source.get("fixture_id") == "ld3-synthetic-v1":
            source_label = (
                f"Built-in CSV fixture {source.get('fixture_id')} · version {source.get('version')}"
            )
        else:
            source_label = f"Approved {bindings.get('source_provider', 'source')} fixture"
        limits = bindings.get("limits", {})
        rows = limits.get("rows", "unknown") if isinstance(limits, dict) else "unknown"
        byte_limit = limits.get("bytes", "unknown") if isinstance(limits, dict) else "unknown"
        permission = preflight.get("write_permission", {})
        permission_status = (
            permission.get("status", "not checked")
            if isinstance(permission, dict)
            else "not checked"
        )
        if permission_status == "passed":
            permission_label = "Scratch namespace create permission: verified without writing."
        elif permission_status == "failed":
            permission_label = "Scratch namespace create permission: failed."
        else:
            permission_label = (
                "Scratch write permission: not tested. The transfer checks it when it writes."
            )
        check_labels = []
        for name in (
            "connection",
            "compute",
            "namespace",
            "staging",
            "target",
            "write_permission",
            *(("fixture",) if "fixture" in preflight else ()),
        ):
            value = preflight.get(name, {})
            if isinstance(value, dict):
                status_value = str(value.get("status", "not checked")).replace("_", " ")
                code = value.get("code")
                check_labels.append(
                    f"{name.replace('_', ' ').title()}: {status_value}"
                    + (f" ({code})" if code else "")
                )
        compute = (
            f"{bindings.get('destination_compute_kind', '')} · "
            f"{bindings.get('destination_compute_id', '')}"
            if preview.provider == "databricks"
            else "No compute is started by previewing."
        )
        children.extend(
            [
                Text(f"Preview status: {preview.status}"),
                Text(f"Scenario: {preview.scenario_id}"),
                Text(f"Source: {source_label}"),
                *(
                    [Text("Expected fixture: 6 synthetic rows and exact typed values.")]
                    if preview.provider == "postgres" and "fixture_manifest" in bindings
                    else []
                ),
                Text(f"Approved target: {target_label}"),
                Text("Write mode: create a new scratch target."),
                Text(f"Transfer limit: {rows} rows and {byte_limit} bytes."),
                Text(f"Staging: {staging_label}"),
                Text(f"Cleanup: {bindings.get('cleanup', 'unknown')}"),
                Text(f"Compute: {compute}"),
                Text(permission_label),
                Text("Read-only checks: " + " · ".join(check_labels)),
                *(
                    [
                        Text(
                            "Acceptance is unavailable because the connection, namespace, "
                            "or target checks did not pass."
                        )
                    ]
                    if preview.status == "blocked"
                    else []
                ),
                Text(f"Preview expires: {preview.expires_at.isoformat()} UTC"),
            ]
        )
        if preview.status == "previewed" and preview.expires_at > utcnow():
            children.append(
                Form(
                    csrf_hidden(csrf_token),
                    Button("Accept this preview", type="submit", variant="primary"),
                    action=form_action(
                        request, f"/admin/diagnostics/scratch/previews/{preview.id}/accept"
                    ),
                    method="post",
                )
            )
        elif preview.status == "previewed":
            children.append(
                Text("This preview expired. Create a new preview before accepting a target.")
            )
        elif (
            preview.status == "accepted"
            and preview.expires_at <= utcnow()
            and preview.accepted_suite_id is None
        ):
            children.append(
                Text(
                    "This accepted preview expired before dispatch. Create and accept a new preview."
                )
            )
        elif preview.status == "accepted":
            from app.services.diagnostic_smoke_fixture import manifest_matches

            children.append(
                Text("Preview accepted. Accepting a preview does not start a transfer.")
            )
            if preview.accepted_suite_id:
                children.append(
                    html.a(
                        "Review the diagnostic smoke run",
                        href=page_href(
                            request, f"/admin/diagnostics?run_id={preview.accepted_suite_id}"
                        ),
                    )
                )
            elif preview.provider == "postgres" and manifest_matches(bindings):
                children.extend(
                    [
                        Text("Only a new scratch table will be created and verified."),
                        Form(
                            csrf_hidden(csrf_token),
                            Button(
                                "Run CSV to PostgreSQL smoke transfer",
                                type="submit",
                                variant="primary",
                            ),
                            action=form_action(
                                request, f"/admin/diagnostics/scratch/previews/{preview.id}/run"
                            ),
                            method="post",
                        ),
                    ]
                )
            else:
                children.append(
                    Text(
                        "This preview is not executable. Create a current PostgreSQL smoke preview."
                    )
                )
    return surface_card(Stack(*children, gap="md"))


def register_diagnostics_routes(app: Hedron, fragment_router: HedronRouter) -> None:
    @app.page(
        "/admin/diagnostics",
        fragment_regions=(
            MAIN_PANEL,
            SIDE_NAV,
            DIAGNOSTIC_RUN,
            DIAGNOSTIC_HISTORY,
            DIAGNOSTIC_CHECKS,
            DIAGNOSTIC_RESOURCES,
            DIAGNOSTIC_CONTROL,
            DIAGNOSTIC_ANNOUNCEMENT,
            REQUEST_FEEDBACK,
        ),
        include_in_schema=False,
    )
    async def diagnostics_page(
        request: Request,
        auth: AdminAuth,
        db: DbSession,
        settings: SettingsDep,
        run_id: str = "",
        preview_id: str = "",
        notice: str = "",
    ) -> Response:
        request.state.hedron_authenticated = True
        reconcile_stale_diagnostic_runs(db, user_id=auth.user.id)
        active = active_diagnostic_run(db, user_id=auth.user.id)
        deployment_run = deployment_diagnostic_run(db)
        deployment_busy = deployment_run is not None and deployment_run.user_id != auth.user.id
        runs = list_diagnostic_runs(db, user_id=auth.user.id)
        preview = None
        if preview_id:
            from sqlalchemy import select

            from app.models import LiveDiagnosticPreview

            preview = db.scalar(
                select(LiveDiagnosticPreview).where(
                    LiveDiagnosticPreview.id == preview_id,
                    LiveDiagnosticPreview.user_id == auth.user.id,
                )
            )
        selected = None
        if run_id:
            try:
                selected = owned_diagnostic_run(db, run_id=run_id, user_id=auth.user.id)
            except LookupError as exc:
                raise HTTPException(status_code=404, detail="Diagnostic run not found") from exc
        elif runs:
            selected = runs[0]
        body = [
            page_heading(
                "Administration",
                "Live connection diagnostics",
                "Check how this Posit Connect deployment reaches your saved data connections.",
            ),
            surface_card(
                Stack(
                    Text(
                        "These checks run from the application deployment. They verify application readiness, provider authentication, and catalog access. If your Databricks connection allows automatic startup, a stopped cluster or SQL warehouse will be started and the suite will wait for SQL and catalog readiness before completing. Starting compute may incur charges."
                    ),
                    html.a("Manage connections", href=page_href(request, "/security")),
                    Form(
                        csrf_hidden(auth.session.csrf_token),
                        html.input(
                            type="hidden",
                            name="submission_key",
                            value=str(uuid.uuid4()),
                        ),
                        _run_control(
                            request,
                            active,
                            runs,
                            selected_run_id=selected.id if selected else None,
                            deployment_busy=deployment_busy,
                        ),
                        action=form_action(request, "/admin/diagnostics/run"),
                        method="post",
                        data={"diagnostic-run-form": "true"},
                    ),
                    gap="md",
                )
            ),
            _scratch_setup(request, settings, preview, csrf_token=auth.session.csrf_token),
            _run_overview(request, selected, db=db, csrf_token=auth.session.csrf_token),
            *(
                [
                    html.div(
                        "Your request was not queued because another diagnostic suite was running. Start a new run when the button is available.",
                        role="status",
                        aria={"live": "polite"},
                        data={"diagnostic-busy-notice": "true"},
                    )
                ]
                if notice == "run-busy"
                else []
            ),
            _diagnostic_resources(
                request, db, selected, user_id=auth.user.id, csrf_token=auth.session.csrf_token
            ),
            surface_card(_diagnostic_history(request, runs, selected.id if selected else None)),
            _run_checks(selected, db=db),
            html.div(
                _run_announcement(selected),
                id="diagnostic-announcement",
                role="status",
                aria={"live": "polite", "atomic": "true"},
                class_="data-mover-visually-hidden",
            ),
        ]
        return await render_authenticated_view(
            request,
            body=body,
            auth=auth,
            settings=settings,
            page_title="Live connection diagnostics",
            csrf_token=auth.session.csrf_token,
            push_path="/admin/diagnostics",
            headers={"Cache-Control": "no-store"},
        )

    @app.page(
        "/admin/diagnostics/runs/{run_id}/report",
        fragment_regions=(),
        include_in_schema=False,
    )
    async def diagnostic_report(
        run_id: str,
        auth: AdminAuth,
        db: DbSession,
    ) -> Response:
        try:
            run = owned_diagnostic_run(db, run_id=run_id, user_id=auth.user.id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="Diagnostic run not found") from exc
        if run.status in {"queued", "running", "waiting_child"}:
            return PlainTextResponse(
                "The support report is available when connection checks finish.",
                status_code=409,
                headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
            )
        return PlainTextResponse(
            format_readiness_report(run, db=db),
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Disposition": 'attachment; filename="data-mover-readiness-report.txt"',
            },
        )

    @app.action(
        "/admin/diagnostics/scratch/preview",
        fragment_regions=(MAIN_PANEL, TOAST_HOST, REQUEST_FEEDBACK),
        include_in_schema=False,
    )
    async def diagnostics_scratch_preview(
        request: Request,
        auth: AdminAuth,
        db: DbSession,
        settings: SettingsDep,
        _csrf: RequireCsrf,
        approval_id: Annotated[str, FormField(max_length=64)],
        submission_key: Annotated[str, FormField(max_length=64)],
    ) -> Response:
        approval = next(
            (item for item in scratch_approvals(settings) if item.approval_id == approval_id),
            None,
        )
        if approval is None:
            raise HTTPException(
                status_code=409, detail="The operator scratch approval is unavailable."
            )
        try:
            credentials, secret_id, revision = decrypt_user_credentials_for_run_with_revision(
                db,
                settings,
                user=auth.user,
                provider=approval.provider,
                request=request,
                purpose="diagnostic_scratch_preview",
            )
            preview, _ = create_scratch_preview(
                db,
                user_id=auth.user.id,
                settings=settings,
                approval_id=approval_id,
                submission_key=submission_key,
                scenario_id="csv-smoke-v1",
                destination_credentials=credentials,
                destination_secret_id=secret_id,
                destination_revision=revision.isoformat(),
                source_provider="csv",
                source_locator={"fixture_id": "ld3-synthetic-v1", "version": "1"},
            )
        except (PermissionError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            from app.services.secrets import SecretStorageError

            if isinstance(exc, SecretStorageError):
                raise HTTPException(
                    status_code=409,
                    detail="Save and test this provider connection before previewing.",
                ) from exc
            raise
        return RedirectResponse(
            redirect_path(request, f"/admin/diagnostics?preview_id={preview.id}"),
            status_code=status.HTTP_303_SEE_OTHER,
        )

    @app.action(
        "/admin/diagnostics/scratch/previews/{preview_id}/accept",
        fragment_regions=(MAIN_PANEL, TOAST_HOST, REQUEST_FEEDBACK),
        include_in_schema=False,
    )
    async def diagnostics_scratch_preview_accept(
        request: Request,
        preview_id: str,
        auth: AdminAuth,
        db: DbSession,
        settings: SettingsDep,
        _csrf: RequireCsrf,
    ) -> Response:
        try:
            preview = require_current_preview(
                db, preview_id=preview_id, user_id=auth.user.id, settings=settings
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="Diagnostic preview not found") from exc
        except (PermissionError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        # Accepting an operator-approved preview is deliberately non-mutating at the provider.
        if preview.status == "previewed":
            preview.status = "accepted"
            db.commit()
        return RedirectResponse(
            redirect_path(request, f"/admin/diagnostics?preview_id={preview.id}"),
            status_code=status.HTTP_303_SEE_OTHER,
        )

    @app.action(
        "/admin/diagnostics/scratch/previews/{preview_id}/run",
        fragment_regions=(MAIN_PANEL, DIAGNOSTIC_RUN, TOAST_HOST, REQUEST_FEEDBACK),
        include_in_schema=False,
    )
    async def diagnostics_smoke_submit(
        request: Request,
        preview_id: str,
        auth: AdminAuth,
        db: DbSession,
        settings: SettingsDep,
        _csrf: RequireCsrf,
    ) -> Response:
        runtime = getattr(request.state, "execution", None)
        if runtime is None or not runtime.is_accepting():
            raise HTTPException(status_code=503, detail="The application runtime is unavailable")
        try:
            run = create_diagnostic_run(
                db, user=auth.user, settings=settings, smoke_preview_id=preview_id
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="Diagnostic preview not found") from exc
        except (ValueError, PermissionError, DiagnosticRunBusy) as exc:
            raise HTTPException(
                status_code=409,
                detail="The smoke preview is unavailable or a diagnostic is already running.",
            ) from exc
        destination = redirect_path(
            request, f"/admin/diagnostics?run_id={run.id}&preview_id={preview_id}"
        )
        if is_htmx_request(request):
            from app.ui.interactions import htmx_redirect, interaction_response

            return await interaction_response(request, htmx_redirect(destination))
        return RedirectResponse(destination, status_code=status.HTTP_303_SEE_OTHER)

    @app.action(
        "/admin/diagnostics/run",
        fragment_regions=(MAIN_PANEL, DIAGNOSTIC_RUN, TOAST_HOST, REQUEST_FEEDBACK),
        include_in_schema=False,
    )
    async def diagnostics_run_submit(
        request: Request,
        auth: AdminAuth,
        db: DbSession,
        settings: SettingsDep,
        _csrf: RequireCsrf,
        submission_key: Annotated[str, FormField(max_length=64)] = "",
    ) -> Response:
        runtime = getattr(request.state, "execution", None)
        if runtime is None or not runtime.is_accepting():
            raise HTTPException(status_code=503, detail="The application runtime is unavailable")
        try:
            run = create_diagnostic_run(
                db,
                user=auth.user,
                settings=settings,
                submission_key=submission_key or str(uuid.uuid4()),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid diagnostic submission.") from exc
        except DiagnosticRunBusy:
            message = (
                "A diagnostic suite is already running in this deployment. "
                "Your request was not queued. Wait for it to finish, then try again."
            )
            if is_htmx_request(request):
                from app.ui.interactions import interaction_response, ok_fragment

                return await interaction_response(
                    request,
                    ok_fragment(None, toast=message, toast_tone="warning", swap="none"),
                )
            return RedirectResponse(
                redirect_path(request, "/admin/diagnostics?notice=run-busy"),
                status_code=status.HTTP_303_SEE_OTHER,
            )
        destination = redirect_path(request, f"/admin/diagnostics?run_id={run.id}")
        if is_htmx_request(request):
            from app.ui.interactions import htmx_redirect, interaction_response

            return await interaction_response(request, htmx_redirect(destination))
        return RedirectResponse(destination, status_code=status.HTTP_303_SEE_OTHER)

    @app.action(
        "/admin/diagnostics/runs/{run_id}/cancel",
        fragment_regions=(MAIN_PANEL, DIAGNOSTIC_RUN, TOAST_HOST, REQUEST_FEEDBACK),
        include_in_schema=False,
    )
    async def diagnostics_cancel(
        request: Request,
        run_id: str,
        auth: AdminAuth,
        db: DbSession,
        _csrf: RequireCsrf,
    ) -> Response:
        try:
            run = request_diagnostic_cancel(db, run_id=run_id, user_id=auth.user.id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="Diagnostic run not found") from exc
        return RedirectResponse(
            redirect_path(request, f"/admin/diagnostics?run_id={run.id}"),
            status_code=status.HTTP_303_SEE_OTHER,
        )

    @app.action(
        "/admin/diagnostics/resources/{resource_id}/resolve",
        fragment_regions=(MAIN_PANEL, DIAGNOSTIC_RUN, DIAGNOSTIC_CHECKS, TOAST_HOST),
        include_in_schema=False,
    )
    async def diagnostics_resource_resolve(
        request: Request,
        resource_id: str,
        auth: AdminAuth,
        db: DbSession,
        _csrf: RequireCsrf,
        confirm_reconciliation: Annotated[str, FormField(max_length=3)] = "",
    ) -> Response:
        if confirm_reconciliation != "yes":
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Confirm that you verified the provider destination and completed required cleanup.",
            )
        try:
            resource = resolve_diagnostic_resource(
                db, resource_id=resource_id, user_id=auth.user.id
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="Diagnostic resource not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        run = owned_diagnostic_run(db, run_id=resource.run_id, user_id=auth.user.id)
        return RedirectResponse(
            redirect_path(request, f"/admin/diagnostics?run_id={run.id}"),
            status_code=status.HTTP_303_SEE_OTHER,
        )

    @app.action(
        "/admin/diagnostics/resources/{resource_id}/cleanup",
        fragment_regions=(MAIN_PANEL, DIAGNOSTIC_RESOURCES, TOAST_HOST),
        include_in_schema=False,
    )
    async def diagnostics_resource_cleanup(
        request: Request,
        resource_id: str,
        auth: AdminAuth,
        db: DbSession,
        settings: SettingsDep,
        _csrf: RequireCsrf,
    ) -> Response:
        from sqlalchemy import select

        from app.models import LiveDiagnosticPreview, LiveDiagnosticResource

        resource = db.scalar(
            select(LiveDiagnosticResource)
            .join(LiveDiagnosticRun, LiveDiagnosticRun.id == LiveDiagnosticResource.run_id)
            .where(
                LiveDiagnosticResource.id == resource_id,
                LiveDiagnosticRun.user_id == auth.user.id,
            )
        )
        if resource is None or resource.preview_id is None:
            raise HTTPException(status_code=404, detail="Diagnostic resource not found")
        preview = db.get(LiveDiagnosticPreview, resource.preview_id)
        if preview is None or preview.provider != "postgres":
            raise HTTPException(status_code=409, detail="Safe automatic cleanup is unavailable.")
        try:
            credentials, secret_id, revision = decrypt_user_credentials_for_run_with_revision(
                db,
                settings,
                user=auth.user,
                provider=preview.provider,
                request=request,
                purpose="diagnostic_scratch_cleanup",
            )
            cleanup_tracked_resource(
                db,
                resource_id=resource_id,
                user_id=auth.user.id,
                settings=settings,
                destination_credentials=credentials,
                destination_secret_id=secret_id,
                destination_revision=revision.isoformat(),
                expected_approval_digest=preview.approval_digest,
            )
        except (PermissionError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            from app.services.secrets import SecretStorageError

            if isinstance(exc, SecretStorageError):
                raise HTTPException(
                    status_code=409,
                    detail="Save and test the approved PostgreSQL connection before cleanup.",
                ) from exc
            raise
        run = owned_diagnostic_run(db, run_id=resource.run_id, user_id=auth.user.id)
        return RedirectResponse(
            redirect_path(request, f"/admin/diagnostics?run_id={run.id}"),
            status_code=status.HTTP_303_SEE_OTHER,
        )

    @fragment_router.view(
        "/admin/diagnostics/active",
        fragment_regions=(DIAGNOSTIC_CONTROL, DIAGNOSTIC_HISTORY),
        include_in_schema=False,
    )
    async def diagnostic_active_fragment(
        request: Request,
        auth: AdminAuth,
        db: DbSession,
        control_version: str = "",
        history_version: str = "",
        selected_run_id: str = "",
    ):
        request.state.hedron_authenticated = True
        reconcile_stale_diagnostic_runs(db)
        active = active_diagnostic_run(db, user_id=auth.user.id)
        deployment_run = deployment_diagnostic_run(db)
        deployment_busy = deployment_run is not None and deployment_run.user_id != auth.user.id
        runs = list_diagnostic_runs(db, user_id=auth.user.id)
        selected_id = selected_run_id or None
        next_control_version = _control_version(active, selected_id, deployment_busy)
        next_history_version = _history_version(runs, selected_id)
        oob = []
        if next_history_version != history_version:
            oob.append(
                OobUpdate(
                    _diagnostic_history(request, runs, selected_id, include_region=False),
                    element_id=DIAGNOSTIC_HISTORY.id,
                    swap="outerHTML",
                )
            )
        if next_control_version != control_version:
            oob.append(
                OobUpdate(
                    _run_control(
                        request,
                        active,
                        runs,
                        selected_run_id=selected_id,
                        deployment_busy=deployment_busy,
                        include_region=False,
                    ),
                    element_id=DIAGNOSTIC_CONTROL.id,
                    swap="outerHTML",
                )
            )
        if not oob:
            return Response(status_code=204, headers={"Cache-Control": "no-store"})
        if next_history_version != history_version and next_control_version == control_version:
            oob.append(
                OobUpdate(
                    _run_control(
                        request,
                        active,
                        runs,
                        selected_run_id=selected_id,
                        deployment_busy=deployment_busy,
                        include_region=False,
                    ),
                    element_id=DIAGNOSTIC_CONTROL.id,
                    swap="outerHTML",
                )
            )
        from app.ui.interactions import ok_fragment

        return ok_fragment(
            None,
            oob=tuple(oob),
            headers={"Cache-Control": "no-store"},
        )

    @fragment_router.view(
        "/admin/diagnostics/runs/{run_id}",
        fragment_regions=(
            DIAGNOSTIC_RUN,
            DIAGNOSTIC_CHECKS,
            DIAGNOSTIC_ANNOUNCEMENT,
            DIAGNOSTIC_RESOURCES,
        ),
        include_in_schema=False,
    )
    async def diagnostic_run_fragment(
        request: Request,
        run_id: str,
        auth: AdminAuth,
        db: DbSession,
    ):
        request.state.hedron_authenticated = True
        try:
            run = owned_diagnostic_run(db, run_id=run_id, user_id=auth.user.id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="Diagnostic run not found") from exc
        reconcile_stale_diagnostic_runs(db, user_id=auth.user.id)
        run = owned_diagnostic_run(db, run_id=run_id, user_id=auth.user.id)
        from app.ui.interactions import ok_fragment

        oob = [
            OobUpdate(
                _run_checks(run, db=db, include_region=False),
                element_id=DIAGNOSTIC_CHECKS.id,
                swap="outerHTML",
            ),
            OobUpdate(
                Text(_run_announcement(run)),
                element_id=DIAGNOSTIC_ANNOUNCEMENT.id,
                swap="innerHTML",
            ),
            OobUpdate(
                _diagnostic_resources(
                    request,
                    db,
                    run,
                    user_id=auth.user.id,
                    csrf_token=auth.session.csrf_token,
                    include_region=False,
                ),
                element_id=DIAGNOSTIC_RESOURCES.id,
                swap="outerHTML",
            ),
        ]
        return ok_fragment(
            _run_overview(request, run, db=db, csrf_token=auth.session.csrf_token), oob=tuple(oob)
        )


def _run_control(
    request: Request,
    run: LiveDiagnosticRun | None,
    runs: list[LiveDiagnosticRun],
    *,
    selected_run_id: str | None = None,
    deployment_busy: bool = False,
    include_region: bool = True,
):
    active = run is not None
    busy_elsewhere = deployment_busy and not active
    button = Button(
        (
            "Running smoke transfer…"
            if run and run.suite_version == "csv-postgres-smoke-v1"
            else "Running connection checks…"
        )
        if active
        else "Diagnostics running in this deployment…"
        if busy_elsewhere
        else "Run connection checks",
        type="submit",
        disabled=active or busy_elsewhere,
        attrs={"data-diagnostic-run-submit": "true"},
    )
    content: list[NodeLike] = [button]
    if busy_elsewhere:
        content.append(
            html.div(
                Text(
                    "Another administrator is running checks. This control will be available when they finish."
                ),
                role="status",
                aria={"live": "polite"},
            )
        )
    if active and run.id != selected_run_id:
        content.append(
            html.a(
                "View active run",
                href=page_href(request, f"/admin/diagnostics?run_id={run.id}"),
            )
        )
    control = html.div(
        Inline(*content, gap="md"),
        data={"diagnostic-selected-run": selected_run_id or ""},
        **hx_attrs(
            request,
            method="get",
            path=(
                "admin/diagnostics/active?"
                f"control_version={_control_version(run, selected_run_id, deployment_busy)}"
                f"&history_version={_history_version(runs, selected_run_id)}"
                f"&selected_run_id={selected_run_id or ''}"
            ),
            target=f"#{DIAGNOSTIC_CONTROL.id}",
            polling=3,
            indicator=INDICATOR,
        ),
    )
    if include_region:
        return html.div(control, id=DIAGNOSTIC_CONTROL.id)
    return control


def _control_version(
    run: LiveDiagnosticRun | None,
    selected_run_id: str | None,
    deployment_busy: bool = False,
) -> str:
    state = (
        run.id if run is not None else None,
        selected_run_id == run.id if run is not None else False,
        deployment_busy,
    )
    return hashlib.sha256(json.dumps(state, separators=(",", ":")).encode()).hexdigest()[:16]


def _history_version(runs: list[LiveDiagnosticRun], selected_run_id: str | None) -> str:
    state = [(run.id, diagnostic_run_status(run), run.id == selected_run_id) for run in runs]
    return hashlib.sha256(json.dumps(state, separators=(",", ":")).encode()).hexdigest()[:16]


def _diagnostic_history(
    request: Request,
    runs: list[LiveDiagnosticRun],
    selected_run_id: str | None,
    *,
    include_region: bool = True,
):
    items = []
    for run in runs:
        created = run.created_at
        created = created.replace(tzinfo=UTC) if created.tzinfo is None else created.astimezone(UTC)
        label = created.strftime("%Y-%m-%d %H:%M:%S UTC")
        result_status = diagnostic_run_status(run)
        link = html.a(
            label,
            href=page_href(request, f"/admin/diagnostics?run_id={run.id}"),
            aria={"current": "page"} if run.id == selected_run_id else {},
        )
        run_link_items: list[NodeLike] = [
            link,
            Badge(
                result_status.replace("_", " "),
                tone=_STATUS_TONES.get(result_status, "neutral"),
            ),
        ]
        if run.id == selected_run_id:
            run_link_items.append(Badge("Current", tone="info"))
        items.append(html.div(Inline(*run_link_items, gap="sm")))
    return html.div(
        Stack(
            Text("Recent diagnostic runs"),
            *(items if items else [Text("No diagnostic runs yet.")]),
            gap="sm",
        ),
        id=DIAGNOSTIC_HISTORY.id if include_region else None,
    )


def _run_overview(request: Request, run: LiveDiagnosticRun | None, *, db, csrf_token: str = ""):
    if run is None:
        return html.div(
            surface_card(Text("Run the checks to see connection and deployment readiness.")),
            id=DIAGNOSTIC_RUN.id,
        )
    counts = diagnostic_check_counts(run.checks_json, run_status=run.status)
    result_status = diagnostic_run_status(run)
    count_summary = (
        " · ".join(f"{count} {name}" for name, count in counts.items() if count)
        or "No checks recorded"
    )
    announcement = _run_announcement(run)
    children: list[NodeLike] = [
        Inline(
            Text(f"Run {run.id}"),
            Badge(
                f"{run.mode} · {result_status.replace('_', ' ')}",
                tone=_STATUS_TONES.get(result_status, "neutral"),
            ),
            gap="sm",
        ),
        Text(count_summary),
        Text(f"Application build: {run.app_version or 'unknown'}"),
        Text(announcement),
    ]
    if run.suite_version == "csv-postgres-smoke-v1":
        for child in verified_child_runs(db, run):
            if child.check_key == "diagnostic.transfer.csv_postgres_smoke":
                children.append(
                    Text(
                        smoke_readback_summary(
                            child, active=run.status in {"queued", "running", "waiting_child"}
                        )
                    )
                )
        for resource in list_diagnostic_resources(db, run_id=run.id, user_id=run.user_id):
            if resource.check_key == "diagnostic.transfer.csv_postgres_smoke":
                cleanup = (
                    resource.cleanup_status
                    if resource.cleanup_status
                    in {
                        "not_started",
                        "pending",
                        "in_progress",
                        "removed",
                        "failed",
                        "manual_action",
                        "needs_reconciliation",
                    }
                    else "unavailable"
                )
                children.append(Text(f"Scratch cleanup: {cleanup.replace('_', ' ')}."))
    if run.status in {"queued", "running", "waiting_child"}:
        cancelling = run.cancel_requested_at is not None
        children.append(
            Form(
                csrf_hidden(csrf_token),
                Button(
                    "Cancelling diagnostic run…" if cancelling else "Cancel diagnostic run",
                    type="submit",
                    variant="secondary",
                    disabled=cancelling,
                ),
                action=form_action(request, f"/admin/diagnostics/runs/{run.id}/cancel"),
                method="post",
            )
        )
    if run.status not in {"queued", "running", "waiting_child"}:
        report_text = format_readiness_report(run, db=db)
        child_links = [
            html.a(
                f"Review diagnostic child run {child.run.id}",
                href=page_href(request, f"/pipeline?run_id={child.run.id}"),
            )
            for child in verified_child_runs(db, run)
        ]
        children.extend(
            [
                html.section(
                    Stack(
                        html.h2("Support report"),
                        Text(
                            "Preview the sanitized report below. Share it manually through your approved support channel. "
                            "Provider locations and detailed logs remain inside this deployment."
                        ),
                        Inline(
                            Button(
                                "Copy report",
                                type="button",
                                variant="secondary",
                                attrs={"data-diagnostic-copy": "true"},
                            ),
                            html.a(
                                "Download report",
                                href=page_href(request, f"/admin/diagnostics/runs/{run.id}/report"),
                            ),
                            gap="md",
                        ),
                        html.div(
                            Stack(
                                html.label(
                                    "Support report preview", for_="diagnostic-report-fallback"
                                ),
                                html.textarea(
                                    report_text,
                                    id="diagnostic-report-fallback",
                                    readonly=True,
                                    rows=12,
                                    class_="data-mover-report-preview",
                                    aria={"label": "Support report preview"},
                                ),
                                gap="sm",
                            ),
                            id="diagnostic-report-fallback-container",
                        ),
                        Text(
                            "Copy and download use this report. If clipboard access is unavailable, select the text manually."
                        ),
                        *(
                            [Text("Linked diagnostic runs (in this deployment only)"), *child_links]
                            if child_links
                            else []
                        ),
                        gap="md",
                    ),
                    aria={"label": "Support report"},
                ),
            ]
        )
    else:
        children.append(Text("The support report is available when the diagnostic finishes."))
    attrs = {
        "id": DIAGNOSTIC_RUN.id,
        "data-status": result_status,
        "data-announcement": announcement,
    }
    if run.status in {"queued", "running", "waiting_child"}:
        attrs.update(
            hx_attrs(
                request,
                method="get",
                path=f"admin/diagnostics/runs/{run.id}",
                target=f"#{DIAGNOSTIC_RUN.id}",
                polling=2,
                indicator=INDICATOR,
            )
        )
    return html.div(surface_card(Stack(*children, gap="md")), **attrs)


def _diagnostic_compute_wait_label(run: LiveDiagnosticRun) -> str:
    checks = diagnostic_checks_for_display(run)
    for check in checks:
        if not isinstance(check, dict) or check.get("status") != "running":
            continue
        if check.get("key") == "databricks.catalog" and check.get("code") == "compute_sql_starting":
            return "Waiting for Databricks SQL readiness"
        if check.get("key") == "databricks.compute" and check.get("code") == "compute_starting":
            details = check.get("details")
            kind = details.get("compute_kind") if isinstance(details, dict) else ""
            return (
                "Starting Databricks cluster"
                if kind == "classic_cluster"
                else "Starting Databricks SQL warehouse"
                if kind == "warehouse"
                else "Starting Databricks compute"
            )
    return ""


def _run_announcement(run: LiveDiagnosticRun | None) -> str:
    if run is None:
        return ""
    counts = diagnostic_check_counts(run.checks_json, run_status=run.status)
    if run.status in {"queued", "running", "waiting_child"}:
        complete = sum(
            count for name, count in counts.items() if name not in {"pending", "running"}
        )
        total = sum(counts.values())
        progress = f"{complete} of {total} checks finished."
        summary = ", ".join(f"{count} {name}" for name, count in counts.items() if count)
        if run.cancel_requested_at is not None:
            return (
                "Cancellation requested. The current operation is stopping safely. "
                f"{progress} {summary}."
            )
        wait_label = _diagnostic_compute_wait_label(run)
        if wait_label:
            return f"{wait_label}… The remaining connection checks will run when it is ready. {progress} {summary}."
        phase = (
            "queued"
            if run.status == "queued"
            else "waiting for a diagnostic transfer"
            if run.status == "waiting_child"
            else "running"
        )
        subject = (
            "Smoke transfer"
            if run.suite_version == "csv-postgres-smoke-v1"
            else "Connection checks"
        )
        verb = "is" if subject == "Smoke transfer" else "are"
        return f"{subject} {verb} {phase}. {progress} {summary}."
    result_status = diagnostic_run_status(run)
    summary = ", ".join(f"{count} {name}" for name, count in counts.items() if count)
    subject = (
        "Smoke transfer" if run.suite_version == "csv-postgres-smoke-v1" else "Connection checks"
    )
    return f"{subject} {result_status.replace('_', ' ')}. {summary}."


def _run_checks(run: LiveDiagnosticRun | None, *, db: DbSession, include_region: bool = True):
    group_keys = (
        ("deployment", "Deployment"),
        ("mss", "MSS"),
        ("mcscop", "MCS-COP"),
        ("postgres", "PostgreSQL"),
        ("databricks", "Databricks"),
        ("diagnostic.transfer", "Diagnostic transfers"),
    )
    if run is None:
        return html.div(
            surface_card(Text("Run the checks to see individual connection results.")),
            id=DIAGNOSTIC_CHECKS.id if include_region else None,
        )
    checks = diagnostic_checks_for_display(run)
    linked_children = {child.check_key: child for child in verified_child_runs(db, run)}
    groups = []
    for prefix, heading in group_keys:
        group_checks = [
            check
            for check in checks
            if isinstance(check, dict)
            and isinstance(check.get("key"), str)
            and (check["key"] == prefix or check["key"].startswith(prefix + "."))
        ]
        if not group_checks:
            continue
        results = []
        for check in group_checks:
            status_value = check.get("status", "pending")
            status_value = (
                status_value
                if isinstance(status_value, str)
                and status_value in (*_STATUS_TONES, "pending", "running")
                else "unknown"
            )
            code = check.get("code", "")
            code = code if isinstance(code, str) else ""
            message = REPORT_MESSAGES.get(code)
            if message is None:
                message = (
                    "The check failed. Use the run reference when contacting support."
                    if status_value == "failed"
                    else "This check could not run because a prerequisite was not met."
                    if status_value == "blocked"
                    else "The check has not completed."
                )
            badge_label = status_value.replace("_", " ")
            if check.get("key") == "databricks.compute" and code == "compute_starting":
                badge_label = "starting"
            elif check.get("key") == "databricks.catalog" and code == "compute_sql_starting":
                badge_label = "waiting for SQL"
            check_children: list[NodeLike] = [
                Inline(
                    Text(REPORT_LABELS.get(check["key"], "Diagnostic check")),
                    Badge(
                        badge_label,
                        tone=_STATUS_TONES.get(status_value, "neutral"),
                    ),
                    gap="sm",
                ),
                Text(message),
            ]
            if check.get("key") == "deployment.schema":
                details = check.get("details")
                if isinstance(details, dict):
                    current = report_schema_revision(details.get("current_revision"))
                    expected = report_schema_revision(details.get("expected_revision"))
                    check_children.append(
                        Text(f"Database revision: {current} · expected: {expected}")
                    )
            details = check.get("details")
            if check.get("key") == "databricks.compute" and isinstance(details, dict):
                state = details.get("last_compute_state")
                if isinstance(state, str) and state in {
                    "RUNNING",
                    "RESIZING",
                    "PENDING",
                    "STARTING",
                    "RESTARTING",
                    "STOPPED",
                    "TERMINATED",
                    "FAILED",
                    "ERROR",
                    "INTERNAL_ERROR",
                    "DELETED",
                    "TERMINATING",
                    "STOPPING",
                    "UNKNOWN",
                }:
                    check_children.append(Text(f"Last observed compute state: {state}"))
            child = linked_children.get(check["key"])
            if child is not None:
                facts = child_display_facts(child, check)
                check_children.append(
                    Text(
                        f"Pipeline run {child.run.id} · {facts.status} · stage: {facts.stage} · "
                        f"destination impact: {facts.impact} · verification: {facts.verification}"
                    )
                )
            results.append(
                html.div(
                    Stack(*check_children, gap="xs"),
                    class_="data-mover-diagnostic-check",
                )
            )
        groups.append(html.section(Stack(html.h2(heading), *results, gap="md")))
    return html.div(
        surface_card(Stack(*groups, gap="lg")),
        id=DIAGNOSTIC_CHECKS.id if include_region else None,
    )


def _diagnostic_resources(
    request: Request,
    db,
    run: LiveDiagnosticRun | None,
    *,
    user_id: str,
    csrf_token: str,
    include_region: bool = True,
):
    if run is None:
        return html.div(id=DIAGNOSTIC_RESOURCES.id if include_region else None)
    resources = list_diagnostic_resources(db, run_id=run.id, user_id=user_id)
    unresolved = [
        resource
        for resource in resources
        if resource.state not in {"removed", "resolved", "cleanup_not_required", "failed"}
    ]
    if not unresolved:
        return html.div(id=DIAGNOSTIC_RESOURCES.id if include_region else None)
    rows = []
    for resource in unresolved:
        preview = (
            db.get(LiveDiagnosticPreview, resource.preview_id) if resource.preview_id else None
        )
        if preview is not None and (
            preview.user_id != user_id
            or preview.accepted_suite_id not in {None, run.id}
            or preview.approval_digest != resource.approval_digest
        ):
            preview = None
        cleanup_is_automatic = False
        target_label = "Target: details unavailable"
        if preview is not None:
            try:
                bindings = json.loads(preview.bindings_json)
                target = json.loads(preview.target_locator_json)
                if isinstance(bindings, dict) and isinstance(target, dict):
                    cleanup_is_automatic = bindings.get("cleanup") == "automatic"
                    if resource.provider == "postgres":
                        target_label = (
                            f"Target: {target.get('schema', '')}.{target.get('table', '')}"
                        )
                    elif resource.provider in {"mss", "mcscop"}:
                        target_label = (
                            f"Target: {target.get('dataset_rid', '')} · {target.get('branch', '')} · "
                            f"{target.get('file_name', '')}"
                        )
                    elif resource.provider == "databricks":
                        target_label = (
                            f"Target: {target.get('workspace_id', '')} · {target.get('catalog', '')}."
                            f"{target.get('schema', '')}.{target.get('table', '')}"
                        )
            except (TypeError, ValueError, RecursionError):
                cleanup_is_automatic = False
        intent_label = "Diagnostic scratch destination"
        children = [
            Inline(
                Text(intent_label),
                Badge(resource.state.replace("_", " "), tone="warning"),
                gap="sm",
            ),
            Text(target_label),
            Text(
                f"Provider: {resource.provider}. Verify the resource in the provider and "
                "complete any required cleanup before releasing this hold."
            ),
            Text(f"Cleanup status: {resource.cleanup_status.replace('_', ' ')}"),
        ]
        operator_action_allowed = not (
            resource.check_key == "diagnostic.transfer.csv_postgres_smoke"
            and run.status in {"queued", "running", "waiting_child"}
        )
        if operator_action_allowed and resource.state in {
            "planned",
            "creating",
            "created",
            "cleanup_due",
            "cleaning",
            "cleanup_failed",
            "uncertain",
            "reconciliation_required",
            "manual_cleanup",
        }:
            children.append(
                Form(
                    csrf_hidden(csrf_token),
                    html.label(
                        html.input(
                            type="checkbox",
                            name="confirm_reconciliation",
                            value="yes",
                            required=True,
                        ),
                        " I verified this exact target and completed cleanup, or confirmed that it is absent.",
                    ),
                    Button(
                        "Confirm cleanup and release target",
                        type="submit",
                        variant="secondary",
                    ),
                    action=form_action(
                        request,
                        f"/admin/diagnostics/resources/{resource.id}/resolve",
                    ),
                    method="post",
                )
            )
        if (
            operator_action_allowed
            and resource.provider == "postgres"
            and cleanup_is_automatic
            and resource.state in {"created", "cleanup_due", "cleaning", "cleanup_failed"}
        ):
            children.append(
                Form(
                    csrf_hidden(csrf_token),
                    Button("Retry safe PostgreSQL cleanup", type="submit", variant="secondary"),
                    action=form_action(
                        request,
                        f"/admin/diagnostics/resources/{resource.id}/cleanup",
                    ),
                    method="post",
                )
            )
        rows.append(Stack(*children, gap="sm"))
    return html.div(
        surface_card(
            Stack(
                html.h2("Destination review"),
                Text(
                    "A destination with an uncertain write stays unavailable until you verify "
                    "its state and finish any required cleanup."
                ),
                *rows,
                gap="md",
            ),
            id=DIAGNOSTIC_RESOURCES.id if include_region else None,
        )
    )
