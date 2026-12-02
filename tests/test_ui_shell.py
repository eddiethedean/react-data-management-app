"""Tests that exercise Hedron's built-in testing helpers."""

from __future__ import annotations

import re
from collections import Counter
from types import SimpleNamespace
from typing import cast

import pytest
from fastapi.testclient import TestClient
from hedron.testing import (
    AdapterResponse,
    assert_fragment_body,
    assert_html_contains,
    assert_page_document,
    assert_renders,
    assert_ui_targets_subset_of_regions,
    fastapi_fixture,
    fragment_client,
    render_html,
)
from hedron_core import RenderMode
from starlette.requests import Request

from app import APP_VERSION
from app.config import Settings
from app.ui import partials as ui
from app.ui.design_system import (
    DATA_MOVER_DESIGN,
    DATA_MOVER_PRESENTATION,
    DATA_MOVER_THEME_EXPORT,
    DataMoverPageHeader,
    apply_design_recipe,
    stacked_surface,
)
from app.ui.forms import submit_button
from app.ui.hedron_styles import desktop_default_styles
from app.ui.interactions import APP_REGIONS
from app.ui.layout import (
    UI_SCRIPT_VERSION,
    UI_SHELL_STYLES_VERSION,
    alert_box,
    app_shell,
    document_head,
    page_heading,
)
from app.ui.urls import hx_attrs
from tests.helpers import ADMIN_PASSWORD


def _request(root_path: str = "") -> Request:
    return Request(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/",
            "raw_path": b"/",
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 0),
            "server": ("test", 80),
            "root_path": root_path,
        }
    )


def _preauth_token(html: str) -> str:
    assert 'name="preauth_csrf_token"' in html
    start = html.index('name="preauth_csrf_token"')
    snippet = html[start : start + 240]
    return snippet.split('value="')[1].split('"')[0]


def _session_csrf(html: str) -> str:
    assert 'name="csrf_token"' in html
    start = html.index('name="csrf_token"')
    snippet = html[start : start + 240]
    return snippet.split('value="')[1].split('"')[0]


def test_login_page_document(access_app) -> None:
    fixture = fastapi_fixture(access_app)
    response = fixture.get("/login")
    assert_page_document(response)
    assert_html_contains(response, "Sign in")
    assert_html_contains(response, 'name="preauth_csrf_token"')
    assert_html_contains(response, 'name="htmx-config"')
    for extension in ("preload", "sse", "head-support"):
        assert response.body.count(f'src="/hedron-static/ext/{extension}.js"') == 1
    assert_html_contains(
        response,
        f'href="/app-assets/hedron-desktop.css?v={APP_VERSION}&amp;shell={UI_SHELL_STYLES_VERSION}"',
    )
    assert "/assets/theme.css" not in response.body
    assert "/app-assets/data-mover-components.css" not in response.body
    assert_html_contains(
        response, f'src="/assets/app.js?v={APP_VERSION}&amp;ui={UI_SCRIPT_VERSION}"'
    )
    assert (
        response.body.count(f'src="/assets/app.js?v={APP_VERSION}&amp;ui={UI_SCRIPT_VERSION}"') == 1
    )
    assert_html_contains(response, 'data-hedron-theme="folio"')
    assert_html_contains(
        response,
        'type="image/png" href="/assets/brand/data-mover-mark.png?v=1" rel="icon"',
    )
    assert_html_contains(response, 'data-theme="dark"')
    assert_html_contains(response, 'name="color-scheme" content="dark"')
    assert_html_contains(response, 'src="/assets/brand/data-mover-mark-dark.png?v=1"')
    assert_html_contains(response, 'class="hedron-brand data-mover-brand"')
    assert_html_contains(response, 'width="36"')
    assert_html_contains(response, 'src="/assets/brand/csio-mark.png?v=1"')
    assert_html_contains(response, "CSIO")
    assert_html_contains(response, 'data-hedron-max-width="lg"')
    assert_html_contains(response, "data-mover-login-illustration")
    assert_html_contains(response, "From source to destination. One controlled workflow.")
    assert_html_contains(response, "Keep control.")
    assert_html_contains(response, "Continue to workspace")
    assert_html_contains(response, "Test demo workspace")
    assert_html_contains(response, "Test environment · Transfers are simulated")
    assert_html_contains(response, f"Version {APP_VERSION}")
    assert_html_contains(response, "Demo mode")
    assert response.body.index('name="password"') < response.body.index("Forgot password?")
    assert "Sandbox" not in response.body

    dark = fixture.get("/login", cookies={"data_mover_color_mode": "dark"})
    assert_html_contains(dark, 'src="/assets/brand/data-mover-mark-dark.png?v=1"')

    light = fixture.get("/login", cookies={"data_mover_color_mode": "light"})
    assert_html_contains(light, 'data-theme="light"')
    assert_html_contains(light, 'src="/assets/brand/data-mover-mark-light.png?v=1"')


@pytest.mark.parametrize("path", ["/login", "/register", "/password/forgot"])
@pytest.mark.parametrize("cookie", [None, "invalid"])
def test_auth_pages_default_to_dark_without_valid_preference(access_app, path, cookie) -> None:
    fixture = fastapi_fixture(access_app)
    cookies = {} if cookie is None else {"data_mover_color_mode": cookie}
    response = fixture.get(path, cookies=cookies)
    assert_html_contains(response, 'data-theme="dark"')
    assert_html_contains(response, 'name="color-scheme" content="dark"')
    assert_html_contains(response, 'src="/assets/brand/data-mover-mark-dark.png?v=1"')


def test_shell_defaults_to_dark_without_browser_preference() -> None:
    settings = Settings.model_construct(app_env="test", app_name="Data Mover")
    rendered = render_html(
        app_shell(
            "Workspace content",
            request=_request(),
            settings=settings,
            auth=None,
            page_title="Workspace",
        )
    )
    assert 'data-theme="dark"' in rendered
    assert 'name="color-scheme" content="dark"' in rendered


