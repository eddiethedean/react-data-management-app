"""Mount-aware HTML shell for the bundled React frontend."""

from __future__ import annotations

import html
import json
from pathlib import Path

from fastapi import Request, Response, status
from fastapi.staticfiles import StaticFiles
from starlette._utils import get_route_path
from starlette.types import Scope

from app.infrastructure.http_mount import mounted_path
from app.security.cookies import COLOR_MODE_COOKIE, request_cookie_values

_REACT_PATHS = {
    "/",
    "/login",
    "/register",
    "/password/forgot",
    "/password/reset",
    "/registration/verify",
    "/invitations/accept",
    "/pipeline",
    "/profile",
    "/security",
    "/admin/users",
    "/admin/audit",
    "/admin/diagnostics",
}


_THEME_COLORS = {"light": "#ffffff", "dark": "#111b2b"}


class MountedStaticFiles(StaticFiles):
    def get_path(self, scope: Scope) -> str:
        app_root = scope.get("app_root_path", "")
        root = scope.get("root_path", "")
        # Workbench can strip the app prefix while keeping it in the ASGI root.
        if app_root and root.startswith(f"{app_root}/") and get_route_path(scope) == scope["path"]:
            scope = {**scope, "root_path": root[len(app_root) :]}
        return super().get_path(scope)


def should_serve_react(request: Request) -> bool:
    if request.method not in {"GET", "HEAD"}:
        return False
    path = get_route_path(request.scope).rstrip("/") or "/"
    return path in _REACT_PATHS


def react_shell_response(request: Request, *, status_code: int = status.HTTP_200_OK) -> Response:
    root = Path(__file__).resolve().parents[1] / "static" / "react"
    manifest_path = root / "react-assets.json"
    if not manifest_path.exists():
        return Response(
            "The React frontend bundle is missing. Build the frontend with `npm run build`.",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            media_type="text/plain",
            headers={"Cache-Control": "no-store"},
        )
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        entry = manifest["index.html"]
        script = mounted_path(request, f"/assets/react/{entry['file']}")
        styles = [mounted_path(request, f"/assets/react/{path}") for path in entry.get("css", [])]
    except (OSError, KeyError, TypeError, ValueError):
        return Response(
            "The React frontend bundle is invalid.", status_code=503, media_type="text/plain"
        )
    mount = mounted_path(request, "/").rstrip("/")
    page_path = get_route_path(request.scope).rstrip("/") or "/"
    color_mode = next(
        (
            value
            for value in request_cookie_values(request, COLOR_MODE_COOKIE)
            if value in {"light", "dark"}
        ),
        "",
    )
    # Without a saved choice, the stylesheet follows the computer's color setting.
    theme = f' data-theme="{color_mode}"' if color_mode else ""
    theme_color = (
        f'<meta name="theme-color" content="{_THEME_COLORS[color_mode]}">'
        if color_mode
        else "".join(
            f'<meta name="theme-color" media="(prefers-color-scheme: {mode})" content="{color}">'
            for mode, color in _THEME_COLORS.items()
        )
    )
    icon = html.escape(mounted_path(request, "/assets/brand/frog/favicon.svg"), quote=True)
    title = html.escape(getattr(request.app.state.settings, "app_name", "Data Mover"), quote=True)
    links = "".join(
        f'<link rel="stylesheet" href="{html.escape(url, quote=True)}">' for url in styles
    )
    document = (
        f'<!doctype html><html lang="en"{theme}><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<meta name="app-mount" content="{html.escape(mount, quote=True)}">'
        f'<meta name="app-page-path" content="{html.escape(page_path, quote=True)}">'
        f'<meta name="api-base" content="{html.escape(mounted_path(request, "/api/ui/v1"), quote=True)}">'
        f'{theme_color}<link rel="icon" type="image/svg+xml" href="{icon}">'
        f"<title>{title}</title>{links}</head>"
        '<body><div id="root"><main class="shell-recovery"><h1>Loading Data Mover</h1>'
        "<p>If this page remains open, enable JavaScript or check that the app bundle is available, then reload Data Mover.</p>"
        "</main></div>"
        f'<script type="module" src="{html.escape(script, quote=True)}"></script></body></html>'
    )
    return Response(
        document,
        status_code=status_code,
        media_type="text/html",
        headers={"Cache-Control": "no-store"},
    )
