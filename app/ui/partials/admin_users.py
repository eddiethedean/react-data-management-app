"""Admin user directory and invitation fragments."""

from __future__ import annotations

from typing import Any

from fastapi import Request
from hedron import (
    ActionGroup,
    Badge,
    Button,
    Component,
    Dialog,
    Form,
    FormField,
    FormGrid,
    ResourceList,
    ResourceRow,
    Section,
    Select,
    Stack,
    StateView,
    Table,
    TableColumn,
    Text,
    TextInput,
    html,
)
from hedron_core import HtmlAttrValue, NodeLike

from app.models import Invitation, Role, User, UserStatus
from app.services.auth_common import ADMINISTRATOR_ROLE
from app.services.user_roles import is_promotion_eligible
from app.ui.design_system import DataMoverPageHeader as PageHeader
from app.ui.design_system import apply_data_recipe
from app.ui.forms import csrf_hidden, hidden_field, submit_button
from app.ui.layout import INDICATOR, alert_box
from app.ui.partials.shared import _filter_base_path, hedron_pagination
from app.ui.regions import PROMOTION_DIALOG_FEEDBACK, USER_DIRECTORY_BODY
from app.ui.urls import USER_PROMOTION_PATH, form_action, hx_attrs

PROMOTION_DIALOG_ID = "administrator-promotion"


def user_match_count(total: int, *, oob: bool = False) -> NodeLike:
    attrs: dict[str, HtmlAttrValue] = {"id": "user-match-count"}
    if oob:
        attrs["hx-swap-oob"] = "outerHTML"
    noun = "account" if total == 1 else "accounts"
    return html.span(Badge(f"{total} matching {noun}", tone="info"), **attrs)


def promotion_feedback(message: str, *, code: str, retryable: bool) -> NodeLike:
    return html.div(
        alert_box(message),
        tabindex=-1,
        data={"promotion-error": code, "promotion-retryable": "true" if retryable else "false"},
    )


def _promotion_dialog(*, csrf_token: str, query: str, status_filter: str, page: int) -> Dialog:
    fragment_attrs: dict[str, Any] = {
        "hx-target": USER_DIRECTORY_BODY.selector,
        "hx-swap": "outerHTML",
        "hx-indicator": INDICATOR,
        "hx-request": '{"timeout":45000}',
    }
    return Dialog(
        "Make administrator",
        Stack(
            html.p(
                "Make ", html.strong(data={"promotion-account-label": "true"}), " an administrator?"
            ),
            html.p(
                "This account will be able to manage users, invitations, and the application-wide "
                "audit log. Their current sessions will end, and they must sign in again."
            ),
            html.div(id=PROMOTION_DIALOG_FEEDBACK.id),
            Form(
                csrf_hidden(csrf_token),
                hidden_field("q", query),
                hidden_field("status", status_filter),
                hidden_field("page", str(page)),
                ActionGroup(
                    Button(
                        "Cancel",
                        type="button",
                        variant="secondary",
                        attrs={"data-promotion-cancel": "true"},
                    ),
                    Button(
                        "Make administrator",
                        type="submit",
                        disabled=True,
                        attrs={"data-promotion-confirm": "true"},
                    ),
                    align="end",
                ),
                method="post",
                data={"promotion-form": "true"},
                **fragment_attrs,
            ),
            gap="sm",
        ),
        id=PROMOTION_DIALOG_ID,
    )


