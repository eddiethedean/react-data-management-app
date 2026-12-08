"""Deployment-aware application URLs for the React application."""

from __future__ import annotations

import os
import posixpath
from urllib.parse import urlsplit, urlunsplit

from fastapi import Request
from fastapi_workbench import normalize_http_origin
from fastapi_workbench.mount import is_local_path, normalize_mount_path, prefix_local_path
from starlette._utils import get_route_path


def connect_runtime() -> bool:
    product = os.environ.get("POSIT_PRODUCT") or os.environ.get("RSTUDIO_PRODUCT", "")
    return product.strip().upper() == "CONNECT"


def validate_connect_request(request: Request) -> bool:
    """Fail closed when Connect supplies inconsistent proxy metadata."""
    values = request.headers.getlist("rstudio-connect-app-base-url")
    if not connect_runtime() or not values:
        return True
    if len(values) != 1:
        return False
    try:
        _, mount = external_base_parts(values[0])
    except ValueError:
        return False
    return bool(mount) and mount == browser_mount(request)


def external_base_parts(value: str) -> tuple[str, str]:
    """Validate an absolute base URL from configuration or native Connect."""
    base = urlsplit(value)
    if (
        any(char.isspace() or ord(char) < 32 or char == "\\" for char in value)
        or base.query
        or base.fragment
    ):
        raise ValueError("Invalid external base URL")
    origin = normalize_http_origin(f"{base.scheme}://{base.netloc}")
    mount = normalize_mount_path(base.path)
    if base.path not in {"", "/"} and not mount:
        raise ValueError("Invalid mount in external base URL")
    return origin, mount


def browser_mount(request: Request) -> str:
    """Read the mount supplied by the ASGI server."""
    return normalize_mount_path(str(request.scope.get("root_path") or ""))


def safe_next_path(value: str) -> str:
    try:
        parts = urlsplit(value)
    except ValueError:
        return "/pipeline"
    if (
        not is_local_path(parts.path)
        or parts.scheme
        or parts.netloc
        or any(ord(char) < 32 or char == "\\" for char in value)
    ):
        return "/pipeline"
    return value


def mounted_path(request: Request, path: str) -> str:
    """Prefix an app-local path for the browser, retaining its query and fragment."""
    parsed = urlsplit(path)
    if not is_local_path(parsed.path) or parsed.scheme or parsed.netloc:
        raise ValueError("Expected an application-local path")
    mounted = prefix_local_path(parsed.path, browser_mount(request)).rstrip("/") or "/"
    return urlunsplit(("", "", mounted, parsed.query, parsed.fragment))


def redirect_path(request: Request, path: str) -> str:
    """Build a redirect target that works from both Workbench entry points.

    Workbench's session URL already contains ``/s/.../p/...``. Its legacy
    ``/proxy/<port>/`` entry point rewrites path-absolute ``Location`` headers
    by adding that prefix, so a mounted absolute redirect would become
    ``/proxy/<port>/s/...`` and 404. Relative targets avoid that rewrite while
    still resolving to the same app-local destination from either entry point.
    """
    parsed = urlsplit(path)
    if not is_local_path(parsed.path) or parsed.scheme or parsed.netloc:
        raise ValueError("Expected an application-local path")
    if connect_runtime() and request.headers.get("rstudio-connect-app-base-url"):
        return path
    mount = browser_mount(request)
    if not (mount.startswith("/s/") or mount.startswith("/proxy/")):
        return mounted_path(request, path)

    target = parsed.path.rstrip("/") or "/"
    current = get_route_path(request.scope)
    start = posixpath.dirname(current.lstrip("/")) or "."
    relative = posixpath.relpath(target.lstrip("/") or ".", start=start)
    if target != "/" and all(part in {".", ".."} for part in relative.split("/")):
        # A dot-only reference denotes a directory and browsers add a trailing
        # slash while resolving it. That extra slash invokes Starlette's route
        # redirect, whose path-absolute Location can escape a Workbench mount.
        # Name the target explicitly so the first redirect lands on the route.
        relative = posixpath.normpath(posixpath.join(relative, "..", posixpath.basename(target)))
    suffix = f"?{parsed.query}" if parsed.query else ""
    if parsed.fragment:
        suffix += f"#{parsed.fragment}"
    return f"{relative}{suffix}"
