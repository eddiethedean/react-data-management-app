"""Administrator routes: users, invitations, and audit."""

from __future__ import annotations

from urllib.parse import urlencode

from fastapi import BackgroundTasks, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from hedron import Grid, GridItem, Hedron, HedronRouter, InteractionResult, Stack, html
from hedron.htmx import is_htmx_request
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from starlette.responses import Response

from app.application.ports import RequestMetadata
from app.dependencies import AdminAuth, DbSession, RequireCsrf, SettingsDep
from app.models import Invitation, Role, User, UserStatus
from app.services.audit import AUDIT_PAGE_SIZE, client_ip, list_audit_events, record_event
from app.services.auth import (
    approve_self_registration,
    create_invitation,
    deny_self_registration,
    lock_administrator_action,
    revoke_all_sessions,
    revoke_invitation,
)
from app.services.directory import (
    ADMIN_PAGE_SIZE,
    DirectoryUnavailableError,
    UserListingValues,
    user_listing_values,
    validate_directory_email,
)
from app.services.mailer import schedule_email_delivery
from app.services.user_roles import PromotionError, PromotionRejected, PromotionResult, promote_user
from app.ui import partials as ui
from app.ui.design_system import DataMoverPageHeader as PageHeader
from app.ui.design_system import surface_card
from app.ui.http import hx_target, is_filter_fragment, mutation_response, render_authenticated_view
from app.ui.interactions import (
    audit_match_count_oob,
    interaction_response,
    ok_fragment,
    user_match_count_oob,
)
from app.ui.layout import page_heading
from app.ui.params import (
    EmailForm,
    EventTypeQuery,
    InvitationIdPath,
    ListingPageForm,
    ListingQueryForm,
    ListingStatusForm,
    NoticeQuery,
    OutcomeQuery,
    PageQuery,
    RoleForm,
    SearchQuery,
    StatusFilterQuery,
    UserIdPath,
)
from app.ui.partials.admin_audit import audit_refresh_oob
from app.ui.partials.admin_users import promotion_feedback
from app.ui.regions import (
    AUDIT_MATCH_COUNT,
    AUDIT_REFRESH,
    AUDIT_RESULTS,
    AUDIT_RESULTS_BODY,
    AUDIT_RESULTS_LAZY_BODY,
    INVITATION_PANEL,
    MAIN_PANEL,
    PROMOTION_DIALOG_FEEDBACK,
    REQUEST_FEEDBACK,
    SIDE_NAV,
    TOAST_HOST,
    USER_DIRECTORY,
    USER_DIRECTORY_BODY,
    USER_MATCH_COUNT,
)
from app.ui.urls import USER_PROMOTION_PATH, redirect_path

_USER_NOTICES = {
    "status-updated": "The account status was updated.",
    "registration-approved": "The registration was approved.",
    "registration-denied": "The registration was denied.",
    "role-updated": "The account is now an administrator. They must sign in again.",
    "already-administrator": "This account is already an administrator.",
}
_PROMOTION_ERRORS = {
    PromotionError.FORBIDDEN: (status.HTTP_403_FORBIDDEN, "Administrator required"),
    PromotionError.NOT_FOUND: (
        status.HTTP_404_NOT_FOUND,
        "User not found. Refresh the directory to see current accounts.",
    ),
    PromotionError.INELIGIBLE: (
        status.HTTP_409_CONFLICT,
        "This account must be active, have a verified email, and have a password when using "
        "local sign-in. Refresh the directory before trying again.",
    ),
    PromotionError.ROLE_UNAVAILABLE: (
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "Administrator promotion is temporarily unavailable. Refresh the directory before trying again.",
    ),
    PromotionError.WRITE_CONFLICT: (
        status.HTTP_409_CONFLICT,
        "Another account update is in progress. Wait a moment and try again.",
    ),
}


