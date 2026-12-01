"""Admin audit log fragments."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlencode

from fastapi import Request
from hedron import (
    ActionGroup,
    Badge,
    Button,
    Component,
    ComponentRef,
    ErrorState,
    Expander,
    Form,
    FormField,
    FormGrid,
    Lazy,
    LinkButton,
    Loading,
    OobUpdate,
    Section,
    Stack,
    StateView,
    Table,
    TableColumn,
    Text,
    TextInput,
    html,
)
from hedron_core import HtmlAttrValue, NodeLike

from app.models import AuditEvent
from app.operational_errors import OPERATIONAL_ERROR_PREFIX
from app.services.audit import ADMIN_USER_ROLES_CHANGED
from app.ui.design_system import DataMoverPageHeader as PageHeader
from app.ui.design_system import apply_data_recipe
from app.ui.forms import submit_button
from app.ui.layout import INDICATOR
from app.ui.partials.shared import _filter_base_path, hedron_pagination
from app.ui.regions import AUDIT_REFRESH, AUDIT_RESULTS
from app.ui.urls import form_action, hx_attrs, mounted_path, page_href


def _audit_event_detail(event: AuditEvent) -> str:
    try:
        detail = json.loads(event.detail or "{}")
    except json.JSONDecodeError:
        detail = {}
    if not isinstance(detail, dict):
        detail = {"value": detail}

    actor_user_id = getattr(event, "actor_user_id", None)
    target_user_id = getattr(event, "target_user_id", None)
    associated_user_id = target_user_id or actor_user_id
    if associated_user_id is not None:
        detail.setdefault("user_id", associated_user_id)
    if actor_user_id is not None and target_user_id is not None and actor_user_id != target_user_id:
        detail.setdefault("actor_user_id", actor_user_id)
        detail.setdefault("target_user_id", target_user_id)
    return json.dumps(detail, separators=(",", ":"), sort_keys=True)


def _audit_event_disclosure(event: AuditEvent) -> NodeLike:
    detail = _audit_event_detail(event)
    content: NodeLike = html.code(detail)
    if event.event_type.startswith(OPERATIONAL_ERROR_PREFIX):
        facts = json.loads(detail)
        reference = str(facts.get("reference_id") or event.request_id or event.id)
        report = json.dumps(
            {
                "event": event.event_type,
                "occurred_at_utc": event.occurred_at.isoformat() + "Z",
                "outcome": event.outcome,
                "event_id": event.id,
                "source_ip": event.source_ip,
                **facts,
            },
            indent=2,
            sort_keys=True,
        )
        content = html.div(
            Stack(
                Text(f"Reference: {reference}", overflow="wrap"),
                *(
                    Text(f"{label}: {facts[key]}", overflow="wrap")
                    for key, label in (
                        ("error_code", "Error code"),
                        ("provider", "Provider"),
                        ("operation", "Operation"),
                        ("route", "Route"),
                        ("stage", "Stage"),
                        ("status", "HTTP status"),
                        ("http_request_status", "HTTP status"),
                        ("exception_type", "Exception"),
                    )
                    if facts.get(key) not in (None, "")
                ),
                Button(
                    "Copy error details",
                    type="button",
                    variant="secondary",
                    size="sm",
                    attrs={"data-audit-error-copy": "true"},
                ),
                Expander(
                    "Full diagnostic report",
                    html.textarea(
                        report,
                        readonly=True,
                        rows=10,
                        cols=36,
                        aria={"label": "Detailed error report"},
                        data={"audit-error-report": "true"},
                    ),
                    open=False,
                    enhance="native",
                ),
                html.span("", role="status", data={"audit-error-copy-status": "true"}),
                gap="sm",
            ),
            data={"audit-error-detail": "true"},
        )
        return Expander("View error details", content, open=False, enhance="native")
    if event.event_type == ADMIN_USER_ROLES_CHANGED:
        actor_email = event.actor.email_original if event.actor else "Account unavailable"
        target_email = event.target.email_original if event.target else "Account unavailable"
        content = Stack(
            html.dl(
                html.dt("Granted by"),
                html.dd(Text(actor_email, overflow="wrap")),
                html.dt("Promoted account"),
                html.dd(Text(target_email, overflow="wrap")),
            ),
            content,
            gap="sm",
        )
    elif detail == "{}":
        return "No additional details"
    return Expander("View details", content, open=False, enhance="native")


def _audit_results_path(
    request: Request, *, event_type: str = "", outcome: str = "", page: int = 1
) -> str:
    params: dict[str, str] = {}
    if event_type:
        params["event_type"] = event_type
    if outcome:
        params["outcome"] = outcome
    if page > 1:
        params["page"] = str(page)
    path = mounted_path(request, "/admin/audit/results")
    return path + (f"?{urlencode(params)}" if params else "")


def audit_match_count(total: int, *, oob: bool = False) -> NodeLike:
    attrs: dict[str, HtmlAttrValue] = {"id": "audit-match-count"}
    if oob:
        attrs["hx-swap-oob"] = "outerHTML"
    noun = "event" if total == 1 else "events"
    return html.span(Badge(f"{total} matching {noun}", tone="info"), **attrs)


def audit_refresh_button(
    request: Request,
    *,
    event_type: str = "",
    outcome: str = "",
    page: int = 1,
    region_id: str | None = AUDIT_REFRESH.id,
) -> NodeLike:
    path = _audit_results_path(request, event_type=event_type, outcome=outcome, page=page)
    return ActionGroup(
        Button(
            "Refresh",
            type="button",
            variant="secondary",
            size="sm",
            attrs=hx_attrs(
                request,
                path=path,
                method="get",
                target=AUDIT_RESULTS.selector,
                swap="outerHTML",
            ),
        ),
        align="end",
        id=region_id,
    )


def audit_refresh_oob(
    request: Request, *, event_type: str = "", outcome: str = "", page: int = 1
) -> OobUpdate:
    return OobUpdate(
        content=audit_refresh_button(
            request, event_type=event_type, outcome=outcome, page=page, region_id=None
        ),
        element_id=AUDIT_REFRESH.id,
        swap="outerHTML",
    )


def audit_panel(
    request: Request,
    events: list[AuditEvent],
    *,
    event_type_filter: str,
    outcome_filter: str,
    current_page: int,
    page_count: int,
    total_events: int,
    page_size: int = 50,
    lazy: bool = False,
) -> NodeLike:
    """Audit panel with RefreshButton outside the swappable results region."""
    refresh = audit_refresh_button(
        request,
        event_type=event_type_filter,
        outcome=outcome_filter,
        page=current_page,
    )
    body: NodeLike
    if lazy:
        body = audit_results_lazy(
            request,
            event_type=event_type_filter,
            outcome=outcome_filter,
            page=current_page,
        )
    else:
        body = audit_results(
            request,
            events,
            event_type_filter=event_type_filter,
            outcome_filter=outcome_filter,
            current_page=current_page,
            page_count=page_count,
            total_events=total_events,
            page_size=page_size,
        )
    return Stack(
        PageHeader(
            "Event log",
            eyebrow="Security and operations",
            description="Review security activity and detailed application failures.",
            level=2,
            density="compact",
            actions=refresh,
        ),
        body,
        gap="lg",
    )


def audit_results(
    request: Request,
    events: list[AuditEvent],
    *,
    event_type_filter: str,
    outcome_filter: str,
    current_page: int,
    page_count: int,
    total_events: int,
    page_size: int = 50,
    region_id: str | None = "audit-results-region",
) -> Component[Any]:
    return Section(
        _audit_filter_form(request, event_type_filter, outcome_filter),
        audit_results_body(
            request,
            events,
            event_type_filter=event_type_filter,
            outcome_filter=outcome_filter,
            current_page=current_page,
            page_count=page_count,
            total_events=total_events,
            page_size=page_size,
        ),
        id=region_id,
    )


def _audit_filter_form(request: Request, event_type_filter: str, outcome_filter: str) -> Form:
    return Form(
        FormGrid(
            FormField(
                name="event_type",
                label="Event type or reference",
                id="event-type-filter",
                control=TextInput(
                    "event_type",
                    id="event-type-filter",
                    value=event_type_filter,
                    placeholder="auth.login, error., or ref-…",
                    autocomplete="off",
                ),
            ),
            FormField(
                name="outcome",
                label="Outcome",
                id="outcome-filter",
                control=TextInput(
                    "outcome",
                    id="outcome-filter",
                    value=outcome_filter,
                    placeholder="success",
                    autocomplete="off",
                ),
            ),
            columns=2,
            gap="sm",
        ),
        ActionGroup(
            submit_button("Apply filters", variant="secondary", size="sm"),
            LinkButton(
                "Errors only",
                href=page_href(request, "/admin/audit?event_type=error."),
                appearance="outline",
                size="sm",
                attrs=hx_attrs(
                    request,
                    method="get",
                    path="/admin/audit?event_type=error.",
                    target="#audit-results-region",
                    push_url=True,
                    indicator=INDICATOR,
                ),
            ),
            (
                LinkButton(
                    "Clear",
                    href=page_href(request, "admin/audit"),
                    size="sm",
                    appearance="outline",
                    attrs=hx_attrs(
                        request,
                        method="get",
                        path="admin/audit",
                        target="#audit-results-region",
                        push_url=True,
                        indicator=INDICATOR,
                    ),
                )
                if event_type_filter or outcome_filter
                else html.div()
            ),
            align="end",
        ),
        action=form_action(request, "admin/audit"),
        method="get",
        aria={"label": "Filter audit events"},
        **hx_attrs(
            request,
            method="get",
            path="admin/audit",
            trigger="submit, input changed delay:350ms",
            target="#audit-results-region",
            push_url=True,
            sync="this:replace",
            indicator=INDICATOR,
        ),
    )


def audit_results_body(
    request: Request,
    events: list[AuditEvent],
    *,
    event_type_filter: str,
    outcome_filter: str,
    current_page: int,
    page_count: int,
    total_events: int,
    page_size: int = 50,
) -> NodeLike:
    _ = page_count
    results: NodeLike
    if events:
        rows: list[list[NodeLike]] = []
        for event in events:
            rows.append(
                [
                    html.time(
                        html.span(event.occurred_at.strftime("%b\u00a0%d")),
                        html.br(),
                        html.span(event.occurred_at.strftime("%H:%M")),
                        datetime=event.occurred_at.isoformat(),
                    ),
                    event.event_type,
                    Badge(
                        event.outcome,
                        tone=(
                            "success"
                            if event.outcome == "success"
                            else "danger"
                            if event.outcome in {"failure", "failed", "error", "rejected"}
                            else "warning"
                            if event.outcome
                            in {"blocked", "uncertain", "rate_limited", "recoverable"}
                            else "neutral"
                        ),
                    ),
                    event.source_ip or "—",
                    _audit_event_disclosure(event),
                ]
            )
        results = apply_data_recipe(
            Table(
                rows=rows,
                columns=[
                    TableColumn(header="When", size="narrow"),
                    TableColumn(header="Event"),
                    TableColumn(header="Outcome", size="narrow"),
                    TableColumn(header="Source", size="narrow"),
                    TableColumn(header="Detail", size="wide"),
                ],
                density="compact",
                sticky_header=True,
                zebra=True,
            )
        )
    else:
        results = StateView(
            f"No events ({total_events} total).",
            kind="empty",
            description="Adjust the filters or wait for new application activity.",
        )
    base = _filter_base_path(
        request,
        "/admin/audit",
        event_type=event_type_filter,
        outcome=outcome_filter,
    )
    poll_path = _filter_base_path(
        request,
        "/admin/audit",
        event_type=event_type_filter,
        outcome=outcome_filter,
        page=str(current_page),
    )
    return html.div(
        results,
        hedron_pagination(
            page=current_page,
            page_size=page_size,
            total=total_events,
            base_path=base,
            target="#audit-results-body",
        ),
        id="audit-results-body",
        **hx_attrs(
            request,
            method="get",
            path=poll_path,
            target="#audit-results-body",
            swap="outerHTML",
            polling=45,
            indicator=INDICATOR,
        ),
    )


def audit_results_error(
    request: Request,
    message: str = "Could not load audit activity.",
    *,
    event_type: str = "",
    outcome: str = "",
    page: int = 1,
    region_id: str | None = "audit-results-region",
) -> NodeLike:
    path = _audit_results_path(request, event_type=event_type, outcome=outcome, page=page)
    poll_path = _filter_base_path(
        request,
        "/admin/audit",
        event_type=event_type,
        outcome=outcome,
        page=str(page),
    )
    attrs: dict[str, HtmlAttrValue] = {
        "data": {"lazy-error": "audit-results-region"},
        **hx_attrs(
            request,
            method="get",
            path=poll_path,
            target="#audit-results-region",
            swap="outerHTML",
            polling=45,
            indicator=INDICATOR,
        ),
    }
    if region_id is not None:
        attrs["id"] = region_id
    return html.div(
        ErrorState(message, retry_href=path, target="#audit-results-region"),
        **attrs,
    )


def audit_results_lazy(
    request: Request, *, event_type: str = "", outcome: str = "", page: int = 1
) -> Lazy:
    path = _audit_results_path(request, event_type=event_type, outcome=outcome, page=page)
    return Lazy(
        ref=ComponentRef(
            logical_id="audit-results",
            path=path,
            swap="innerHTML",
        ),
        placeholder=Loading("Loading audit activity…"),
        target_id="audit-results-region",
    )
