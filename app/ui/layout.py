"""Layout shell matching Data Mover base template."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, cast

from fastapi import Request
from hedron import (
    AccountSummary,
    ActionGroup,
    Alert,
    AmbientCanvas,
    AmbientLayer,
    AppFooter,
    AppShell,
    AppShellChrome,
    Badge,
    Brand,
    Component,
    Container,
    Divider,
    EnvironmentBanner,
    Fragment,
    Header,
    HtmxLink,
    Image,
    Inline,
    Nav,
    NavGroup,
    NavStatus,
    OobUpdate,
    Page,
    RequestIndicator,
    Section,
    SkipLink,
    Stack,
    StyleScope,
    Surface,
    Text,
    ThemePreference,
    ToastHost,
    ToggleSwitch,
    html,
    resolve_theme_preference,
    theme_markers,
)
from hedron_core import NodeLike
from hedron_core.builtins import (
    BusyRegion,
    SwapReveal,
)
from starlette._utils import get_route_path
from starlette.responses import Response

from app import APP_VERSION
from app.config import Settings
from app.dependencies import AuthContext
from app.security.cookies import COLOR_MODE_COOKIE, THEME_COOKIE, set_application_cookie
from app.ui.design_system import DataMoverPageHeader as PageHeader
from app.ui.forms import csrf_hidden, submit_button
from app.ui.icons import NAV_ICONS
from app.ui.urls import asset_href, asset_src, form_action, hx_attrs, page_href

INDICATOR = "#global-request-indicator"
THEME_CHOICES = ("folio",)
DEFAULT_COLOR_MODE: Literal["light", "dark"] = "dark"
UI_PREFERENCE_MAX_AGE = 31536000
UI_SHELL_STYLES_VERSION = "8"
UI_SCRIPT_VERSION = "11"

BadgeTone = Literal["neutral", "info", "success", "warning", "danger"]
StatusTone = Literal["info", "success", "warning", "danger"]


@dataclass(frozen=True)
class RuntimePresentation:
    """Operator-facing shell copy derived from the effective runtime mode."""

    environment_label: str
    environment_tone: BadgeTone
    mode_label: str
    mode_tone: BadgeTone
    banner: str
    banner_tone: StatusTone
    footer: str
    nav_status: str
    nav_tone: StatusTone


def runtime_presentation(settings: Settings) -> RuntimePresentation:
    """Describe the effective deployment without implying sandbox safety in live mode."""

    environment_label: str
    environment_tone: BadgeTone
    if settings.app_env == "production":
        environment_label = "Production"
        environment_tone = "warning"
    elif settings.app_env == "test":
        environment_label = "Test"
        environment_tone = "neutral"
    else:
        environment_label = "Development"
        environment_tone = "info"

    if settings.is_demo_mode:
        return RuntimePresentation(
            environment_label=environment_label,
            environment_tone=environment_tone,
            mode_label="Demo mode",
            mode_tone="info",
            banner=(
                f"{environment_label} demo workspace · Transfers are simulated and remote "
                "endpoints stay untouched"
            ),
            banner_tone="warning",
            footer=f"{environment_label} environment · Transfers are simulated",
            nav_status="Demo mode · Credentials encrypted",
            nav_tone="success",
        )

    return RuntimePresentation(
        environment_label=environment_label,
        environment_tone=environment_tone,
        mode_label="Live transfers",
        mode_tone="danger",
        banner=(
            f"{environment_label} live workspace · Transfers use configured endpoints and may "
            "change remote systems"
        ),
        banner_tone="danger",
        footer=f"{environment_label} environment · Remote systems may be changed",
        nav_status="Live endpoints · Credentials encrypted",
        nav_tone="warning",
    )


HTMX_CONFIG = (
    '{"includeIndicatorStyles":false,"allowEval":false,"allowScriptTags":false,'
    '"historyCacheSize":10,"refreshOnHistoryMiss":true,'
    '"responseHandling":[{"code":"204","swap":false},{"code":"[23]..","swap":true},'
    '{"code":"[45]..","swap":true,"error":true}]}'
)


def theme_preference_for_request(
    request: Request,
    *,
    default_color_mode: str = DEFAULT_COLOR_MODE,
) -> ThemePreference:
    """Resolve the allowlisted Hedron 1.0.0 light/dark preference."""

    color_mode = request.cookies.get(COLOR_MODE_COOKIE)
    if color_mode not in {"light", "dark"}:
        color_mode = (
            default_color_mode if default_color_mode in {"light", "dark"} else DEFAULT_COLOR_MODE
        )

    return resolve_theme_preference(
        request.cookies.get(THEME_COOKIE),
        color_mode,
        allowed_themes=THEME_CHOICES,
    )


def set_color_mode_cookie(
    response: Response,
    *,
    request: Request,
    settings: Settings,
    color_mode: str,
) -> None:
    """Persist a validated account color mode in the current browser."""

    mode = color_mode if color_mode in {"light", "dark"} else DEFAULT_COLOR_MODE
    path = "/" if settings.cookie_path == "auto" else settings.cookie_path
    if path not in {None, "/"}:
        # Remove cookies produced by older deployments before mount-aware paths
        # were enabled. Otherwise browsers send both names and frameworks may
        # retain the stale root value.
        response.delete_cookie(
            COLOR_MODE_COOKIE,
            secure=settings.cookie_secure,
            httponly=True,
            samesite="lax",
            path="/",
        )
    set_application_cookie(
        response,
        request,
        settings,
        COLOR_MODE_COOKIE,
        mode,
        max_age=UI_PREFERENCE_MAX_AGE,
    )


def document_head(
    *,
    request: Request,
    page_title: str,
    app_name: str,
    preference: ThemePreference | None = None,
) -> Fragment:
    preference = preference or ThemePreference(
        theme=THEME_CHOICES[0], color_mode=DEFAULT_COLOR_MODE
    )
    title = f"{page_title} · {app_name}" if page_title else app_name
    color_scheme = preference.color_mode
    theme_color = "#191a1b" if preference.color_mode == "dark" else "#f4f2eb"
    nodes: list[NodeLike] = [
        html.meta(name="color-scheme", content=color_scheme),
        html.meta(name="theme-color", content=theme_color),
        html.meta(name="htmx-config", content=HTMX_CONFIG),
        html.title(title),
        html.link(
            rel="icon",
            type="image/png",
            href=asset_href(request, "/assets/brand/data-mover-mark.png?v=1"),
        ),
        html.link(
            rel="stylesheet",
            href=asset_href(
                request,
                f"/app-assets/hedron-desktop.css?v={APP_VERSION}&shell={UI_SHELL_STYLES_VERSION}",
            ),
        ),
    ]
    return Fragment(*nodes)


def alert_box(message: str, *, kind: str = "error") -> Alert | Fragment:
    if not message:
        return Fragment()
    tone = cast(
        Literal["info", "success", "warning", "danger"],
        {"success": "success", "info": "info", "warning": "warning"}.get(kind, "danger"),
    )
    return Alert(message, tone=tone)


def color_mode_toggle(request: Request, *, csrf_token: str) -> NodeLike:
    """Render the native light/dark switch as a standalone shell utility."""

    preference = theme_preference_for_request(request)
    return html.form(
        csrf_hidden(csrf_token),
        html.input(type="hidden", name="theme", value=preference.theme),
        html.input(
            type="hidden",
            name="next",
            value=getattr(request.state, "theme_return_path", get_route_path(request.scope)),
        ),
        ToggleSwitch(
            "dark_mode",
            "Dark mode",
            checked=preference.color_mode == "dark",
            mark="color-mode-toggle",
            enhance="native",
        ),
        html.noscript(submit_button("Apply mode", quiet=True, size="sm")),
        action=form_action(request, "/preferences/theme"),
        method="post",
        data={"color-mode-form": "true"},
        **hx_attrs(
            request,
            method="post",
            path="/preferences/theme",
            swap="none",
        ),
    )


def account_summary(
    request: Request, auth: AuthContext, *, region_id: str | None = "account-summary"
) -> NodeLike:
    """Typed account identity link with a real target for HTMX OOB updates."""
    user = auth.user
    return AccountSummary(
        user.full_name or user.email_original,
        detail=user.email_original if user.full_name else None,
        href=page_href(request, "/profile"),
        mark_text=(user.full_name or user.email_original or "?")[:1].upper(),
        mark_size="md",
        mark_shape="circle",
        mark_tone="accent",
        id=region_id,
        class_="data-mover-account-summary",
    )


def sign_out_action(request: Request, *, csrf_token: str) -> ActionGroup:
    """Keep sign-out separate from the account link so interactive elements are not nested."""
    return ActionGroup(
        html.form(
            csrf_hidden(csrf_token),
            submit_button("Sign out", quiet=True, size="sm"),
            action=form_action(request, "logout"),
            method="post",
        ),
        gap="xs",
        collapse="never",
    )


def side_nav_children(request: Request, auth: AuthContext) -> list[NodeLike]:
    path = get_route_path(request.scope)
    normalized = path.rstrip("/") or "/"

    def link(href: str, label: str, *, icon: str) -> NodeLike:
        href_norm = href.rstrip("/") or "/"
        active = (
            "active" if normalized == href_norm or normalized.startswith(f"{href_norm}/") else ""
        )
        return html.div(
            HtmxLink(
                label,
                page_href(request, href),
                target="#main-panel",
                swap="outerHTML",
                push_url=True,
                select="#main-panel",
                disabled_elt="#side-nav",
                indicator=INDICATOR,
                preload="mouseover",
                active=bool(active),
                leading_icon=NAV_ICONS[icon],
            ),
            class_="data-mover-nav-item",
            title=label,
        )

    workspace = [
        link("/pipeline", "Pipeline", icon="pipeline"),
        link("/security", "Connections", icon="connections"),
        link("/profile", "Account", icon="account"),
    ]
    children: list[NodeLike] = [NavGroup("Workspace", *workspace, class_="data-mover-nav-group")]
    if "administrator" in auth.user.role_names:
        children.append(
            NavGroup(
                "Administration",
                link("/admin/users", "Team", icon="team"),
                link("/admin/diagnostics", "Diagnostics", icon="activity"),
                link("/admin/audit", "Audit log", icon="activity"),
                class_="data-mover-nav-group",
            )
        )
    return children


def side_nav(request: Request, auth: AuthContext) -> Nav:
    """Typed navigation landmark composed into Hedron's AppShell."""
    return Nav(
        *side_nav_children(request, auth),
        id="side-nav",
        class_="data-mover-side-nav",
        aria={"label": "Account navigation"},
    )