@pytest.mark.parametrize("color_mode", ["light", "dark"])
def test_live_production_shell_reports_effective_runtime_mode(color_mode) -> None:
    live_settings = Settings.model_construct(
        app_env="production",
        app_name="Data Mover",
        data_mover_mode="real",
    )

    request = _request()
    request.scope["headers"] = [
        (b"cookie", f"data_mover_color_mode={color_mode}".encode()),
    ]
    rendered = render_html(
        app_shell(
            "Live content",
            request=request,
            settings=live_settings,
            auth=None,
            page_title="Live",
        )
    )

    assert "Production live workspace" in rendered
    assert "Transfers use configured endpoints and may change remote systems" in rendered
    assert "Production environment · Remote systems may be changed" in rendered
    assert "Live transfers" in rendered
    assert f'data-theme="{color_mode}"' in rendered
    assert re.search(
        r'class="hedron-environment-banner"[^>]*role="status"[^>]*'
        r'data-hedron-environment-banner="true"[^>]*data-hedron-tone="danger"',
        rendered,
    )
    assert f"Version {APP_VERSION}" in rendered
    assert "Demo" not in rendered
    assert "Sandbox" not in rendered


@pytest.mark.parametrize("mode", ["demo", "real"])
@pytest.mark.parametrize("authentication", ["local_password", "trusted_header"])
def test_login_presentation_preserves_auth_and_runtime_contract(access_app, mode, authentication):
    from app.dependencies import get_settings
    from app.ui.partials.auth import render_login_page

    settings = get_settings().model_copy(
        update={"data_mover_mode": mode, "authentication_mode": authentication}
    )
    request = _request()
    request.scope["app"] = access_app
    response = render_login_page(request, settings, next="/security")
    rendered = bytes(response.body).decode()
    assert response.status_code == 200
    assert 'name="preauth_csrf_token"' in rendered
    assert 'name="next" value="/security"' in rendered
    assert "data-mover-login-card" in rendered
    assert "data-mover-login-illustration" in rendered
    assert "Secure transfer workflow" not in rendered
    assert "hedron-process-flow" not in rendered
    assert "Approved systems" in rendered
    assert "A clear audit trail" in rendered
    if mode == "demo":
        assert "Demo workspace · No external systems are contacted." in rendered
    else:
        assert "Live workspace · Transfers may change remote systems." in rendered
        assert "Safe demo environment" not in rendered
        assert "No external systems are contacted" not in rendered
    if authentication == "trusted_header":
        assert "Continue with federated sign-in" in rendered
        assert 'action="/login/federated"' in rendered
        assert 'name="password"' not in rendered
        assert 'href="/register"' not in rendered
    else:
        assert 'autocomplete="current-password"' in rendered
        assert 'autocomplete="username"' in rendered
        assert 'href="/password/forgot"' in rendered
        assert 'href="/register"' in rendered


def test_login_support_reference_has_a_copy_action(access_app) -> None:
    from app.dependencies import get_settings
    from app.ui.partials.auth import render_login_page

    request = _request()
    request.scope["app"] = access_app
    response = render_login_page(
        request,
        get_settings(),
        error="We could not complete sign-in.",
        error_reference="req-12345",
    )
    rendered = bytes(response.body).decode()

    assert "Reference: req-12345" in rendered
    assert "Copy support reference" in rendered


def test_invitation_panel_uses_full_width_fields_and_spaced_history() -> None:
    html = render_html(
        ui.invitation_panel(
            _request(),
            [],
            [SimpleNamespace(name="user")],  # pyright: ignore[reportArgumentType]
            csrf_token="invite-csrf",  # pyright: ignore[reportArgumentType]
        )
    )

    assert 'data-hedron-columns="1"' in html
    assert "Send invitation" in html
    assert "No invitations yet." in html
    assert 'class="hedron-stack"' in html


def test_audit_details_are_revealed_by_native_disclosure() -> None:
    from datetime import datetime

    audit_event = SimpleNamespace(
        occurred_at=datetime(2026, 9, 22, 12, 0),
        event_type="auth.login",
        outcome="failure",
        source_ip="127.0.0.1",
        detail='{"reason":"invalid_credentials","reference_id":"req-12345"}',
    )
    rendered = render_html(
        ui.audit_results_body(
            _request(),
            [audit_event],  # pyright: ignore[reportArgumentType]
            event_type_filter="",
            outcome_filter="",
            current_page=1,
            page_count=1,
            total_events=1,
        )
    )

    assert "View details" in rendered
    assert '<details class="hedron-expander">' in rendered
    assert "invalid_credentials" in rendered
    assert "req-12345" in rendered
    assert 'title="' not in rendered


def test_login_success_notice_remains_visible(access_app):
    response = fastapi_fixture(access_app).get("/login?password=changed")
    assert "Password changed. Sign in with your new password." in response.body
    assert "data-mover-login-card" in response.body


def test_brand_images_are_valid_png_responses(client) -> None:
    for asset_path in (
        "/assets/brand/data-mover-mark.png?v=1",
        "/assets/brand/data-mover-mark-light.png?v=1",
        "/assets/brand/data-mover-mark-dark.png?v=1",
        "/assets/brand/csio-mark.png?v=1",
    ):
        response = client.get(asset_path)
        assert response.status_code == 200
        assert response.headers["content-type"] == "image/png"
        assert response.content.startswith(b"\x89PNG\r\n\x1a\n")