def _user_table(
    request: Request,
    listing: UserListingValues,
    csrf_token: str,
    authentication_mode: str,
    current_user_id: str,
):
    return ui.user_table(
        request,
        listing["users"],
        csrf_token=csrf_token,
        authentication_mode=authentication_mode,
        query=listing["user_query"],
        status_filter=listing["status_filter"],
        page=listing["current_page"],
        page_count=listing["page_count"],
        total_users=listing["total_users"],
        page_size=ADMIN_PAGE_SIZE,
        current_user_id=current_user_id,
    )


async def _user_mutation_response(
    request: Request,
    listing: UserListingValues,
    *,
    csrf_token: str,
    authentication_mode: str,
    current_user_id: str,
    notice: str,
) -> Response:
    query = urlencode(
        {
            "q": listing["user_query"],
            "status": listing["status_filter"],
            "page": listing["current_page"],
            "notice": notice,
        }
    )
    return await mutation_response(
        request,
        redirect=redirect_path(request, f"/admin/users?{query}"),
        fragment=ok_fragment(
            _user_table(request, listing, csrf_token, authentication_mode, current_user_id),
            oob=(user_match_count_oob(listing["total_users"]),),
            toast=_USER_NOTICES[notice],
            reswap="outerHTML",
        ),
    )