def shell_nav_footer(settings: Settings) -> Stack:
    """Use Hedron's typed status and stack slots for workspace health."""
    runtime = runtime_presentation(settings)
    status_lines = tuple(part.strip() for part in runtime.nav_status.split(" · ", 1))
    return Stack(
        *(
            NavStatus(
                line,
                tone=runtime.nav_tone,
                mark="●" if index == 0 else None,
            )
            for index, line in enumerate(status_lines)
        ),
        gap="xs",
        class_="data-mover-nav-footer",
    )


def side_nav_oob(request: Request, auth: AuthContext, settings: Settings) -> OobUpdate:
    """Replace side-nav contents after in-shell navigation (preserves outer nav element)."""
    return OobUpdate(
        content=Fragment(*side_nav_children(request, auth), shell_nav_footer(settings)),
        element_id="side-nav",
        swap="innerHTML",
    )


def toast_host(*, oob: bool = False) -> NodeLike:
    host = ToastHost(
        placement="top-end",
        position="fixed",
        width="content",
        max_width="md",
        gap="sm",
    )
    if oob:
        return html.div(host, hx_swap_oob="outerHTML")
    return host


def dialog_host() -> NodeLike:
    return html.div(id="dialog-host")


def data_mover_mark(request: Request, preference: ThemePreference) -> NodeLike:
    """Render the theme-matched product mark, including system-mode selection."""

    light_src = asset_src(request, "/assets/brand/data-mover-mark-light.png?v=1")
    dark_src = asset_src(request, "/assets/brand/data-mover-mark-dark.png?v=1")
    if preference.color_mode == "dark":
        return Image(dark_src, alt="", width=36)
    if preference.color_mode == "light":
        return Image(light_src, alt="", width=36)
    return html.picture(
        html.source(
            srcset=dark_src,
            media="(prefers-color-scheme: dark)",
            type="image/png",
        ),
        Image(light_src, alt="", width=36),
    )


