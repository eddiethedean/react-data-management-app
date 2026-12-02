"""Hedron InteractionResult helpers for HTMX-first authenticated surfaces."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Literal

from fastapi import Request
from hedron import (
    ActionState,
    ActionTrace,
    Alert,
    Badge,
    Button,
    FragmentRegion,
    InteractionPolicy,
    InteractionResult,
    OobUpdate,
    RenderMode,
    Toast,
    html,
)
from hedron import swap as build_swap
from hedron.responses import render_interaction
from hedron_core import NodeLike
from hedron_core.html import NativeElement
from starlette.responses import Response

from app.ui import regions as region_defs
from app.ui.security_policy import access_registry_security_policy

ToastTone = Literal["info", "success", "warning", "danger"]

APP_REGIONS: tuple[FragmentRegion, ...] = (
    region_defs.MAIN_PANEL,
    region_defs.TOAST_HOST,
    region_defs.REQUEST_FEEDBACK,
    region_defs.SIDE_NAV,
    region_defs.DIALOG_HOST,
    region_defs.ACCOUNT_SUMMARY,
    region_defs.PROFILE_IDENTITY,
    region_defs.PROFILE_FORM,
    region_defs.PASSWORD_FORM,
    region_defs.SESSION_LIST,
    region_defs.SESSION_COUNT,
    region_defs.SECRET_SLOT_MSS,
    region_defs.SECRET_SLOT_MCSCOP,
    region_defs.SECRET_SLOT_POSTGRES,
    region_defs.SECRET_SLOT_DATABRICKS,
    region_defs.CONNECTION_STATUS_LIST,
    region_defs.CSV_INSPECTION,
    region_defs.CSV_UPLOAD_STATE,
    region_defs.PIPELINE_CSV_FILE,
    region_defs.PIPELINE_SAVED_ROUTES,
    region_defs.PIPELINE_SOURCE_SELECT,
    region_defs.PIPELINE_SOURCE_SCHEMA_SELECT,
    region_defs.PIPELINE_SOURCE_TABLE_SELECT,
    region_defs.PIPELINE_SOURCE_DATASET_SUGGESTIONS,
    region_defs.PIPELINE_SOURCE_FILE_SUGGESTIONS,
    region_defs.PIPELINE_TARGET_SELECT,
    region_defs.PIPELINE_TARGET_SCHEMA_SELECT,
    region_defs.PIPELINE_TARGET_TABLE_SELECT,
    region_defs.PIPELINE_DATASET_CREATOR,
    region_defs.PIPELINE_PREVIEW_REGION,
    region_defs.PIPELINE_SOURCE_NODE,
    region_defs.PIPELINE_SOURCE_PROVIDER_LABEL,
    region_defs.PIPELINE_SCHEMA_PREVIEW,
    region_defs.PIPELINE_RUN_MONITOR,
    region_defs.PIPELINE_RUN_CANCEL_DIALOG,
    region_defs.PIPELINE_RUN_FEEDBACK,
    region_defs.PIPELINE_SAVE_NOTICE,
    region_defs.PIPELINE_TARGET_NODE,
    region_defs.PIPELINE_TARGET_PROVIDER_LABEL,
    region_defs.INVITATION_PANEL,
    region_defs.USER_DIRECTORY,
    region_defs.USER_DIRECTORY_BODY,
    region_defs.PROMOTION_DIALOG_FEEDBACK,
    region_defs.USER_MATCH_COUNT,
    region_defs.AUDIT_RESULTS,
    region_defs.AUDIT_RESULTS_LAZY_BODY,
    region_defs.AUDIT_RESULTS_BODY,
    region_defs.AUDIT_MATCH_COUNT,
    region_defs.DIAGNOSTIC_RUN,
    region_defs.DIAGNOSTIC_HISTORY,
    region_defs.DIAGNOSTIC_CHECKS,
    region_defs.DIAGNOSTIC_CONTROL,
    region_defs.DIAGNOSTIC_ANNOUNCEMENT,
    region_defs.AUDIT_REFRESH,
    region_defs.SECURITY_ACTIVITY,
    region_defs.SECURITY_ACTIVITY_LAZY_BODY,
)

APP_POLICY = InteractionPolicy(
    declared_regions=APP_REGIONS,
    allow_undeclared_targets=False,
    error_retarget="#hedron-toast",
    error_reswap="innerHTML",
    indicator="#global-request-indicator",
)
ERROR_RESPONSE_POLICY = replace(
    APP_POLICY,
    declared_regions=(),
    allow_undeclared_targets=True,
)


def toast_oob(
    message: str,
    *,
    tone: ToastTone = "success",
    scope: str | None = None,
) -> OobUpdate:
    toast: NodeLike = Toast(message, tone=tone, ttl_ms=3000)
    if scope:
        # Hedron moves toast nodes into its host, discarding wrapping elements.
        # Keep the grouping marker on the native toast itself.
        native = toast.render()
        if isinstance(native, NativeElement):
            toast = native.with_attributes({**native.attributes, "data-toast-scope": scope})
    return OobUpdate(
        content=toast,
        element_id="hedron-toast",
        swap="beforeend",
    )


def request_feedback(
    message: str,
    *,
    title: str = "Request could not be completed.",
    reference_id: str = "",
    scope: str | None = None,
) -> NodeLike:
    return html.div(
        Alert(message or "The request could not be completed.", title=title, tone="danger"),
        html.p(f"Reference: {reference_id}", role="caption") if reference_id else None,
        Button(
            "Dismiss",
            type="button",
            variant="secondary",
            size="sm",
            attrs={"data-feedback-dismiss": "true"},
        )
        if scope
        else None,
        id="request-feedback" if not scope else f"request-feedback-{scope.replace(':', '-')}",
        role="region",
        aria={"label": "Request feedback" if not scope else title},
        data={"feedback-scope": scope} if scope else {},
    )


def request_feedback_oob(
    message: str,
    *,
    title: str = "Request could not be completed.",
    reference_id: str = "",
    scope: str | None = None,
) -> OobUpdate:
    """Persist request feedback, optionally independently of unrelated requests."""
    return OobUpdate(
        content=request_feedback(message, title=title, reference_id=reference_id, scope=scope),
        element_id="hedron-toast",
        swap="beforeend" if scope else "innerHTML",
    )


def user_match_count_oob(total: int) -> OobUpdate:
    return OobUpdate(
        content=Badge(f"{total} matching {'account' if total == 1 else 'accounts'}", tone="info"),
        element_id="user-match-count",
        swap="outerHTML",
    )


def audit_match_count_oob(total: int) -> OobUpdate:
    return OobUpdate(
        content=Badge(f"{total} matching {'event' if total == 1 else 'events'}", tone="info"),
        element_id="audit-match-count",
        swap="outerHTML",
    )


def session_count_oob(count: int) -> OobUpdate:
    return OobUpdate(
        content=Badge(str(count), tone="info"),
        element_id="session-count",
        swap="outerHTML",
    )


def security_activity_oob(events) -> OobUpdate:
    from app.ui.partials.security import security_activity

    return OobUpdate(
        content=security_activity(None, events, oob=False, with_polling=False, region_id=None),
        element_id="security-activity",
        swap="outerHTML",
    )


def connection_status_oob(
    request: Request,
    secret_slots,
    *,
    csrf_token: str,
    compute_attempts=None,
) -> OobUpdate:
    from app.ui.partials.security import connection_status_list

    return OobUpdate(
        content=connection_status_list(
            request,
            secret_slots,
            csrf_token=csrf_token,
            compute_attempts=compute_attempts,
            region_id=None,
        ),
        element_id="connection-status-list",
        swap="outerHTML",
    )


def pipeline_run_feedback_clear_oob() -> OobUpdate:
    """Clear a prior preflight error after a run is accepted."""

    return OobUpdate(
        content=None,
        element_id="pipeline-run-feedback",
        swap="outerHTML",
    )


def pipeline_save_notice_clear_oob() -> OobUpdate:
    """Clear a stale save confirmation when the user starts a run."""

    return OobUpdate(
        content=None,
        element_id="pipeline-save-notice",
        swap="outerHTML",
    )


def ok_fragment(
    content: NodeLike | None,
    *,
    oob: Sequence[OobUpdate] = (),
    push_url: str | bool | None = None,
    toast: str | None = None,
    toast_tone: ToastTone = "success",
    toast_scope: str | None = None,
    redirect: str | None = None,
    status_code: int = 200,
    region_id: str | None = None,
    swap: str | None = None,
    reswap: str | None = None,
    retarget: str | None = None,
    headers: Mapping[str, str] | None = None,
    action_state: ActionState | None = None,
    action_trace: ActionTrace | None = None,
    policy: InteractionPolicy = APP_POLICY,
) -> InteractionResult:
    """Build an InteractionResult via Hedron ``swap``, with AR toast-host + policy."""
    effective_policy = policy or APP_POLICY
    return build_swap(
        content,
        toast=toast_oob(toast, tone=toast_tone, scope=toast_scope) if toast else None,
        oob=oob,
        push_url=push_url,
        redirect=redirect,
        status_code=status_code,
        region_id=region_id,
        swap=swap,
        reswap=reswap,
        retarget=retarget,
        headers=dict(headers) if headers is not None else None,
        action_state=action_state,
        action_trace=action_trace,
        policy=effective_policy,
        cache="no-store",
    )


def htmx_redirect(url: str) -> InteractionResult:
    """HX-Redirect InteractionResult with Data Mover policy defaults."""
    return build_swap(
        None,
        redirect=url,
        policy=APP_POLICY,
        cache="no-store",
    )


async def interaction_response(
    request: Request,
    result: InteractionResult,
    *,
    authenticated: bool = True,
    allow_undeclared_targets: bool = False,
) -> Response:
    """Render an InteractionResult through Hedron's public response API."""
    request.state.hedron_authenticated = authenticated
    return await render_interaction(
        request,
        result,
        mode=RenderMode.FRAGMENT,
        kind="component",
        policy=access_registry_security_policy(),
        authenticated=authenticated,
        fragment_regions=() if allow_undeclared_targets else APP_REGIONS,
        allow_undeclared_targets=allow_undeclared_targets,
    )
