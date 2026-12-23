"""Application cookie names and duplicate-cookie parsing."""

from __future__ import annotations

from fastapi import Request, Response

from app.config import Settings
from app.infrastructure.http_mount import browser_mount, connect_runtime

ACCESS_COOKIE = "access_registry_access"
REFRESH_COOKIE = "access_registry_refresh"
SESSION_CSRF_COOKIE = "access_registry_csrf"
PREAUTH_CSRF_COOKIE = "access_registry_login_csrf"
COLOR_MODE_COOKIE = "data_mover_color_mode"


def _cookie_path(request: Request, settings: Settings) -> str:
    if settings.cookie_path != "auto":
        return settings.cookie_path
    # Connect applies its own content prefix to upstream cookie paths.
    if connect_runtime() and request.headers.get("rstudio-connect-app-base-url"):
        return "/"
    return browser_mount(request) or "/"


def set_application_cookie(
    response: Response,
    request: Request,
    settings: Settings,
    name: str,
    value: str,
    *,
    max_age: int | None = None,
    httponly: bool = True,
) -> None:
    """Set an application cookie scoped to this deployment."""
    response.set_cookie(
        name,
        value,
        max_age=max_age,
        httponly=httponly,
        secure=settings.cookie_secure,
        samesite="lax",
        path=_cookie_path(request, settings),
    )


def delete_application_cookie(
    response: Response, request: Request, settings: Settings, name: str
) -> None:
    """Delete an application cookie using the same path as creation."""
    response.delete_cookie(
        name,
        path=_cookie_path(request, settings),
        secure=settings.cookie_secure,
        httponly=True,
        samesite="lax",
    )


def set_color_mode_cookie(
    response: Response, *, request: Request, settings: Settings, color_mode: str
) -> None:
    """Remember a chosen theme across browser sessions, or forget it when none is chosen."""
    if settings.cookie_path not in {"auto", "/"}:
        response.delete_cookie(
            COLOR_MODE_COOKIE, path="/", secure=settings.cookie_secure, httponly=True
        )
    if color_mode not in {"light", "dark"}:
        delete_application_cookie(response, request, settings, COLOR_MODE_COOKIE)
        return
    set_application_cookie(
        response, request, settings, COLOR_MODE_COOKIE, color_mode, max_age=31536000
    )


def request_cookie_values(request: Request, name: str) -> list[str]:
    """Return every value for ``name`` in browser order.

    Browsers may send both a mount-scoped cookie and an older root-scoped cookie
    with the same name. ``Request.cookies`` is a dictionary and therefore drops
    all but one duplicate, which can select the stale value.
    """
    values: list[str] = []
    for header_name, raw_header in request.scope.get("headers", []):
        if bytes(header_name).lower() != b"cookie":
            continue
        header = bytes(raw_header).decode("latin-1")
        for item in header.split(";"):
            cookie_name, separator, value = item.strip().partition("=")
            if separator and cookie_name == name:
                values.append(value.strip())
    return values