def app_shell(
    *body: NodeLike,
    request: Request,
    settings: Settings,
    auth: AuthContext | None,
    page_title: str,
    csrf_token: str = "",
    default_color_mode: str = DEFAULT_COLOR_MODE,
    auth_presentation: Literal["standard", "login"] = "standard",
) -> Page:
    preference = theme_preference_for_request(
        request,
        default_color_mode=default_color_mode,
    )
    markers = theme_markers(preference)
    brand = Brand(
        settings.app_name,
        mark_content=data_mover_mark(request, preference),
        mark_size="lg",
        mark_shape="rounded",
        mark_tone="neutral",
        subtitle="Secure transfer operations",
        subtitle_overflow="truncate",
        href=page_href(request, "/profile"),
        aria={"label": f"{settings.app_name} account"},
        class_="data-mover-brand",
    )
    csio_identity = Inline(
        html.span(
            Image(
                asset_src(request, "/assets/brand/csio-mark.png?v=1"),
                alt="CSIO",
                width=18,
                height=26,
            ),
            class_="data-mover-csio-mark",
        ),
        Text("CSIO", as_="strong", role="caption", effect="subtle"),
        gap="xs",
    )
    runtime = runtime_presentation(settings)
    environment_badge = Badge(runtime.environment_label, tone=runtime.environment_tone)
    transfer_mode_badge = Badge(runtime.mode_label, tone=runtime.mode_tone)
    indicator = RequestIndicator(
        "Working…",
        id="global-request-indicator",
        placement="top",
    )
    skip = SkipLink(target="#main-content", label="Skip to main content")
    content: NodeLike
    banner: NodeLike | None = EnvironmentBanner(
        runtime.banner,
        tone=runtime.banner_tone,
    )
    if auth:
        content = Container(
            StyleScope(
                AmbientCanvas(
                    Stack(
                        banner,
                        AppShell(
                            nav=side_nav(request, auth),
                            body=main_panel(
                                *body,
                                theme=preference.theme,
                                color_mode=(
                                    preference.color_mode
                                    if preference.color_mode != "system"
                                    else None
                                ),
                            ),
                            panel_id="main-content",
                            brand=Container(Inline(brand, csio_identity, gap="lg"), padding="sm"),
                            account=(
                                Inline(
                                    transfer_mode_badge,
                                    color_mode_toggle(request, csrf_token=csrf_token),
                                    Divider(orientation="vertical"),
                                    account_summary(request, auth),
                                    sign_out_action(request, csrf_token=csrf_token),
                                    gap="sm",
                                )
                                if csrf_token
                                else None
                            ),
                            nav_footer=shell_nav_footer(settings),
                            chrome=AppShellChrome(
                                preset="editorial",
                                header_behavior="static",
                                nav_behavior="sticky",
                                nav_offset="none",
                                shell_gap="compact",
                                content_inset="compact",
                                banner_spacing="tight",
                                header_density="compact",
                                footer_density="compact",
                                # Both workspace status lines must remain visible even if a
                                # stale Hedron navigation preference marks the shell collapsed.
                                nav_footer_collapsed="show",
                            ),
                            app_footer=AppFooter(
                                settings.app_name,
                                html.span(f"{runtime.footer} · Version {APP_VERSION}"),
                            ),
                            content_width="wide",
                            mobile_collapse=False,
                            # Keep the workspace navigation expanded until the collapse
                            # interaction has a layout-safe treatment on every screen size.
                            nav_collapse="never",
                            class_="data-mover-app-shell",
                        ),
                        gap="md",
                    ),
                    layers=(
                        AmbientLayer(
                            pattern="radial",
                            tone="accent",
                            intensity="subtle",
                            placement="fixed-canvas",
                            scale="lg",
                            order=0,
                        ),
                    ),
                ),
                theme=preference.theme,
                color_mode=(preference.color_mode if preference.color_mode != "system" else None),
                density="comfortable",
                variant="workspace",
                design="data-mover",
            ),
            max_width="full",
        )
    else:
        header = Header(
            Container(
                Surface(
                    ActionGroup(
                        brand,
                        Inline(
                            csio_identity,
                            environment_badge if auth_presentation != "login" else None,
                            transfer_mode_badge,
                            gap="sm",
                        ),
                        align="between",
                        gap="sm",
                        collapse="never",
                    ),
                    appearance="plain",
                    density="comfortable",
                    padding="sm",
                    elevation="none",
                ),
                max_width="xl",
            ),
        )
        content = Container(
            StyleScope(
                AmbientCanvas(
                    Stack(
                        banner,
                        header,
                        html.main(
                            Container(
                                *body,
                                query="inline-size",
                                name="auth",
                                max_width="xl",
                                padding="none" if auth_presentation == "login" else "lg",
                            ),
                            id="main-content",
                            tabindex="-1",
                        ),
                        AppFooter(
                            settings.app_name,
                            html.span(f"{runtime.footer} · Version {APP_VERSION}"),
                        ),
                        gap="md",
                    ),
                    layers=(
                        AmbientLayer(
                            pattern="radial",
                            tone="accent",
                            intensity="subtle",
                            placement="fixed-canvas",
                            order=0,
                        ),
                    ),
                ),
                theme=preference.theme,
                color_mode=preference.color_mode if preference.color_mode != "system" else None,
                variant="auth",
                design="data-mover",
                recipe_defaults={
                    "surface": "data-mover-auth-panel",
                    "content": "data-mover-supporting-copy",
                },
                presentation={
                    "PageHeader.title": "data-mover-auth-title",
                    "PageHeader.description": "data-mover-auth-copy",
                    "Text": "data-mover-auth-copy",
                },
            ),
            max_width="xl",
            class_="data-mover-login-shell" if auth_presentation == "login" else None,
        )
    page_nodes: list[NodeLike] = [
        skip,
        indicator,
        toast_host(),
        dialog_host(),
    ]
    page_nodes.append(content)
    return Page(
        # Keep the support hosts and page content in one document frame. This
        # lets Hedron's native body spacing apply once, instead of treating the
        # empty dialog host as a separate top-level page and adding another
        # block margin before the workspace.
        html.div(*page_nodes),
        title=page_title or settings.app_name,
        data_theme=markers["data-theme"],
        data_hedron_theme=markers["data-hedron-theme"],
        htmx_extensions=("preload", "sse", "head-support"),
        head=document_head(
            request=request,
            page_title=page_title,
            app_name=settings.app_name,
            preference=preference,
        ),
        scripts=(asset_src(request, f"/assets/app.js?v={APP_VERSION}&ui={UI_SCRIPT_VERSION}"),),
    )


