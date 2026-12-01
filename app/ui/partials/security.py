"""Security page fragments."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal, cast

from fastapi import Request
from hedron import (
    ActionGroup,
    Alert,
    Avatar,
    Badge,
    Button,
    ClipboardCopy,
    Component,
    ComponentRef,
    Dialog,
    ErrorState,
    Expander,
    Form,
    FormField,
    FormGrid,
    Grid,
    GridItem,
    Heading,
    Inline,
    Lazy,
    LinkButton,
    Loading,
    ResourceList,
    ResourceRow,
    Section,
    Select,
    Stack,
    StateView,
    Text,
    TextInput,
    Timeline,
    html,
)
from hedron_core import HtmlAttrValue, NodeLike

from app.dependencies import AuthContext
from app.models import AuditEvent, DatabricksComputeAttempt, RefreshSession
from app.services.catalogs import require_catalog_provider
from app.services.secrets import (
    ConnectionEditHints,
    CredentialField,
    SecretProvider,
    connection_edit_revision,
)
from app.ui.design_system import DataMoverPageHeader as PageHeader
from app.ui.design_system import apply_design_recipe, stacked_surface, surface_card
from app.ui.forms import compact_password_input, csrf_hidden, submit_button
from app.ui.layout import INDICATOR, alert_box
from app.ui.presenters.feedback import connection_outcome
from app.ui.presenters.token_expiry import token_expiry_view
from app.ui.regions import SECURITY_ACTIVITY
from app.ui.tabs import NavigationTabs
from app.ui.urls import form_action, hx_attrs, mounted_path, page_href


def _password_field(
    label: str,
    field_id: str,
    *,
    autocomplete: str,
    error: str = "",
) -> NodeLike:
    return FormField(
        name=field_id,
        label=label,
        id=field_id,
        required=True,
        error=error or None,
        control=compact_password_input(
            field_id,
            id=field_id,
            autocomplete=autocomplete,
            required=True,
        ),
    )


def password_form(
    request: Request,
    *,
    csrf_token: str,
    error: str = "",
    success: str = "",
    field_errors: dict[str, str] | None = None,
) -> Component[Any]:
    field_errors = field_errors or {}
    if success:
        return Section(
            alert_box(success, kind="success"),
            LinkButton("Return to sign in", href=page_href(request, "/login")),
            id="password-form-region",
        )
    top_error = error if error and not field_errors else ""
    return Section(
        alert_box(top_error),
        Alert(
            "Password requirements: use 15–128 characters; avoid your email and common passwords.",
            tone="info",
        ),
        Form(
            csrf_hidden(csrf_token),
            _password_field(
                "Current password",
                "current_password",
                autocomplete="current-password",
                error=field_errors.get("current_password", ""),
            ),
            _password_field(
                "New password",
                "new_password",
                autocomplete="new-password",
                error=field_errors.get("new_password", ""),
            ),
            _password_field(
                "Confirm new password",
                "new_password_confirm",
                autocomplete="new-password",
                error=field_errors.get("new_password_confirm", ""),
            ),
            ActionGroup(submit_button("Change password"), align="end"),
            action=form_action(request, "profile/password"),
            method="post",
            **hx_attrs(
                request,
                path="profile/password",
                target="#password-form-region",
                sync="this:drop",
                indicator=INDICATOR,
            ),
        ),
        id="password-form-region",
    )


def _token_expiry_notice(provider: SecretProvider, secret: Any) -> NodeLike:
    if secret is None or not any(field.name == "token" for field in provider.fields):
        return None
    expiry = token_expiry_view(secret)
    if expiry.badge:
        return Alert(
            f"{expiry.badge}. {expiry.summary} Review or replace this token.",
            tone="danger" if expiry.tone == "danger" else "warning",
        )
    return Text(expiry.summary, role="caption", overflow="wrap", effect="none")


def secret_slot(
    request: Request,
    provider: SecretProvider,
    secret,
    *,
    csrf_token: str,
    error: str = "",
    success: str = "",
    field_errors: dict[str, str] | None = None,
    edit_hints: ConnectionEditHints | None = None,
    draft_values: Mapping[str, str] | None = None,
    draft_clears: set[str] | None = None,
    draft_secret_reentry: bool = False,
) -> Component[Any]:
    configured = secret is not None
    edit_hints = edit_hints or ConnectionEditHints(frozenset(), readable=False)
    field_errors = field_errors or {}
    draft_values = draft_values or {}
    draft_clears = draft_clears or set()
    top_error = error if error and not field_errors else ""
    if configured:
        metadata = (
            f"Access settings saved {secret.updated_at.strftime('%b %d, %Y at %H:%M')} UTC · "
            "Leave fields blank to keep saved values."
        )
    else:
        metadata = f"No {provider.label} credentials are available to your runs."

    def credential_field(field: CredentialField) -> NodeLike:
        field_id = f"{provider.name}-{field.name}"
        has_saved_value = configured and (
            not edit_hints.readable or field.name in edit_hints.present_fields
        )
        required = field.required and not configured
        placeholder = "•••••••• Saved" if has_saved_value else field.placeholder
        default = draft_values.get(field.name, "" if configured else field.default)
        help_text = None
        if field.options:
            options = [
                (option, dict(field.option_labels).get(option, option)) for option in field.options
            ]
            if configured:
                keep_label = "Keep saved value"
                if field.name == "startup_policy" and edit_hints.startup_policy:
                    saved_label = dict(field.option_labels).get(edit_hints.startup_policy, "")
                    keep_label = (
                        "Reset to manual (automatic startup disabled by operator)"
                        if edit_hints.startup_policy not in field.options
                        else f"Keep saved: {saved_label}"
                    )
                elif not has_saved_value:
                    keep_label = "Leave unchanged"
                options.insert(0, ("", keep_label))
            control = Select(field.name, options, id=field_id, required=required, value=default)
        elif field.input_type == "password":
            control = compact_password_input(
                field.name,
                id=field_id,
                autocomplete=field.autocomplete,
                required=required,
                placeholder=placeholder,
                value="",
                reveal_only_when_entered=True,
            )
        elif field.input_type == "datetime-local":
            control = html.input(
                name=field.name,
                id=field_id,
                type="datetime-local",
                value=default,
                class_="hedron-text-input",
            )
            help_text = (
                "New UTC date; blank keeps the saved date."
                if configured
                else "Optional. UTC date/time from the token page; used when expiry cannot be detected."
            )
            if configured and edit_hints.entered_expiry:
                help_text += f" Saved entered date: {edit_hints.entered_expiry}." + (
                    " Provider-reported expiry takes precedence."
                    if provider.name == "databricks"
                    else ""
                )
        else:
            control = TextInput(
                field.name,
                id=field_id,
                type=cast(
                    Literal["text", "email", "password", "search", "tel", "url"],
                    field.input_type,
                ),
                autocomplete="off" if configured else field.autocomplete,
                required=required,
                placeholder=placeholder,
                value=default,
            )
        field_node = FormField(
            name=field.name,
            label=field.label,
            id=field_id,
            required=required,
            error=field_errors.get(field.name) or None,
            help=help_text or ("Optional" if not field.required and not configured else None),
            control=control,
        )
        if configured and not field.required and not field.options and has_saved_value:
            clear_id = f"{field_id}-clear"
            return Stack(
                field_node,
                Inline(
                    html.input(
                        type="checkbox",
                        id=clear_id,
                        name=f"clear_{field.name}",
                        value="1",
                        checked=field.name in draft_clears,
                    ),
                    html.label(
                        "Clear entered expiry"
                        if field.name == "token_expires_at"
                        else "Reset to default"
                        if field.default
                        else "Clear saved value",
                        for_=clear_id,
                    ),
                    gap="xs",
                ),
                gap="xs",
            )
        return field_node

    credential_fields = [credential_field(field) for field in provider.fields]
    token_field_index = next(
        (index for index, field in enumerate(provider.fields) if field.name == "token"),
        None,
    )
    if token_field_index is not None:
        primary_fields = credential_fields[: token_field_index + 1]
        secondary_fields = credential_fields[token_field_index + 1 :]
        credential_layout: NodeLike = Stack(
            *primary_fields,
            (
                FormGrid(
                    *secondary_fields,
                    columns=2,
                    gap="sm",
                    alignment="natural",
                )
                if secondary_fields
                else None
            ),
            gap="sm",
        )
    elif provider.name == "postgres":
        credential_layout = Stack(
            FormGrid(*credential_fields[:3], columns=3, gap="sm", alignment="natural"),
            FormGrid(*credential_fields[3:5], columns=2, gap="sm", alignment="natural"),
            FormGrid(
                # A native Stack keeps each field's rows at their natural height
                # when a neighboring field has optional help text.
                *[Stack(field, gap="xs") for field in credential_fields[5:]],
                columns=2,
                gap="sm",
                alignment="natural",
            ),
            gap="md",
        )
    else:
        credential_layout = FormGrid(
            *credential_fields,
            columns=2,
            gap="sm",
            alignment="natural",
        )

    edit_guidance = {
        "databricks": (
            "Policy and expiry edits do not retest. Access edits do. Workspace changes require "
            "re-entering the token. Enter a new expiry when replacing the token."
        ),
        "postgres": (
            "Access changes are tested. Changing the server or TLS trust requires re-entering the password."
        ),
        "mss": (
            "Expiry-only edits do not retest. Access edits do. Server or TLS trust changes require "
            "re-entering the token. Enter a new expiry when replacing the token."
        ),
        "mcscop": (
            "Expiry-only edits do not retest. Access edits do. Server or TLS trust changes require "
            "re-entering the token. Enter a new expiry when replacing the token."
        ),
    }.get(provider.name, "Access changes are tested.")

    return apply_design_recipe(
        "data-mover-inset",
        stacked_surface(
            ActionGroup(
                Inline(
                    Avatar(
                        provider.label,
                        mark=provider.mark,
                        appearance="soft",
                        shape="rounded",
                    ),
                    Stack(
                        Heading(provider.label, level=3),
                        Text(provider.environment_variable, role="caption", overflow="truncate"),
                        gap="xs",
                    ),
                    gap="sm",
                ),
                Badge(
                    "Configured" if configured else "Not configured",
                    tone="success" if configured else "neutral",
                ),
                align="between",
                collapse="never",
            ),
            alert_box(top_error),
            alert_box(success, kind="success"),
            Text(
                "Re-enter any new credential you typed; secret values are not retained after an error.",
                role="caption",
                overflow="wrap",
                effect="none",
            )
            if draft_secret_reentry
            else None,
            Expander(
                "Where to find connection details",
                Text(provider.setup_hint, role="caption", effect="none"),
                open=False,
                enhance="native",
            )
            if provider.setup_hint
            else None,
            Text(metadata, role="caption", overflow="wrap", effect="none"),
            _token_expiry_notice(provider, secret),
            Alert(
                "The saved values cannot be read. Fill in the required fields and use Replace entire connection.",
                tone="warning",
            )
            if configured and not edit_hints.readable
            else None,
            Text(edit_guidance, role="caption", overflow="wrap", effect="none")
            if configured
            else None,
            Form(
                csrf_hidden(csrf_token),
                html.input(
                    type="hidden", name="edit_revision", value=connection_edit_revision(secret)
                )
                if configured
                else None,
                credential_layout,
                ActionGroup(
                    Button(
                        "Save changes" if configured else "Save and test connection",
                        size="sm",
                        type="submit",
                    ),
                    Button(
                        "Replace entire connection",
                        type="submit",
                        variant="secondary",
                        size="sm",
                        attrs={"name": "replace_all", "value": "1"},
                    )
                    if configured and not edit_hints.readable
                    else None,
                    (
                        Button(
                            "Delete connection",
                            type="button",
                            variant="danger",
                            appearance="outline",
                            size="sm",
                            attrs={"data-hedron-dialog-open": f"#delete-secret-{provider.name}"},
                        )
                        if configured
                        else None
                    ),
                    gap="xs",
                    collapse="never",
                ),
                action=form_action(request, f"security/secrets/{provider.name}"),
                method="post",
                **hx_attrs(
                    request,
                    path=f"security/secrets/{provider.name}",
                    target=f"#secret-slot-{provider.name}",
                    sync=f"#secret-slot-{provider.name}:drop",
                    indicator=INDICATOR,
                ),
            ),
            (
                Stack(
                    Alert(
                        "Starting compute may incur Databricks charges. Data Mover will not stop it; Databricks retains lifecycle control.",
                        tone="warning",
                        appearance="soft",
                    ),
                    Form(
                        csrf_hidden(csrf_token),
                        Button(
                            "Start selected Databricks compute",
                            type="submit",
                            variant="secondary",
                            size="sm",
                        ),
                        action=form_action(request, "security/secrets/databricks/start"),
                        method="post",
                        **hx_attrs(
                            request,
                            path="security/secrets/databricks/start",
                            target="#connection-status-list",
                            indicator=INDICATOR,
                        ),
                    ),
                    gap="xs",
                )
                if provider.name == "databricks" and configured
                else None
            ),
            (
                Dialog(
                    f"Delete {provider.label} connection",
                    html.p(
                        f"Delete your {provider.label} credentials? Runs using them will stop working."
                    ),
                    Form(
                        csrf_hidden(csrf_token),
                        Button("Delete connection", variant="danger", type="submit"),
                        action=form_action(request, f"security/secrets/{provider.name}/delete"),
                        method="post",
                        **hx_attrs(
                            request,
                            path=f"security/secrets/{provider.name}/delete",
                            target=f"#secret-slot-{provider.name}",
                            sync=f"#secret-slot-{provider.name}:drop",
                            indicator=INDICATOR,
                        ),
                    ),
                    id=f"delete-secret-{provider.name}",
                    open=False,
                )
                if configured
                else html.div()
            ),
            id=f"secret-slot-{provider.name}",
        ),
    )


def connection_status_list(
    request: Request,
    secret_slots,
    *,
    csrf_token: str,
    compute_attempts: list[DatabricksComputeAttempt] | None = None,
    oob: bool = False,
    region_id: str | None = "connection-status-list",
) -> NodeLike:
    rows: list[NodeLike] = []
    for provider, secret in secret_slots:
        catalog = require_catalog_provider(provider.name)
        configured = secret is not None
        outcome = connection_outcome(secret)
        connected = configured and secret.validation_status == "connected"
        failed = configured and secret.validation_status == "failed"
        incomplete = bool(
            configured and outcome is not None and str(outcome.code) == "connection_test_incomplete"
        )
        runtime_state = str(getattr(secret, "runtime_status", "") or "").upper()
        databricks_sql_ready = runtime_state in {"RUNNING", "RESIZING"}
        startup_failed = runtime_state in {"FAILED", "TIMED_OUT"}
        databricks_runtime_visible = provider.name == "databricks" and configured
        status_label = (
            "SQL ready"
            if databricks_runtime_visible and databricks_sql_ready
            else "Compute starting"
            if databricks_runtime_visible and runtime_state in {"STARTING", "PENDING"}
            else "Compute stopping"
            if databricks_runtime_visible and runtime_state == "STOPPING"
            else "Compute stopped"
            if databricks_runtime_visible and runtime_state in {"STOPPED", "TERMINATED"}
            else "Startup timed out"
            if databricks_runtime_visible and runtime_state == "TIMED_OUT"
            else "Readiness checks stopped"
            if databricks_runtime_visible and runtime_state == "OBSERVATION_CANCELLED"
            else "Startup failed"
            if databricks_runtime_visible and runtime_state == "FAILED"
            else "Connected"
            if connected
            else "Failed"
            if failed
            else "Needs setup"
            if incomplete
            else "Untested"
            if configured
            else "Not configured"
        )
        status_tone = (
            "success"
            if connected and (provider.name != "databricks" or databricks_sql_ready)
            else "danger"
            if databricks_runtime_visible and startup_failed
            else "warning"
            if databricks_runtime_visible and runtime_state == "OBSERVATION_CANCELLED"
            else "warning"
            if databricks_runtime_visible and runtime_state and not databricks_sql_ready
            else "warning"
            if connected and provider.name == "databricks"
            else "danger"
            if failed
            else "warning"
            if incomplete
            else "warning"
            if configured
            else "neutral"
        )
        if provider.name == "databricks" and configured:
            checked = (
                f"status checked {secret.runtime_updated_at.strftime('%b %d at %H:%M')}"
                if secret.runtime_updated_at
                else "compute status not checked yet"
            )
            runtime_detail = (
                f"Compute status: {runtime_state.replace('_', ' ').lower()} · {checked}"
                if runtime_state
                else "Test the connection before browsing objects or running."
            )
            validation_detail = (
                f"{secret.validation_scope or 'Provider authentication'} · {secret.validation_message}"
                if secret.validated_at
                else "Connection credentials are saved."
            )
            detail = f"{validation_detail} · {runtime_detail}"
        elif configured and secret.validated_at:
            checked = f"Checked {secret.validated_at.strftime('%b %d at %H:%M')}"
            if connected:
                detail = f"{secret.validation_scope or 'Provider connectivity'} · {checked}"
            else:
                message = (
                    f"{outcome.title} {outcome.message}" if outcome else secret.validation_message
                )
                detail = f"{message} · {checked}"
        elif configured:
            detail = (
                outcome.message
                if outcome
                else "Test the connection before browsing objects or running."
            )
        else:
            detail = "Add credentials before Data Mover can inspect remote objects."

        actions: list[NodeLike] = []
        if configured:
            actions.append(
                Form(
                    csrf_hidden(csrf_token),
                    Button(
                        "Test connection",
                        variant="secondary",
                        size="sm",
                        type="submit",
                        id=f"test-connection-{provider.name}",
                    ),
                    action=form_action(request, f"security/secrets/{provider.name}/test"),
                    method="post",
                    **hx_attrs(
                        request,
                        path=f"security/secrets/{provider.name}/test",
                        target="#connection-status-list",
                        sync="#connection-status-list:drop",
                        disabled_elt=f"#test-connection-{provider.name}",
                        indicator=INDICATOR,
                    ),
                )
            )
        if outcome is not None and outcome.reference_id:
            actions.append(ClipboardCopy(outcome.reference_id, label="Copy reference"))

        expiry = (
            token_expiry_view(secret)
            if configured and any(field.name == "token" for field in provider.fields)
            else None
        )
        if expiry is not None:
            detail = f"{detail} · {expiry.summary}"
        rows.append(
            ResourceRow(
                provider.label,
                description=f"{catalog.technology} · {detail}",
                mark=provider.mark,
                meta=Inline(
                    Badge(status_label, tone=status_tone),
                    Badge(expiry.badge, tone=expiry.tone) if expiry and expiry.badge else None,
                    gap="xs",
                ),
                actions=ActionGroup(
                    *actions,
                    align="end",
                    gap="xs",
                    collapse="never",
                ),
                density="compact",
            )
        )

    attrs: dict[str, HtmlAttrValue] = {"id": region_id}
    if oob:
        attrs["hx-swap-oob"] = "outerHTML"
    attempt_history = []
    attempt_controls = []
    for attempt in compute_attempts or []:
        requested = attempt.requested_at.strftime("%b %d at %H:%M")
        state = str(attempt.status or "unknown").replace("_", " ").title()
        last_state = str(attempt.last_state or "unknown").replace("_", " ")
        detail = (
            f"{attempt.compute_kind.replace('_', ' ').title()} · {attempt.compute_id} · "
            f"{attempt.poll_count:,} readiness check(s) · last provider state {last_state}"
        )
        if attempt.error_code:
            detail += f" · {attempt.error_code.replace('_', ' ')}"
        attempt_history.append((requested, state, detail))
        if attempt.status == "starting":
            attempt_controls.append(
                Form(
                    csrf_hidden(csrf_token),
                    Button(
                        "Stop readiness checks",
                        type="submit",
                        variant="secondary",
                        size="sm",
                    ),
                    action=form_action(
                        request,
                        f"security/secrets/databricks/start/{attempt.id}/cancel",
                    ),
                    method="post",
                    **hx_attrs(
                        request,
                        path=f"security/secrets/databricks/start/{attempt.id}/cancel",
                        target="#connection-status-list",
                        sync="#connection-status-list:drop",
                        indicator=INDICATOR,
                    ),
                )
            )
        elif attempt.status == "cancelled" and attempt.active_key:
            attempt_controls.append(
                Form(
                    csrf_hidden(csrf_token),
                    Button(
                        "Resume readiness checks",
                        type="submit",
                        variant="secondary",
                        size="sm",
                    ),
                    action=form_action(
                        request,
                        f"security/secrets/databricks/start/{attempt.id}/resume",
                    ),
                    method="post",
                    **hx_attrs(
                        request,
                        path=f"security/secrets/databricks/start/{attempt.id}/resume",
                        target="#connection-status-list",
                        sync="#connection-status-list:drop",
                        indicator=INDICATOR,
                    ),
                )
            )

    return html.div(
        ResourceList(
            *rows,
            label="Connection readiness",
            density="compact",
        ),
        (
            Expander(
                "Databricks startup history",
                Text(
                    "This owner-scoped history records explicit start requests and readiness checks. "
                    "Data Mover does not stop or change compute.",
                    role="caption",
                    overflow="wrap",
                ),
                Timeline(attempt_history, label="Databricks startup attempts"),
                Stack(
                    Text(
                        "Stopping checks does not stop compute at Databricks. Resuming checks keeps the original startup deadline.",
                        role="caption",
                        overflow="wrap",
                    ),
                    *attempt_controls,
                    gap="xs",
                )
                if attempt_controls
                else None,
                open=False,
                enhance="native",
            )
            if attempt_history
            else None
        ),
        **attrs,
    )


def session_list(
    request: Request,
    sessions: list[RefreshSession],
    *,
    auth: AuthContext,
    csrf_token: str,
) -> Component[Any]:
    rows: list[NodeLike] = []
    for session in sessions:
        is_current = session.id == auth.session.id
        if is_current:
            meta_node: NodeLike = Badge("Current", tone="success")
            action_node: NodeLike = None
        else:
            meta_node = Badge("Active", tone="info")
            dialog_id = f"revoke-session-{session.id}"
            action_node = html.div(
                Button(
                    "Revoke",
                    type="button",
                    variant="danger",
                    size="sm",
                    attrs={"data-hedron-dialog-open": f"#{dialog_id}"},
                ),
                Dialog(
                    "Revoke session",
                    html.p("Revoke this browser session? The device will need to sign in again."),
                    Form(
                        csrf_hidden(csrf_token),
                        Button(
                            "Revoke session",
                            variant="danger",
                            size="sm",
                            type="submit",
                        ),
                        action=form_action(request, f"profile/sessions/{session.id}/revoke"),
                        method="post",
                        **hx_attrs(
                            request,
                            path=f"profile/sessions/{session.id}/revoke",
                            target="#session-list",
                            sync="#session-list:drop",
                            indicator=INDICATOR,
                        ),
                    ),
                    id=dialog_id,
                    open=False,
                ),
            )
        rows.append(
            ResourceRow(
                "Current session" if is_current else "Browser session",
                description=(
                    f"{(session.user_agent or 'Unknown client')[:90]} · Last active "
                    f"{session.last_seen_at.strftime('%b %d, %Y %H:%M')} · "
                    f"{session.source_ip or 'source unavailable'}"
                ),
                meta=meta_node,
                actions=action_node,
                density="comfortable",
            )
        )
    if not rows:
        return Section(
            StateView(
                "No active sessions.",
                kind="empty",
                description="New browser and client sessions will appear here.",
            ),
            id="session-list",
        )
    return ResourceList(
        *rows,
        label="Active sessions",
        density="comfortable",
        id="session-list",
    )


def session_count(sessions: list[RefreshSession], *, oob: bool = False) -> NodeLike:
    attrs: dict[str, HtmlAttrValue] = {"id": "session-count"}
    if oob:
        attrs["hx-swap-oob"] = "outerHTML"
    return html.span(Badge(str(len(sessions)), tone="info"), **attrs)


def security_activity(
    request: Request | None,
    events: list[AuditEvent],
    *,
    oob: bool = False,
    with_polling: bool = True,
    region_id: str | None = "security-activity",
) -> NodeLike:
    attrs: dict[str, HtmlAttrValue] = {}
    if region_id is not None:
        attrs["id"] = region_id
    if oob:
        attrs["hx-swap-oob"] = "outerHTML"
    if with_polling and request is not None:
        attrs.update(
            hx_attrs(
                request,
                path="profile/activity",
                method="get",
                target="#security-activity",
                swap="outerHTML",
                polling=30,
                indicator=INDICATOR,
            )
        )
    entries: list[tuple[str, str, NodeLike]] = []
    for event in events:
        words = event.event_type.replace(".", " ").replace("_", " ").split()
        title = " ".join(
            word.upper() if word.casefold() in {"api", "csv", "ip", "mfa", "sso"} else word.title()
            for word in words
        )
        entries.append(
            (
                event.occurred_at.strftime("%b %d, %Y at %H:%M"),
                title,
                Badge(
                    event.outcome,
                    tone=(
                        "success"
                        if event.outcome == "success"
                        else "danger"
                        if event.outcome == "failure"
                        else "info"
                    ),
                ),
            )
        )
    content: NodeLike
    if entries:
        content = Timeline(entries, label="Recent security activity")
    else:
        content = StateView(
            "No recent security activity.",
            kind="empty",
            description="Security-relevant account events will appear here.",
        )
    return html.div(content, **attrs)


def security_activity_error(
    request: Request,
    message: str = "Could not load security activity.",
    *,
    region_id: str | None = "security-activity",
) -> NodeLike:
    """ErrorState wrapped so Lazy outerHTML swaps keep a stable region id."""
    activity_path = mounted_path(request, "/profile/activity")
    attrs: dict[str, HtmlAttrValue] = {
        "data": {"lazy-error": "security-activity"},
        **hx_attrs(
            request,
            path="profile/activity",
            method="get",
            target="#security-activity",
            swap="outerHTML",
            polling=30,
            indicator=INDICATOR,
        ),
    }
    if region_id is not None:
        attrs["id"] = region_id
    return html.div(
        ErrorState(
            message,
            retry_href=activity_path,
            target="#security-activity",
        ),
        **attrs,
    )


def security_activity_refresh(request: Request) -> NodeLike:
    return ActionGroup(
        Button(
            "Refresh",
            type="button",
            variant="secondary",
            size="sm",
            attrs=hx_attrs(
                request,
                path="/profile/activity",
                method="get",
                target=SECURITY_ACTIVITY.selector,
                swap="outerHTML",
            ),
        ),
        align="end",
    )


def security_activity_lazy(request: Request) -> Lazy:
    """Deferred activity panel loaded via Hedron Lazy after first paint."""
    return Lazy(
        ref=ComponentRef(
            logical_id="security-activity",
            path=mounted_path(request, "/profile/activity"),
            swap="innerHTML",
        ),
        placeholder=Loading("Loading activity…"),
        target_id="security-activity",
    )


def security_tabs(
    request: Request,
    *,
    csrf_token: str,
    secret_slots,
    compute_attempts: list[DatabricksComputeAttempt] | None = None,
    secret_feedback: Mapping[str, Mapping[str, Any]] | None = None,
    edit_hints: Mapping[str, ConnectionEditHints] | None = None,
) -> NavigationTabs:
    secret_feedback = secret_feedback or {}
    edit_hints = edit_hints or {}

    def render_slot(provider, secret) -> NodeLike:
        feedback = secret_feedback.get(provider.name, {})
        return secret_slot(
            request,
            provider,
            secret,
            csrf_token=csrf_token,
            edit_hints=edit_hints.get(provider.name),
            error=str(feedback.get("error", "")),
            field_errors=dict(feedback.get("field_errors", {})),
            draft_values=feedback.get("draft_values"),
            draft_clears=set(feedback.get("draft_clears", set())),
            draft_secret_reentry=bool(feedback.get("draft_secret_reentry", False)),
        )

    panels: list[tuple[str, NodeLike]] = [
        (
            "Credentials",
            surface_card(
                PageHeader(
                    "Remote connections",
                    eyebrow="Encrypted credentials",
                    description=(
                        "Add each system once. Connection credentials stay encrypted at rest. "
                        "Saved values stay hidden; enter only the fields you want to change."
                    ),
                    level=2,
                    density="compact",
                    meta=Badge(f"{len(secret_slots)} providers", tone="neutral"),
                ),
                Stack(
                    Grid(
                        *[
                            render_slot(p, s)
                            for p, s in secret_slots
                            if p.name not in {"postgres", "databricks"}
                        ],
                        columns={"base": 1, "xl": 2},
                        gap="md",
                    ),
                    *[
                        render_slot(p, s)
                        for p, s in secret_slots
                        if p.name in {"postgres", "databricks"}
                    ],
                    gap="md",
                ),
            ),
        )
    ]
    panels.append(
        (
            "Status",
            surface_card(
                PageHeader(
                    "Connection status",
                    eyebrow="Runtime readiness",
                    description=(
                        "Test saved credentials before browsing remote objects or running a "
                        "transfer."
                    ),
                    level=2,
                    density="compact",
                    meta=Badge("On-demand checks", tone="info"),
                ),
                connection_status_list(
                    request,
                    secret_slots,
                    csrf_token=csrf_token,
                    compute_attempts=compute_attempts,
                ),
            ),
        )
    )
    return NavigationTabs(*panels, id="security-tabs")


def account_tabs(
    request: Request,
    *,
    csrf_token: str,
    local_password: bool,
    sessions: list[RefreshSession],
    auth: AuthContext,
    profile_content: NodeLike,
    active: str = "Profile",
    password_error: str = "",
    password_field_errors: dict[str, str] | None = None,
) -> NavigationTabs:
    panels: list[tuple[str, NodeLike]] = [("Profile", profile_content)]
    if local_password:
        panels.append(
            (
                "Password",
                surface_card(
                    Grid(
                        GridItem(
                            PageHeader(
                                "Change password",
                                eyebrow="Account security",
                                description=(
                                    "Changing your password signs out every active session, "
                                    "including this one."
                                ),
                                level=2,
                                density="compact",
                            ),
                            align="start",
                        ),
                        password_form(
                            request,
                            csrf_token=csrf_token,
                            error=password_error,
                            field_errors=password_field_errors,
                        ),
                        columns={"base": 1, "xl": 2},
                        gap="xl",
                    ),
                ),
            )
        )
    panels.append(
        (
            "Sessions",
            surface_card(
                PageHeader(
                    "Active sessions",
                    eyebrow="Signed-in devices",
                    description="Revoke any browser or client you no longer recognize.",
                    level=2,
                    density="compact",
                    meta=session_count(sessions),
                ),
                session_list(request, sessions, auth=auth, csrf_token=csrf_token),
            ),
        )
    )
    panels.append(
        (
            "Activity",
            surface_card(
                PageHeader(
                    "Recent security activity",
                    eyebrow="Account event log",
                    description="Review the latest security-relevant events for your account.",
                    level=2,
                    density="compact",
                    actions=security_activity_refresh(request),
                ),
                security_activity_lazy(request),
            ),
        )
    )
    panel_names = {name for name, _ in panels}
    return NavigationTabs(
        *panels,
        active=active if active in panel_names else "Profile",
        id="account-tabs",
    )