def test_hedron_theme_export_preserves_native_component_appearances(access_app) -> None:
    fixture = fastapi_fixture(access_app)
    login_page = fixture.get("/login")
    assert 'data-hedron-environment-banner="true"' in login_page.body
    assert 'data-hedron-max-width="xl"' in login_page.body
    assert 'data-hedron-ambient-pattern="radial"' in login_page.body
    assert "/assets/theme.css" not in login_page.body
    assert "/app-assets/data-mover-components.css" not in login_page.body
    desktop_styles = fixture.get("/app-assets/hedron-desktop.css")
    assert desktop_styles.status_code == 200
    assert desktop_styles.headers["content-type"].startswith("text/css")
    assert desktop_styles.headers["cache-control"] == "public, max-age=3600"
    assert '.hedron-button[data-hedron-appearance="outline"]' in desktop_styles.body
    assert '.hedron-surface[data-hedron-appearance="raised"]' in desktop_styles.body
    assert re.search(r"@media\s*\([^)]*max-width\s*:", desktop_styles.body, re.IGNORECASE)
    assert re.search(r"@media\s*\([^)]*hover\s*:\s*none", desktop_styles.body, re.IGNORECASE)
    assert re.search(r"@media\s*\([^)]*min-width\s*:", desktop_styles.body, re.IGNORECASE)
    assert "@media (prefers-reduced-motion: reduce)" in desktop_styles.body
    assert "--hedron-nav-width: 12rem;" in desktop_styles.body
    assert ".data-mover-app-shell {" not in desktop_styles.body
    assert ".data-mover-nav-footer {" not in desktop_styles.body
    assert 'href="/hedron-static/hedron-default.css"' not in fixture.get("/login").body


def test_document_head_uses_native_styles_only() -> None:
    rendered = render_html(
        document_head(
            request=_request(),
            page_title="Theme experiment",
            app_name="Data Mover",
        )
    )
    assert "/assets/theme.css" not in rendered
    assert "/app-assets/hedron-desktop.css" in rendered
    assert "/assets/navigation.css" not in rendered


def test_hedron_063_design_system_and_action_recipe() -> None:
    plan = DATA_MOVER_DESIGN.explain()
    assert plan.schema == "hedron.design-system-plan/1"
    assert plan.logical_id == "design:data-mover"
    assert {recipe["name"] for recipe in plan.recipes} == {
        "data-mover-primary-action",
        "data-mover-secondary-action",
        "data-mover-danger-action",
        "data-mover-panel",
        "data-mover-auth-panel",
        "data-mover-inset",
        "data-mover-compact-data",
        "data-mover-operational-status",
        "data-mover-supporting-copy",
        "data-mover-page-title",
        "data-mover-page-copy",
        "data-mover-auth-title",
        "data-mover-auth-copy",
    }
    rendered = render_html(submit_button("Run transfer"))
    assert 'data-hedron-appearance="solid"' in rendered
    assert 'data-hedron-emphasis="primary"' in rendered


def test_hedron_066_typography_and_context_contract(access_app) -> None:
    rendered = render_html(page_heading("Workspace", "Pipeline", "Move approved data safely."))
    assert 'data-hedron-type-measure="wide"' in rendered
    assert 'data-hedron-type-effect="none"' in rendered
    assert 'data-hedron-type-measure="default"' in rendered
    assert 'data-hedron-type-tracking="tight"' in rendered

    direct = render_html(
        DataMoverPageHeader("Native defaults", description="No route-level CSS required.")
    )
    assert 'data-hedron-type-measure="wide"' in direct
    assert 'data-hedron-type-effect="none"' in direct

    fixture = fastapi_fixture(access_app)
    login = fixture.get("/login")
    assert 'data-hedron-presentation="PageHeader.description=data-mover-auth-copy;' in login.body
    assert 'data-hedron-theme="folio"' in login.body
    assert "data-mover-auth-title" in login.body
    assert 'data-hedron-type-effect="none"' in login.body


def test_hedron_064_theme_export_is_conformant() -> None:
    exported = DATA_MOVER_THEME_EXPORT.to_dict()
    assert exported["design_tokens"]
    assert cast(dict[str, object], exported["conformance"])["ok"] is True


def test_folio_visual_pass_uses_native_display_and_surface_composition(access_app) -> None:
    fixture = fastapi_fixture(access_app)
    login = fixture.get("/login")
    assert 'data-hedron-theme="folio"' in login.body
    assert 'class="hedron-heading hedron-type-display"' in login.body
    assert "Move data. Keep control." in login.body
    assert 'data-hedron-ambient-pattern="grid"' not in login.body
    assert 'data-hedron-ambient-placement="fixed-canvas"' in login.body

    inset = render_html(apply_design_recipe("data-mover-inset", stacked_surface("Heading", "Body")))
    assert 'data-hedron-appearance="raised"' in inset
    assert 'data-hedron-elevation="none"' in inset
    assert 'class="hedron-stack" data-hedron-gap="md"' in inset


@pytest.mark.parametrize(
    ("path", "columns"),
    [("/profile", 3), ("/admin/users", 3), ("/security", 2), ("/pipeline?configure=true", 2)],
)
def test_desktop_panels_reflow_with_native_folio_grids(access_app, path, columns) -> None:
    fixture = fastapi_fixture(access_app)
    login = fixture.get("/login")
    page = fixture.post(
        "/login",
        data={
            "email": "admin@example.gov",
            "password": ADMIN_PASSWORD,
            "preauth_csrf_token": _preauth_token(login.body),
            "next": path,
        },
    )
    assert_page_document(page)
    assert 'data-hedron-theme="folio"' in page.body
    assert f'data-hedron-columns="1" data-hedron-columns-xl="{columns}"' in page.body
    assert 'data-hedron-shell-header-density="compact"' in page.body
    assert 'data-hedron-shell-header="static"' in page.body
    assert 'data-hedron-shell-nav-offset="none"' in page.body
    assert 'data-hedron-nav-footer-collapsed="show"' in page.body
    assert 'data-hedron-ambient-placement="fixed-canvas"' in page.body
    assert 'data-hedron-ambient-pattern="grid"' not in page.body
    assert_ui_targets_subset_of_regions(page.body, APP_REGIONS)