def user_table(
    request: Request,
    users: list[User],
    *,
    csrf_token: str,
    authentication_mode: str,
    query: str,
    status_filter: str,
    page: int,
    page_count: int,
    total_users: int | None = None,
    page_size: int = 50,
    current_user_id: str | None = None,
) -> Component[Any]:
    """Directory with native table actions and independently composed dialogs."""
    rows: list[list[NodeLike]] = []
    dialogs: list[NodeLike] = []
    has_promotion = False
    for user in users:
        actions: list[NodeLike] = []
        roles = user.role_names
        can_promote = ADMINISTRATOR_ROLE not in roles and is_promotion_eligible(
            user, authentication_mode
        )
        if can_promote:
            has_promotion = True
            actions.append(
                Button(
                    "Make administrator",
                    type="button",
                    variant="secondary",
                    size="sm",
                    attrs={
                        "aria-controls": PROMOTION_DIALOG_ID,
                        "aria-haspopup": "dialog",
                        "data-promotion-user-id": user.id,
                        "data-promotion-user-label": user.email_original,
                        "data-promotion-action": str(
                            form_action(request, USER_PROMOTION_PATH.format(user_id=user.id))
                        ),
                    },
                )
            )
        if user.id == current_user_id:
            actions.append(Text("Current account", role="caption"))
        elif user.status == UserStatus.PENDING.value:
            for action, label in (("approve", "Approve"), ("deny", "Deny")):
                actions.append(
                    Form(
                        csrf_hidden(csrf_token),
                        hidden_field("q", query),
                        hidden_field("status", status_filter),
                        hidden_field("page", str(page)),
                        Button(label, size="sm", type="submit"),
                        action=form_action(request, f"admin/users/{user.id}/{action}"),
                        method="post",
                        **hx_attrs(
                            request,
                            path=f"admin/users/{user.id}/{action}",
                            target="#user-directory-body",
                            include="closest form",
                            indicator=INDICATOR,
                        ),
                    )
                )
        else:
            is_active = user.status == UserStatus.ACTIVE.value
            action_label = "Disable" if is_active else "Enable"
            dialog_id = f"toggle-user-{user.id}"
            toggle_form = Form(
                csrf_hidden(csrf_token),
                hidden_field("q", query),
                hidden_field("status", status_filter),
                hidden_field("page", str(page)),
                Button(
                    action_label,
                    size="sm",
                    type="submit",
                    variant="danger" if is_active else "primary",
                ),
                action=form_action(request, f"admin/users/{user.id}/toggle"),
                method="post",
                data={"user-toggle-form": "true"},
                **hx_attrs(
                    request,
                    path=f"admin/users/{user.id}/toggle",
                    target="#user-directory-body",
                    indicator=INDICATOR,
                ),
            )
            if is_active:
                actions.append(
                    Button(
                        action_label,
                        type="button",
                        variant="secondary",
                        size="sm",
                        attrs={"data-hedron-dialog-open": f"#{dialog_id}"},
                    )
                )
                # Outside the end-aligned cell, native dialog copy cannot inherit
                # table alignment and no application text-align override is needed.
                dialogs.append(
                    Dialog(
                        "Disable account",
                        html.p(
                            f"Disable {user.email_original}? "
                            "Active sessions for this account will be revoked."
                        ),
                        toggle_form,
                        id=dialog_id,
                        open=False,
                    )
                )
            else:
                actions.append(toggle_form)
        rows.append(
            [
                html.div(
                    Stack(
                        Text(user.email_original, role="label", overflow="truncate"),
                        Text(
                            user.full_name or "Name not provided",
                            role="caption",
                            overflow="truncate",
                        ),
                        gap="xs",
                    ),
                    id=f"directory-account-{user.id}",
                    tabindex=-1,
                ),
                Badge(
                    user.status,
                    tone=(
                        "success"
                        if user.status == UserStatus.ACTIVE.value
                        else "warning"
                        if user.status == UserStatus.PENDING.value
                        else "neutral"
                    ),
                ),
                ", ".join("Administrator" if role == ADMINISTRATOR_ROLE else role for role in roles)
                or "user",
                ActionGroup(
                    *actions,
                    gap="xs",
                    collapse="sm" if can_promote else "never",
                ),
            ]
        )
    total = (
        total_users
        if total_users is not None
        else max(0, (page_count - 1) * page_size + len(users))
    )
    base = _filter_base_path(request, "/admin/users", q=query, status=status_filter)
    columns = [
        TableColumn(header="Account", size="wide"),
        TableColumn(header="Status", size="narrow"),
        TableColumn(header="Roles"),
        TableColumn(header="Actions", align="end", size="narrow"),
    ]
    table: NodeLike
    if rows:
        table = apply_data_recipe(
            Table(
                rows=rows,
                columns=columns,
                density="compact",
                sticky_header=True,
                zebra=True,
            )
        )
    else:
        table = html.div(
            apply_data_recipe(
                Table(
                    rows=[],
                    columns=columns,
                    density="compact",
                    sticky_header=True,
                )
            ),
            StateView(
                "No users found.",
                kind="empty",
                description="Adjust the search or status filter to broaden the directory.",
            ),
        )
    if has_promotion:
        dialogs.append(
            _promotion_dialog(
                csrf_token=csrf_token, query=query, status_filter=status_filter, page=page
            )
        )
    return Stack(
        table,
        *dialogs,
        hedron_pagination(
            page=page,
            page_size=page_size,
            total=total,
            base_path=base,
            target="#user-directory-body",
        ),
        id="user-directory-body",
        gap="md",
    )