def register_admin_routes(app: Hedron, fragment_router: HedronRouter) -> None:
    @app.page(
        "/admin/users",
        fragment_regions=(
            MAIN_PANEL,
            SIDE_NAV,
            USER_DIRECTORY,
            USER_DIRECTORY_BODY,
            USER_MATCH_COUNT,
            REQUEST_FEEDBACK,
        ),
        include_in_schema=False,
    )
    async def users_page(
        request: Request,
        auth: AdminAuth,
        db: DbSession,
        settings: SettingsDep,
        q: SearchQuery = "",
        status: StatusFilterQuery = "",
        page: PageQuery = 1,
        notice: NoticeQuery = "",
    ) -> Response:
        request.state.hedron_authenticated = True
        invitation_notices = {
            "invitation-queued": "The invitation was queued for delivery.",
            "invitation-revoked": "The invitation was revoked.",
        }
        listing = user_listing_values(
            db, query=q, status_filter=status, page=page, user_success=_USER_NOTICES.get(notice, "")
        )
        csrf = auth.session.csrf_token
        directory = ui.user_directory(
            request,
            listing["users"],
            csrf_token=csrf,
            authentication_mode=settings.authentication_mode,
            query=listing["user_query"],
            status_filter=listing["status_filter"],
            page=listing["current_page"],
            page_count=listing["page_count"],
            total_users=listing["total_users"],
            page_size=ADMIN_PAGE_SIZE,
            success=listing["user_success"],
            current_user_id=auth.user.id,
        )
        if is_filter_fragment(request, "#user-directory", "#user-directory-body"):
            target = hx_target(request)
            if target == "#user-directory-body":
                body = _user_table(
                    request, listing, csrf, settings.authentication_mode, auth.user.id
                )
                return await interaction_response(
                    request,
                    ok_fragment(
                        body,
                        oob=(user_match_count_oob(listing["total_users"]),),
                        reswap="outerHTML",
                    ),
                )
            return await interaction_response(
                request,
                ok_fragment(
                    directory,
                    oob=(user_match_count_oob(listing["total_users"]),),
                ),
            )
        invitations = list(
            db.scalars(select(Invitation).order_by(Invitation.created_at.desc()).limit(25)).all()
        )
        roles = list(db.scalars(select(Role).order_by(Role.name)).all())
        body = [
            page_heading(
                "Administration",
                "Users and invitations",
                "Provision accounts, review status, and control application access.",
                ui.user_match_count(listing["total_users"]),
            ),
            Grid(
                GridItem(
                    surface_card(
                        PageHeader(
                            "Directory",
                            eyebrow="Identity management",
                            description="Search, review, and manage every application account.",
                            level=2,
                            density="compact",
                        ),
                        directory,
                    ),
                    span={"base": 1, "xl": 2},
                ),
                Stack(
                    html.aside(
                        surface_card(
                            ui.invitation_panel(
                                request,
                                invitations,
                                roles,
                                csrf_token=csrf,
                                success=invitation_notices.get(notice, ""),
                            )
                        )
                    ),
                    gap="none",
                ),
                columns={"base": 1, "xl": 3},
                gap="lg",
            ),
        ]
        return await render_authenticated_view(
            request,
            body=body,
            auth=auth,
            settings=settings,
            page_title="User administration",
            csrf_token=csrf,
            push_path="/admin/users",
        )

    @app.action(
        "/admin/invitations",
        fragment_regions=(INVITATION_PANEL, TOAST_HOST, REQUEST_FEEDBACK),
        include_in_schema=False,
    )
    async def invite_submit(
        request: Request,
        auth: AdminAuth,
        db: DbSession,
        settings: SettingsDep,
        background_tasks: BackgroundTasks,
        _csrf: RequireCsrf,
        email: EmailForm,
        role: RoleForm = "user",
    ) -> Response:
        error = ""
        field_errors: dict[str, str] = {}
        response_status = status.HTTP_200_OK
        try:
            await validate_directory_email(email, settings)
            create_invitation(
                db, settings, email=email, role_name=role, inviter=auth.user, request=request
            )
            schedule_email_delivery(background_tasks, settings)
        except DirectoryUnavailableError as exc:
            error = str(exc)
            field_errors["invite_email"] = error
            response_status = status.HTTP_503_SERVICE_UNAVAILABLE
        except ValueError as exc:
            error = str(exc)
            lowered = error.lower()
            if "role" in lowered:
                field_errors["invite_role"] = error
            else:
                field_errors["invite_email"] = error
            response_status = status.HTTP_400_BAD_REQUEST
        invitations = list(
            db.scalars(select(Invitation).order_by(Invitation.created_at.desc()).limit(25)).all()
        )
        roles = list(db.scalars(select(Role).order_by(Role.name)).all())
        if not is_htmx_request(request) and not error:
            return RedirectResponse(
                redirect_path(request, "/admin/users?notice=invitation-queued"),
                status_code=status.HTTP_303_SEE_OTHER,
            )
        if not is_htmx_request(request):
            raise HTTPException(status_code=response_status, detail=error or "Invitation error")
        panel = ui.invitation_panel(
            request,
            invitations,
            roles,
            csrf_token=auth.session.csrf_token,
            error=error,
            field_errors=field_errors,
            success="Invitation queued for delivery." if not error else "",
        )
        if error:
            return await interaction_response(
                request,
                ok_fragment(panel, status_code=response_status, toast=error, toast_tone="danger"),
            )
        return await interaction_response(
            request,
            ok_fragment(panel, toast="Invitation queued for delivery."),
        )

    async def _admin_user_mutation(
        request,
        user_id,
        auth,
        db,
        settings,
        *,
        action: str,
        background_tasks: BackgroundTasks | None = None,
        q="",
        status_filter="",
        page=1,
    ) -> Response:
        if not lock_administrator_action(db, auth.user):
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="Administrator required"
            )
        user = db.get(User, user_id, populate_existing=True)
        if not user:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
        notice = "status-updated"
        if action == "toggle":
            if user.id == auth.user.id:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="You cannot disable your own account",
                )
            if user.status == UserStatus.PENDING.value:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Use the registration approval action",
                )
            if user.status == UserStatus.DISABLED.value and (
                not user.email_verified_at
                or (settings.authentication_mode == "local_password" and not user.password_hash)
            ):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="This account cannot be enabled until its government email is verified",
                )
            user.status = (
                UserStatus.DISABLED.value
                if user.status == UserStatus.ACTIVE.value
                else UserStatus.ACTIVE.value
            )
            user.security_version += 1
            if user.is_active:
                user.failed_login_attempts = 0
                user.locked_until = None
            else:
                revoke_all_sessions(db, user)
            record_event(
                db,
                "admin.user.status_changed",
                request=request,
                actor=auth.user,
                target=user,
                detail={"status": user.status},
            )
            db.commit()
        elif action == "approve":
            try:
                approve_self_registration(
                    db, settings, user=user, administrator=auth.user, request=request
                )
                if background_tasks is not None:
                    schedule_email_delivery(background_tasks, settings)
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
                ) from exc
            notice = "registration-approved"
        elif action == "deny":
            try:
                deny_self_registration(
                    db, settings, user=user, administrator=auth.user, request=request
                )
                if background_tasks is not None:
                    schedule_email_delivery(background_tasks, settings)
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
                ) from exc
            notice = "registration-denied"
        listing = user_listing_values(db, query=q, status_filter=status_filter, page=page)
        return await _user_mutation_response(
            request,
            listing,
            csrf_token=auth.session.csrf_token,
            authentication_mode=settings.authentication_mode,
            current_user_id=auth.user.id,
            notice=notice,
        )

    @app.action(
        USER_PROMOTION_PATH,
        fragment_regions=(
            USER_DIRECTORY_BODY,
            USER_MATCH_COUNT,
            PROMOTION_DIALOG_FEEDBACK,
            TOAST_HOST,
            REQUEST_FEEDBACK,
        ),
        include_in_schema=False,
    )
    async def promote_user_submit(
        user_id: UserIdPath,
        request: Request,
        auth: AdminAuth,
        db: DbSession,
        settings: SettingsDep,
        _csrf: RequireCsrf,
        q: ListingQueryForm = "",
        status: ListingStatusForm = "",
        page: ListingPageForm = 1,
    ) -> Response:
        request.state.hedron_authenticated = True
        csrf = auth.session.csrf_token
        try:
            result = await run_in_threadpool(
                promote_user,
                db,
                actor_id=auth.user.id,
                target_id=user_id,
                authentication_mode=settings.authentication_mode,
                request=RequestMetadata(
                    request_id=getattr(request.state, "request_id", ""),
                    source_ip=client_ip(request),
                ),
            )
        except PromotionRejected as exc:
            response_status, message = _PROMOTION_ERRORS[exc.code]
            if not is_htmx_request(request) or exc.code is PromotionError.FORBIDDEN:
                raise HTTPException(status_code=response_status, detail=message) from exc
            return await interaction_response(
                request,
                ok_fragment(
                    promotion_feedback(
                        message,
                        code=exc.code.value,
                        retryable=exc.code is PromotionError.WRITE_CONFLICT,
                    ),
                    status_code=response_status,
                    retarget=PROMOTION_DIALOG_FEEDBACK.selector,
                    reswap="innerHTML",
                ),
            )

        listing = user_listing_values(db, query=q, status_filter=status, page=page)
        return await _user_mutation_response(
            request,
            listing,
            csrf_token=csrf,
            authentication_mode=settings.authentication_mode,
            current_user_id=auth.user.id,
            notice="role-updated"
            if result is PromotionResult.PROMOTED
            else "already-administrator",
        )

    @app.action(
        "/admin/users/{user_id}/toggle",
        fragment_regions=(USER_DIRECTORY_BODY, USER_MATCH_COUNT, TOAST_HOST, REQUEST_FEEDBACK),
        include_in_schema=False,
    )
    async def toggle_user(
        user_id: UserIdPath,
        request: Request,
        auth: AdminAuth,
        db: DbSession,
        settings: SettingsDep,
        _csrf: RequireCsrf,
        q: ListingQueryForm = "",
        status: ListingStatusForm = "",
        page: ListingPageForm = 1,
    ) -> Response:
        return await _admin_user_mutation(
            request,
            user_id,
            auth,
            db,
            settings,
            action="toggle",
            q=q,
            status_filter=status,
            page=page,
        )

    @app.action(
        "/admin/users/{user_id}/approve",
        fragment_regions=(USER_DIRECTORY_BODY, USER_MATCH_COUNT, TOAST_HOST, REQUEST_FEEDBACK),
        include_in_schema=False,
    )
    async def approve_user(
        user_id: UserIdPath,
        request: Request,
        auth: AdminAuth,
        db: DbSession,
        settings: SettingsDep,
        background_tasks: BackgroundTasks,
        _csrf: RequireCsrf,
        q: ListingQueryForm = "",
        status: ListingStatusForm = "",
        page: ListingPageForm = 1,
    ) -> Response:
        return await _admin_user_mutation(
            request,
            user_id,
            auth,
            db,
            settings,
            action="approve",
            background_tasks=background_tasks,
            q=q,
            status_filter=status,
            page=page,
        )

    @app.action(
        "/admin/users/{user_id}/deny",
        fragment_regions=(USER_DIRECTORY_BODY, USER_MATCH_COUNT, TOAST_HOST, REQUEST_FEEDBACK),
        include_in_schema=False,
    )
    async def deny_user(
        user_id: UserIdPath,
        request: Request,
        auth: AdminAuth,
        db: DbSession,
        settings: SettingsDep,
        background_tasks: BackgroundTasks,
        _csrf: RequireCsrf,
        q: ListingQueryForm = "",
        status: ListingStatusForm = "",
        page: ListingPageForm = 1,
    ) -> Response:
        return await _admin_user_mutation(
            request,
            user_id,
            auth,
            db,
            settings,
            action="deny",
            background_tasks=background_tasks,
            q=q,
            status_filter=status,
            page=page,
        )

    @app.action(
        "/admin/invitations/{invitation_id}/revoke",
        fragment_regions=(INVITATION_PANEL, TOAST_HOST, REQUEST_FEEDBACK),
        include_in_schema=False,
    )
    async def revoke_invitation_submit(
        invitation_id: InvitationIdPath,
        request: Request,
        auth: AdminAuth,
        db: DbSession,
        settings: SettingsDep,
        _csrf: RequireCsrf,
    ) -> Response:
        invitation = db.get(Invitation, invitation_id)
        if not invitation:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Invitation not found"
            )
        try:
            revoke_invitation(
                db,
                invitation=invitation,
                administrator=auth.user,
                request=request,
            )
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        invitations = list(
            db.scalars(select(Invitation).order_by(Invitation.created_at.desc()).limit(25)).all()
        )
        roles = list(db.scalars(select(Role).order_by(Role.name)).all())
        return await mutation_response(
            request,
            redirect=redirect_path(request, "/admin/users?notice=invitation-revoked"),
            fragment=ok_fragment(
                ui.invitation_panel(
                    request,
                    invitations,
                    roles,
                    csrf_token=auth.session.csrf_token,
                    success="The invitation was revoked.",
                ),
                toast="The invitation was revoked.",
            ),
        )

    @app.page(
        "/admin/audit",
        fragment_regions=(
            MAIN_PANEL,
            SIDE_NAV,
            AUDIT_RESULTS,
            AUDIT_RESULTS_BODY,
            AUDIT_RESULTS_LAZY_BODY,
            AUDIT_MATCH_COUNT,
            AUDIT_REFRESH,
            REQUEST_FEEDBACK,
        ),
        include_in_schema=False,
    )
    async def audit_page(
        request: Request,
        auth: AdminAuth,
        db: DbSession,
        settings: SettingsDep,
        event_type: EventTypeQuery = "",
        outcome: OutcomeQuery = "",
        page: PageQuery = 1,
    ) -> Response:
        request.state.hedron_authenticated = True
        events, total, page, et, oc = list_audit_events(
            db, event_type=event_type, outcome=outcome, page=page
        )
        page_count = max(1, (total + AUDIT_PAGE_SIZE - 1) // AUDIT_PAGE_SIZE)
        results = ui.audit_results(
            request,
            events,
            event_type_filter=et,
            outcome_filter=oc,
            current_page=page,
            page_count=page_count,
            total_events=total,
            page_size=AUDIT_PAGE_SIZE,
        )
        if is_filter_fragment(request, "#audit-results-region", "#audit-results-body"):
            target = hx_target(request)
            if target == "#audit-results-body":
                body = ui.audit_results_body(
                    request,
                    events,
                    event_type_filter=et,
                    outcome_filter=oc,
                    current_page=page,
                    page_count=page_count,
                    total_events=total,
                    page_size=AUDIT_PAGE_SIZE,
                )
                return await interaction_response(
                    request,
                    ok_fragment(
                        body,
                        oob=(
                            audit_match_count_oob(total),
                            audit_refresh_oob(request, event_type=et, outcome=oc, page=page),
                        ),
                        reswap="outerHTML",
                    ),
                )
            return await interaction_response(
                request,
                ok_fragment(
                    results,
                    oob=(
                        audit_match_count_oob(total),
                        audit_refresh_oob(request, event_type=et, outcome=oc, page=page),
                    ),
                ),
            )
        csrf = auth.session.csrf_token
        body = [
            page_heading(
                "Administration",
                "Audit activity",
                "Security activity and application errors recorded by Data Mover.",
                ui.audit_match_count(total),
            ),
            surface_card(
                ui.audit_panel(
                    request,
                    events,
                    event_type_filter=et,
                    outcome_filter=oc,
                    current_page=page,
                    page_count=page_count,
                    total_events=total,
                    page_size=AUDIT_PAGE_SIZE,
                    lazy=not (et or oc or page > 1),
                ),
            ),
        ]
        return await render_authenticated_view(
            request,
            body=body,
            auth=auth,
            settings=settings,
            page_title="Audit activity",
            csrf_token=csrf,
            push_path="/admin/audit",
        )

    @fragment_router.view(
        "/admin/audit/results",
        fragment_regions=(
            AUDIT_RESULTS,
            AUDIT_RESULTS_LAZY_BODY,
            AUDIT_MATCH_COUNT,
            AUDIT_REFRESH,
            REQUEST_FEEDBACK,
        ),
        include_in_schema=False,
    )
    async def audit_results_fragment(
        request: Request,
        auth: AdminAuth,
        db: DbSession,
        event_type: EventTypeQuery = "",
        outcome: OutcomeQuery = "",
        page: PageQuery = 1,
    ) -> InteractionResult | RedirectResponse:
        request.state.hedron_authenticated = True
        if not is_htmx_request(request):
            return RedirectResponse(
                redirect_path(request, "/admin/audit"),
                status_code=status.HTTP_303_SEE_OTHER,
            )
        try:
            events, total, page, et, oc = list_audit_events(
                db, event_type=event_type, outcome=outcome, page=page
            )
            page_count = max(1, (total + AUDIT_PAGE_SIZE - 1) // AUDIT_PAGE_SIZE)
            region_id = (
                None if hx_target(request) == AUDIT_RESULTS_LAZY_BODY.selector else AUDIT_RESULTS.id
            )
            return ok_fragment(
                ui.audit_results(
                    request,
                    events,
                    event_type_filter=et,
                    outcome_filter=oc,
                    current_page=page,
                    page_count=page_count,
                    total_events=total,
                    page_size=AUDIT_PAGE_SIZE,
                    region_id=region_id,
                ),
                oob=(
                    audit_match_count_oob(total),
                    audit_refresh_oob(request, event_type=et, outcome=oc, page=page),
                ),
            )
        except SQLAlchemyError:
            return ok_fragment(
                ui.audit_results_error(
                    request,
                    event_type=event_type or "",
                    outcome=outcome or "",
                    page=page,
                    region_id=(
                        None
                        if hx_target(request) == AUDIT_RESULTS_LAZY_BODY.selector
                        else AUDIT_RESULTS.id
                    ),
                ),
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