def test_hedron_064_presentation_contract_is_available() -> None:
    contract = DATA_MOVER_PRESENTATION.to_dict()

    assert contract["schema"] == "hedron.presentation-contract/1"
    assert contract["container_sizes"]
    assert "checkbox" in cast(set[str], contract["native_controls"])
    assert "table" in cast(set[str], contract["data_chrome"])


def test_hedron_native_stylesheet_includes_responsive_rules() -> None:
    stylesheet = desktop_default_styles()

    assert "@media (max-width" in stylesheet
    assert "@media (min-width" in stylesheet
    assert "@media (hover: none)" in stylesheet
    assert "@media (prefers-reduced-motion: reduce)" in stylesheet


def test_hedron_media_filter_handles_nested_css_and_preserves_non_mobile_rules() -> None:
    from app.ui.hedron_styles import _without_viewport_media

    stylesheet = """
    .base { content: "literal { brace }"; }
    @media (max-width: 40rem) {
        .mobile { content: "removed"; }
        @supports (display: grid) { .nested { display: grid; } }
    }
    @media (hover: none) { .touch { content: "removed"; } }
    @media (min-width: 40rem) { .desktop { display: grid; } }
    @media print { .print { color: black; } }
    /* a comment with a closing brace: } */
    """

    filtered = _without_viewport_media(stylesheet)

    assert 'content: "literal { brace }"' in filtered
    assert 'content: "removed"' not in filtered
    assert ".nested" not in filtered
    assert ".touch" not in filtered
    assert ".desktop" in filtered
    assert ".print" in filtered


def test_hedron_media_filter_rejects_unbalanced_css() -> None:
    from app.ui.hedron_styles import _without_viewport_media

    with pytest.raises(ValueError, match="Unbalanced CSS block"):
        _without_viewport_media("@media (max-width: 40rem) { .mobile { display: none; }")


def test_register_page_document(access_app) -> None:
    fixture = fastapi_fixture(access_app)
    response = fixture.get("/register")
    assert_page_document(response)
    assert_html_contains(response, "Request access")
    assert_html_contains(response, 'name="preauth_csrf_token"')


def test_login_then_profile_via_fastapi_fixture(access_app) -> None:
    fixture = fastapi_fixture(access_app)
    login_page = fixture.get("/login")
    assert_page_document(login_page)
    token = _preauth_token(login_page.body)

    # TestClient inside fastapi_fixture follows redirects and keeps cookies.
    profile = fixture.post(
        "/login",
        data={
            "email": "admin@example.gov",
            "password": ADMIN_PASSWORD,
            "preauth_csrf_token": token,
            "next": "/profile",
        },
    )
    assert_page_document(profile)
    assert_html_contains(profile, "Account settings")
    assert_html_contains(profile, "admin@example.gov")


def test_color_mode_toggle_switches_mode_and_returns_to_current_page(access_app) -> None:
    client = cast(TestClient, fragment_client(access_app))
    login_page = client.get("/login")
    signed_in = client.post(
        "/login",
        data={
            "email": "admin@example.gov",
            "password": ADMIN_PASSWORD,
            "preauth_csrf_token": _preauth_token(login_page.text),
            "next": "/profile",
        },
        follow_redirects=True,
    )
    csrf = _session_csrf(signed_in.text)

    assert 'role="switch"' in signed_in.text
    assert ">Dark mode</label>" in signed_in.text
    assert ">Appearance<" not in signed_in.text
    assert 'type="checkbox" name="dark_mode"' in signed_in.text
    assert 'data-color-mode-form="true"' in signed_in.text
    assert 'hx-post="/preferences/theme"' in signed_in.text
    assert 'hx-swap="none"' in signed_in.text
    assert 'class="hedron-account-summary data-mover-account-summary"' in signed_in.text
    assert 'class="hedron-account-copy"' in signed_in.text
    assert 'data-hedron-nav-collapse="never"' in signed_in.text
    assert 'class="hedron-app-shell-nav-toggle"' not in signed_in.text
    assert re.search(
        r'<a[^>]*href="/profile"[^>]*data-hedron-account-summary="true"',
        signed_in.text,
    )
    assert re.search(
        r'<a[^>]*href="/profile"[^>]*data-hedron-brand="true"',
        signed_in.text,
    )
    assert 'data-hedron-mark-size="lg"' in signed_in.text
    assert 'data-hedron-mark-shape="circle"' in signed_in.text
    initial_switch = signed_in.text.split('name="dark_mode"', 1)[1].split(">", 1)[0]
    assert 'data-theme="dark"' in signed_in.text
    assert " checked" in initial_switch
    assert 'type="hidden" name="next" value="/profile"' in signed_in.text

    switched = client.post(
        "/preferences/theme",
        data={
            "csrf_token": csrf,
            "theme": "folio",
            "next": "/profile",
        },
        headers={"HX-Request": "true"},
        follow_redirects=False,
    )

    assert switched.status_code == 204
    light_profile = client.get("/profile")
    assert 'data-theme="light"' in light_profile.text
    light_switch = light_profile.text.split('name="dark_mode"', 1)[1].split(">", 1)[0]
    assert " checked" not in light_switch
    assert 'aria-checked="false"' in light_profile.text

    logged_out = client.post(
        "/logout",
        data={"csrf_token": _session_csrf(light_profile.text)},
        follow_redirects=False,
    )
    assert logged_out.status_code == 303

    fresh_browser = cast(TestClient, fragment_client(access_app))
    fresh_login = fresh_browser.get("/login")
    restored = fresh_browser.post(
        "/login",
        data={
            "email": "admin@example.gov",
            "password": ADMIN_PASSWORD,
            "preauth_csrf_token": _preauth_token(fresh_login.text),
            "next": "/profile",
        },
        follow_redirects=True,
    )
    restored_switch = restored.text.split('name="dark_mode"', 1)[1].split(">", 1)[0]
    assert 'data-theme="light"' in restored.text
    assert " checked" not in restored_switch