def page_heading(eyebrow: str, title: str, lead: str, *extra: NodeLike) -> PageHeader:
    """Use Folio's native editorial header while preserving optional page actions."""
    return PageHeader(
        title,
        eyebrow=eyebrow,
        description=lead,
        meta=extra[0] if len(extra) == 1 else None,
        density="compact",
        title_measure="wide",
        description_measure="default",
        title_effect="none",
        description_effect="none",
        eyebrow_tone="accent",
        eyebrow_tracking="wide",
    )


def main_panel(
    *body: NodeLike,
    theme: str = "folio",
    color_mode: str | None = None,
) -> Component[Any]:
    """Authenticated main panel root used for in-shell HTMX navigation swaps."""
    return BusyRegion(
        SwapReveal(
            StyleScope(
                Container(
                    Section(Stack(*body, gap="md"), id="main-panel"),
                    query="inline-size",
                    name="workspace",
                    max_width="full",
                    padding="none",
                ),
                theme=theme,
                color_mode=cast(Literal["light", "dark"] | None, color_mode),
                density="comfortable",
                variant="workspace",
                design="data-mover",
                recipe_defaults={
                    "control": "data-mover-primary-action",
                    "surface": "data-mover-panel",
                    "data": "data-mover-compact-data",
                },
                presentation={
                    "PageHeader.title": "data-mover-page-title",
                    "PageHeader.description": "data-mover-page-copy",
                    "Text": "data-mover-page-copy",
                },
            )
        ),
        scope="document",
        indicator="#global-request-indicator",
    )