def user_directory(
    request: Request,
    users: list[User],
    *,
    csrf_token: str,
    authentication_mode: str,
    query: str,
    status_filter: str,
    page: int,
    page_count: int,
    total_users: int | None = None,
    page_size: int = 50,
    success: str = "",
    current_user_id: str | None = None,
) -> Component[Any]:
    status_options = [("", "All"), *[(item.value, item.value) for item in UserStatus]]
    return Section(
        alert_box(success, kind="success"),
        Form(
            FormGrid(
                FormField(
                    name="q",
                    label="Search",
                    id="user-query",
                    control=TextInput(
                        "q",
                        id="user-query",
                        value=query,
                        placeholder="email or name",
                        type="search",
                    ),
                ),
                FormField(
                    name="status",
                    label="Status",
                    id="status-filter",
                    control=Select(
                        "status",
                        status_options,
                        id="status-filter",
                        value=status_filter or None,
                    ),
                ),
                columns=2,
                gap="sm",
            ),
            ActionGroup(submit_button("Filter", variant="secondary", size="sm"), align="end"),
            action=form_action(request, "admin/users"),
            method="get",
            aria={"label": "Filter users"},
            **hx_attrs(
                request,
                method="get",
                path="admin/users",
                trigger="submit, input changed delay:350ms",
                target="#user-directory",
                push_url=True,
                sync="this:replace",
                indicator=INDICATOR,
            ),
        ),
        user_table(
            request,
            users,
            csrf_token=csrf_token,
            authentication_mode=authentication_mode,
            query=query,
            status_filter=status_filter,
            page=page,
            page_count=page_count,
            total_users=total_users,
            page_size=page_size,
            current_user_id=current_user_id,
        ),
        id="user-directory",
    )


def invitation_panel(
    request: Request,
    invitations: list[Invitation],
    roles: list[Role],
    *,
    csrf_token: str,
    error: str = "",
    success: str = "",
    field_errors: dict[str, str] | None = None,
) -> Component[Any]:
    field_errors = field_errors or {}
    pending_rows: list[NodeLike] = []
    for invitation in invitations:
        if invitation.accepted_at:
            pill = Badge("accepted", tone="success")
        elif invitation.revoked_at:
            pill = Badge("revoked", tone="neutral")
        else:
            pill = Badge("pending", tone="warning")
        actions: list[NodeLike] = []
        if not invitation.accepted_at and not invitation.revoked_at:
            dialog_id = f"revoke-invite-{invitation.id}"
            actions.append(
                html.div(
                    Button(
                        "Revoke",
                        type="button",
                        variant="danger",
                        size="sm",
                        attrs={"data-hedron-dialog-open": f"#{dialog_id}"},
                    ),
                    Dialog(
                        "Revoke invitation",
                        html.p(f"Revoke the invitation for {invitation.email_original}?"),
                        Form(
                            csrf_hidden(csrf_token),
                            Button(
                                "Revoke invitation",
                                variant="danger",
                                type="submit",
                            ),
                            action=form_action(
                                request, f"admin/invitations/{invitation.id}/revoke"
                            ),
                            method="post",
                            **hx_attrs(
                                request,
                                path=f"admin/invitations/{invitation.id}/revoke",
                                target="#invitation-panel",
                                sync="#invitation-panel:drop",
                                indicator=INDICATOR,
                            ),
                        ),
                        id=dialog_id,
                        open=False,
                    ),
                )
            )
        pending_rows.append(
            ResourceRow(
                invitation.email_original,
                description=(
                    f"{invitation.role_name.title()} access · Sent "
                    f"{invitation.created_at.strftime('%b %d, %Y')}"
                ),
                meta=pill,
                actions=(
                    ActionGroup(*actions, align="end", gap="xs", collapse="never")
                    if actions
                    else None
                ),
                density="comfortable",
            )
        )
    email_error = field_errors.get("invite_email", "")
    role_error = field_errors.get("invite_role", "")
    top_error = error if error and not field_errors else ""
    return Section(
        PageHeader(
            "Invite a teammate",
            eyebrow="Provision access",
            description="Send a government-email invitation with an initial role.",
            level=2,
            density="compact",
            meta=Badge(f"{len(pending_rows)} sent", tone="neutral"),
        ),
        alert_box(top_error),
        alert_box(success, kind="success"),
        Form(
            csrf_hidden(csrf_token),
            FormGrid(
                FormField(
                    name="email",
                    label="Government email",
                    id="invite_email",
                    required=True,
                    error=email_error or None,
                    control=TextInput(
                        "email",
                        id="invite_email",
                        type="email",
                        required=True,
                    ),
                ),
                FormField(
                    name="role",
                    label="Initial role",
                    id="invite_role",
                    required=True,
                    error=role_error or None,
                    control=Select(
                        "role",
                        [(role.name, role.name.title()) for role in roles],
                        id="invite_role",
                        required=True,
                        value=(
                            "user"
                            if any(role.name == "user" for role in roles)
                            else roles[0].name
                            if roles
                            else None
                        ),
                    ),
                ),
                columns=1,
                gap="md",
            ),
            ActionGroup(
                Button("Send invitation", type="submit"),
                align="end",
            ),
            action=form_action(request, "admin/invitations"),
            method="post",
            **hx_attrs(
                request,
                path="admin/invitations",
                target="#invitation-panel",
                sync="#invitation-panel:drop",
                indicator=INDICATOR,
            ),
        ),
        Stack(
            ResourceList(
                *pending_rows,
                label="Invitation history",
                density="comfortable",
            )
            if pending_rows
            else StateView(
                "No invitations yet.",
                kind="empty",
                description="Sent invitations and their current status will appear here.",
            ),
            gap="md",
        ),
        id="invitation-panel",
    )