def test_htmx_profile_update_returns_fragment(access_app) -> None:
    client = cast(TestClient, fragment_client(access_app))
    login_page = client.get("/login")
    token = _preauth_token(login_page.text)
    signed_in = client.post(
        "/login",
        data={
            "email": "admin@example.gov",
            "password": ADMIN_PASSWORD,
            "preauth_csrf_token": token,
            "next": "/profile",
        },
        follow_redirects=True,
    )
    assert signed_in.status_code == 200
    csrf = _session_csrf(signed_in.text)

    response = client.post(
        "/profile",
        data={
            "csrf_token": csrf,
            "full_name": "Hedron Admin",
            "organization": "Data Mover",
            "job_title": "Tester",
            "phone": "",
        },
        headers={"HX-Target": "#profile-form-region", "Accept": "text/html"},
    )
    adapter = AdapterResponse(response.status_code, response.text, dict(response.headers))
    assert_fragment_body(adapter, contains="profile-form-region")
    assert_html_contains(adapter, "Hedron Admin")
    assert_html_contains(adapter, "Your profile has been updated")
    assert_html_contains(adapter, "hedron-toast")


def test_htmx_admin_users_requires_auth(access_app) -> None:
    client = cast(TestClient, fragment_client(access_app))
    response = client.get(
        "/admin/users",
        headers={"HX-Target": "#user-directory", "Accept": "text/html"},
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert response.headers.get("HX-Redirect") == "/login?next=%2Fadmin%2Fusers"


def test_alert_and_heading_render_helpers() -> None:
    assert_renders(alert_box("Saved.", kind="success"), contains="Saved.")
    assert_renders(alert_box("Broken."), contains="Broken.")
    html = assert_renders(
        page_heading("Workspace", "Your profile", "Update account details."),
        contains="Your profile",
        mode=RenderMode.FRAGMENT,
    )
    assert "Workspace" in html
    assert "Update account details." in html


def test_profile_form_render_html() -> None:
    auth = SimpleNamespace(
        user=SimpleNamespace(
            full_name="Ada Admin",
            email_original="ada@example.gov",
            organization="DoD",
            job_title="Engineer",
            phone="",
            status="active",
            role_names=["administrator"],
        )
    )
    html = render_html(  # pyright: ignore[reportArgumentType]
        ui.profile_form(
            _request(),
            auth,  # pyright: ignore[reportArgumentType]
            csrf_token="test-csrf",  # pyright: ignore[reportArgumentType]
        )
    )
    assert 'id="profile-form-region"' in html
    assert 'name="csrf_token"' in html
    assert 'value="Ada Admin"' in html
    assert 'hx-post="/profile"' in html


def test_password_form_render_html() -> None:
    html = render_html(ui.password_form(_request(), csrf_token="pw-csrf"))
    assert 'id="password-form-region"' in html
    assert 'hx-post="/profile/password"' in html
    assert 'data-hedron-password-toggle="new_password"' in html


def test_password_form_success_swaps_to_sign_in() -> None:
    html = render_html(
        ui.password_form(_request(), csrf_token="pw-csrf", success="Password changed.")
    )
    assert "Password changed." in html
    assert "Return to sign in" in html
    assert 'hx-post="/profile/password"' not in html


def test_user_directory_fragment_render() -> None:
    html = render_html(
        ui.user_directory(
            _request(),
            [],
            csrf_token="admin-csrf",
            authentication_mode="local_password",
            query="",
            status_filter="",
            page=1,
            page_count=1,
        )
    )
    assert 'id="user-directory"' in html
    assert 'id="user-directory-body"' in html
    assert "Account" in html
    assert "No users found." in html


@pytest.mark.parametrize("status", ["disabled", "active"])
def test_user_directory_groups_account_identity_in_one_column(status) -> None:
    user = SimpleNamespace(
        id="user-1",
        email_original="ada@example.gov",
        full_name="Ada Lovelace",
        status=status,
        is_active=status == "active",
        email_verified_at=None,
        role_names=["user"],
    )
    html = render_html(
        ui.user_directory(
            _request(),
            [user],  # pyright: ignore[reportArgumentType]
            csrf_token="admin-csrf",
            authentication_mode="local_password",
            query="",
            status_filter="",
            page=1,
            page_count=1,
        )
    )

    assert ">Account</th>" in html
    assert ">Full name</th>" not in html
    assert html.index(">ada@example.gov<") < html.index(">Ada Lovelace<")
    assert 'data-hedron-density="compact"' in html
    assert 'data-hedron-sticky-header="true"' in html
    assert 'data-hedron-zebra="true"' in html
    if status == "active":
        assert 'data-hedron-dialog-open="#toggle-user-user-1"' in html
        assert html.index("</table>") < html.index('<dialog id="toggle-user-user-1"')


def test_session_list_and_secret_slot_render_html() -> None:
    from datetime import datetime

    from app.services.secrets import SECRET_PROVIDERS

    auth = SimpleNamespace(session=SimpleNamespace(id="current-session"))
    sessions = [
        SimpleNamespace(
            id="current-session",
            user_agent="TestClient",
            last_seen_at=datetime(2026, 1, 1, 12, 0, 0),
            source_ip="127.0.0.1",
        ),
        SimpleNamespace(
            id="other-session",
            user_agent="Other Browser",
            last_seen_at=datetime(2026, 1, 1, 11, 0, 0),
            source_ip="10.0.0.2",
        ),
    ]
    session_html = render_html(
        ui.session_list(  # pyright: ignore[reportArgumentType]
            _request(),
            sessions,  # pyright: ignore[reportArgumentType]
            auth=auth,  # pyright: ignore[reportArgumentType]
            csrf_token="sess-csrf",
        )
    )
    assert 'id="session-list"' in session_html
    assert "Current" in session_html
    assert "Revoke" in session_html
    assert "profile/sessions/other-session/revoke" in session_html
    assert "data-hedron-dialog-open" in session_html

    slot = render_html(ui.secret_slot(_request(), SECRET_PROVIDERS[0], None, csrf_token="sec-csrf"))
    assert 'id="secret-slot-mss"' in slot
    assert 'class="hedron-avatar"' in slot
    assert "MSS_API_TOKEN" in slot
    assert 'id="mss-endpoint"' in slot
    assert 'id="mss-token"' in slot
    assert slot.count('id="mss-token"') == 1
    assert 'id="mss-token-visibility"' in slot
    assert "security/secrets/mss" in slot
    assert "platform administrator" in slot
    assert "dataset page provides the dataset RID" in slot
    assert 'class="hedron-action-group"' in slot

    configured_slot = render_html(
        ui.secret_slot(
            _request(),
            SECRET_PROVIDERS[0],
            SimpleNamespace(
                id="synthetic-secret-id",
                updated_at=datetime(2026, 1, 1, 12, 0, 0),
                nonce="synthetic-nonce",
                key_nonce="synthetic-key-nonce",
                validation_message="Connection ready",
            ),
            csrf_token="sec-csrf",
        )
    )
    assert "Save changes" in configured_slot
    assert "Delete connection" in configured_slot
    assert configured_slot.index("Save changes") < configured_slot.index("Delete connection")

    postgres_provider = next(
        provider for provider in SECRET_PROVIDERS if provider.name == "postgres"
    )
    postgres = render_html(
        ui.secret_slot(_request(), postgres_provider, None, csrf_token="sec-csrf")
    )
    assert 'id="secret-slot-postgres"' in postgres
    assert "DATABASE_URL" in postgres
    assert "Find these values in pgAdmin" in postgres
    assert "Login/Group Roles has the username" in postgres
    assert "pgAdmin cannot reveal an existing role password" in postgres
    assert all(
        f'id="postgres-{field}"' in postgres
        for field in ("host", "port", "database", "username", "password", "sslmode")
    )

    mcscop_provider = next(provider for provider in SECRET_PROVIDERS if provider.name == "mcscop")
    mcscop = render_html(ui.secret_slot(_request(), mcscop_provider, None, csrf_token="sec-csrf"))
    assert 'id="secret-slot-mcscop"' in mcscop
    assert "MCSCOP_API_TOKEN" in mcscop
    assert "MCS-COP API endpoint and token" in mcscop
    assert all(
        f'id="mcscop-{field}"' in mcscop
        for field in ("endpoint", "token", "dataset_rid", "branch", "ca_profile")
    )


def test_audit_results_and_invitation_panel_render_html() -> None:
    from datetime import datetime

    events = [
        SimpleNamespace(
            occurred_at=datetime(2026, 1, 1, 12, 0, 0),
            event_type="auth.login",
            outcome="success",
            source_ip="127.0.0.1",
            detail="{}",
        )
    ]
    audit = render_html(
        ui.audit_results(
            _request(),
            events,  # pyright: ignore[reportArgumentType]
            event_type_filter="auth.login",
            outcome_filter="",
            current_page=1,
            page_count=1,
            total_events=1,
        )
    )
    assert 'id="audit-results-region"' in audit
    assert "auth.login" in audit

    panel = render_html(
        ui.invitation_panel(
            _request(),
            [],
            [  # pyright: ignore[reportArgumentType]
                SimpleNamespace(name="administrator"),
                SimpleNamespace(name="user"),
            ],
            csrf_token="inv-csrf",
        )
    )
    assert 'id="invitation-panel"' in panel
    assert "admin/invitations" in panel
    assert re.search(r'<option[^>]+value="user"[^>]+selected', panel)


def test_login_via_page_fixture_uses_hedron_asserts(page) -> None:
    from tests.helpers import fixture_login

    profile = fixture_login(page)
    assert_page_document(profile)
    assert_html_contains(profile, "Account settings")
    assert_html_contains(profile, "admin@example.gov")


def test_authenticated_shell_has_main_panel_and_toast_host(page) -> None:
    from tests.helpers import fixture_login

    profile = fixture_login(page)
    assert_html_contains(profile, 'id="main-panel"')
    assert_html_contains(profile, 'id="hedron-toast"')
    assert_html_contains(profile, 'id="side-nav"')
    assert_html_contains(profile, 'class="hedron-app-shell-nav data-mover-side-nav"')
    assert profile.body.count('data-hedron-variant="workspace"') >= 2
    assert 'class="hedron-app-shell-nav-toggle"' not in profile.body
    assert "data-hedron-nav-preference=" not in profile.body
    assert_html_contains(profile, 'data-hedron-icon="data-mover-pipeline"')
    assert_html_contains(profile, 'data-hedron-icon="data-mover-connections"')
    assert_html_contains(profile, 'data-hedron-icon="data-mover-account"')
    assert_html_contains(profile, 'data-hedron-icon="data-mover-team"')
    assert_html_contains(profile, 'data-hedron-icon="data-mover-activity"')
    assert_html_contains(profile, "Diagnostics")
    assert "01 · Pipeline" not in profile.body
    assert "02 · Connections" not in profile.body
    assert "03 · Account" not in profile.body
    assert "04 · Team" not in profile.body
    assert "05 · Activity" not in profile.body
    assert_html_contains(profile, "Audit log")
    assert_html_contains(profile, 'hx-target="#main-panel"')
    assert_html_contains(profile, 'hx-select="#main-panel"')
    assert_html_contains(profile, 'hx-push-url="true"')
    assert_html_contains(profile, 'type="checkbox" name="dark_mode"')
    assert_html_contains(profile, ">Dark mode</label>")
    assert ">Appearance<" not in profile.body
    assert 'data-hx-push-url="true"' not in profile.body
    assert 'hx-select-oob="#side-nav"' not in profile.body
    assert_html_contains(profile, "historyCacheSize")


def test_hedron_emits_htmx_core_before_extensions(page) -> None:
    response = page.get("/login")
    core = response.body.index("hedron-static/htmx.min.js")
    head_support = response.body.index("hedron-static/ext/head-support.js")
    sse = response.body.index("hedron-static/ext/sse.js")
    assert core < head_support
    assert core < sse


def test_complete_browser_surface_is_registered_with_hedron(access_app) -> None:
    from hedron_core.registry import get_registry

    _ = access_app
    routes = [
        route for route in get_registry().routes() if route.module.startswith("app.ui.routes")
    ]
    assert Counter(route.kind for route in routes) == {
        "page": 14,
        "action": 41,
        "view": 6,
    }
    assert {
        "/admin/diagnostics/matrix/preview",
        "/admin/diagnostics/matrix/plans/{plan_id}/accept",
        "/admin/diagnostics/matrix/plans/{plan_id}/run",
    } <= {route.path for route in routes if route.kind == "action"}
    assert all(route.operation_id.startswith(f"hedron_{route.kind}_") for route in routes)
    assert all("csrf" in route.htmx_inference for route in routes if route.kind == "action")
    promotion = next(route for route in routes if route.path == "/admin/users/{user_id}/promote")
    assert "promotion-dialog-feedback" in str(promotion.htmx_inference["fragment_regions"])


def test_every_unsafe_ui_route_declares_an_application_csrf_boundary(access_app) -> None:
    """Keep Hedron's disabled CSRF middleware from becoming an unguarded route."""
    import inspect

    protected_parameter_names = {"_csrf", "preauth_csrf_token", "token"}
    missing: list[str] = []
    for route in access_app.routes:
        if "POST" not in getattr(route, "methods", set()):
            continue
        parameters = set(inspect.signature(route.endpoint).parameters)
        if parameters.isdisjoint(protected_parameter_names):
            missing.append(route.path)
    assert missing == []


def test_htmx_nav_swaps_main_panel_without_shell_chrome(access_app) -> None:
    client = cast(TestClient, fragment_client(access_app))
    login_page = client.get("/login")
    token = _preauth_token(login_page.text)
    signed_in = client.post(
        "/login",
        data={
            "email": "admin@example.gov",
            "password": ADMIN_PASSWORD,
            "preauth_csrf_token": token,
            "next": "/profile",
        },
        follow_redirects=True,
    )
    assert signed_in.status_code == 200

    security = client.get(
        "/security",
        headers={"HX-Target": "#main-panel", "Accept": "text/html"},
    )
    adapter = AdapterResponse(security.status_code, security.text, dict(security.headers))
    assert security.status_code == 200
    assert_fragment_body(adapter, contains="main-panel")
    assert_html_contains(adapter, "security-tabs")
    assert_html_contains(adapter, "hx-swap-oob")
    assert_html_contains(adapter, "data-mover-nav-footer")
    assert_html_contains(adapter, "Demo mode")
    assert_html_contains(adapter, "Credentials encrypted")
    assert_html_contains(adapter, 'data-hedron-icon="data-mover-team"')
    assert_html_contains(adapter, 'data-hedron-icon="data-mover-activity"')
    assert "<!doctype" not in security.text.lower()
    assert security.headers.get("HX-Push-Url")


def test_htmx_profile_update_emits_toast_oob(access_app) -> None:
    client = cast(TestClient, fragment_client(access_app))
    login_page = client.get("/login")
    token = _preauth_token(login_page.text)
    signed_in = client.post(
        "/login",
        data={
            "email": "admin@example.gov",
            "password": ADMIN_PASSWORD,
            "preauth_csrf_token": token,
            "next": "/profile",
        },
        follow_redirects=True,
    )
    csrf = _session_csrf(signed_in.text)
    response = client.post(
        "/profile",
        data={
            "csrf_token": csrf,
            "full_name": "Toast Admin",
            "organization": "Data Mover",
            "job_title": "Tester",
            "phone": "",
        },
        headers={"HX-Target": "#profile-form-region", "Accept": "text/html"},
    )
    adapter = AdapterResponse(response.status_code, response.text, dict(response.headers))
    assert_fragment_body(adapter, contains="profile-form-region")
    assert_html_contains(adapter, "Your profile has been updated")
    assert_html_contains(adapter, "hedron-toast")
    assert 'hx-swap-oob="beforeend"' in response.text
    assert 'id="hedron-toast"' in response.text
    assert "hedron-toast" in response.text


def test_session_list_uses_dialog_confirm(access_app) -> None:
    from datetime import datetime

    auth = SimpleNamespace(session=SimpleNamespace(id="current-session"))
    sessions = [
        SimpleNamespace(
            id="current-session",
            user_agent="TestClient",
            last_seen_at=datetime(2026, 1, 1, 12, 0, 0),
            source_ip="127.0.0.1",
        ),
        SimpleNamespace(
            id="other-session",
            user_agent="Other Browser",
            last_seen_at=datetime(2026, 1, 1, 11, 0, 0),
            source_ip="10.0.0.2",
        ),
    ]
    session_html = render_html(
        ui.session_list(  # pyright: ignore[reportArgumentType]
            _request(),
            sessions,  # pyright: ignore[reportArgumentType]
            auth=auth,  # pyright: ignore[reportArgumentType]
            csrf_token="sess-csrf",
        )
    )
    assert 'data-hedron-dialog-open="#revoke-session-other-session"' in session_html
    assert 'id="revoke-session-other-session"' in session_html
    assert "hedron-dialog" in session_html


def test_admin_pagination_uses_hedron_markup() -> None:
    html = render_html(
        ui.hedron_pagination(
            page=2,
            page_size=10,
            total=45,
            base_path="/admin/users",
            target="#user-directory-body",
        )
    )
    assert "hedron-pagination" in html
    assert 'hx-target="#user-directory-body"' in html
    assert 'hx-swap="innerHTML"' in html
    assert "page=2" in html


def test_security_activity_lazy_placeholder() -> None:
    html = render_html(ui.security_activity_lazy(_request()))
    assert 'id="security-activity"' in html
    assert "hedron-loading" in html
    assert 'hx-get="/profile/activity"' in html
    assert 'hx-swap="innerHTML"' in html
    assert 'hx-target="#security-activity-body"' in html


def test_numeric_polling_intervals_are_seconds() -> None:
    assert hx_attrs(_request(), path="/status", polling=1.5)["hx-trigger"] == "every 1.5s"
    assert hx_attrs(_request(), path="/status", polling=45)["hx-trigger"] == "every 45s"
    assert hx_attrs(_request(), path="/status", polling="750ms")["hx-trigger"] == "every 750ms"


def test_region_busy_attributes_use_hedron_061_action_lifecycle() -> None:
    attrs = hx_attrs(_request(), path="/status", method="post", busy="region", indicator="#busy")
    assert attrs["data-hedron-busy"] == "region"
    assert attrs["data-hedron-action-phase"] == "idle"
    assert attrs["data-hedron-busy-indicator"] == "#busy"


def test_password_form_field_errors() -> None:
    html = render_html(
        ui.password_form(
            _request(),
            csrf_token="csrf",
            field_errors={"new_password_confirm": "New passwords do not match."},
        )
    )
    assert 'id="new_password_confirm-error"' in html
    assert "hedron-field-error" in html
    assert "do not match" in html
    assert 'aria-invalid="true"' in html


def test_audit_results_lazy_uses_hedron_lazy() -> None:
    html = render_html(ui.audit_results_lazy(_request()))
    assert 'id="audit-results-region"' in html
    assert "hedron-loading" in html
    assert 'hx-get="/admin/audit/results"' in html
    assert "Loading audit activity" in html


def test_audit_panel_includes_refresh_button() -> None:
    html = render_html(
        ui.audit_panel(
            _request(),
            [],
            event_type_filter="",
            outcome_filter="",
            current_page=1,
            page_count=1,
            total_events=0,
            lazy=True,
        )
    )
    assert 'data-hedron-align="end"' in html
    assert 'hx-get="/admin/audit/results"' in html
    assert 'hx-target="#audit-results-region"' in html
    assert 'hx-target="#audit-results-region-body"' in html
    assert_ui_targets_subset_of_regions(html, APP_REGIONS)


def test_saved_policy_label_explicitly_explains_operator_enforced_manual_start() -> None:
    from dataclasses import replace
    from datetime import datetime

    from app.services.secrets import SECRET_PROVIDERS, ConnectionEditHints

    spec = next(provider for provider in SECRET_PROVIDERS if provider.name == "databricks")
    disabled = replace(
        spec,
        fields=tuple(
            replace(field, options=("manual",)) if field.name == "startup_policy" else field
            for field in spec.fields
        ),
    )
    markup = render_html(
        ui.secret_slot(
            _request(),
            disabled,
            SimpleNamespace(
                id="synthetic-secret-id",
                updated_at=datetime(2026, 1, 1, 12),
                nonce="synthetic-nonce",
                key_nonce="synthetic-key-nonce",
            ),
            csrf_token="sec-csrf",
            edit_hints=ConnectionEditHints(
                frozenset({"startup_policy"}), startup_policy="allow_start"
            ),
        )
    )
    assert "Reset to manual (automatic startup disabled by operator)" in markup
    assert "Keep saved: Allow automatic startup" not in markup
    assert 'value="allow_start"' not in markup


@pytest.mark.parametrize("provider_name", ["mss", "mcscop", "postgres", "databricks"])
def test_saved_connection_cards_use_natural_alignment_short_placeholders_and_scoped_guidance(
    provider_name,
) -> None:
    import re
    from datetime import datetime

    from app.services.secrets import SECRET_PROVIDERS, ConnectionEditHints

    provider = next(p for p in SECRET_PROVIDERS if p.name == provider_name)
    markup = render_html(
        ui.secret_slot(
            _request(),
            provider,
            SimpleNamespace(
                id="synthetic-secret-id",
                updated_at=datetime(2026, 1, 1, 12),
                nonce="synthetic-nonce",
                key_nonce="synthetic-key-nonce",
            ),
            csrf_token="sec-csrf",
            edit_hints=ConnectionEditHints(
                frozenset(field.name for field in provider.fields),
                startup_policy="manual" if provider_name == "databricks" else "",
            ),
        )
    )
    assert 'placeholder="•••••••• Saved"' in markup
    assert 'data-hedron-form-grid-alignment="natural"' in markup
    assert "Leave fields blank to keep saved values" in markup
    credential = "password" if provider_name == "postgres" else "token"
    toggle = re.search(
        r'<button[^>]*id="' + provider_name + "-" + credential + r'-visibility"[^>]*>', markup
    )
    assert toggle is not None and "disabled" in toggle.group(0)
    assert 'aria-label="Show entered value"' in toggle.group(0)
    if provider_name == "postgres":
        assert "Access changes are tested." in markup
        assert "Expiry-only edits" not in markup and "Policy and expiry edits" not in markup
    elif provider_name == "databricks":
        assert "Policy and expiry edits do not retest." in markup
    else:
        assert "Expiry-only edits do not retest." in markup
        assert "Policy and expiry edits" not in markup
