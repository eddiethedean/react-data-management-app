"""Canonical external links for email and other operator-facing messages."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from urllib.parse import quote, urlencode, urlsplit

from fastapi_workbench.mount import is_local_path, prefix_local_path

from app.config import Settings
from app.infrastructure.http_mount import external_base_parts


def public_url(
    settings: Settings,
    path: str,
    *,
    query: Mapping[str, object] | Sequence[tuple[str, object]] | None = None,
    fragment: str | None = None,
) -> str:
    """Build a validated URL beneath the configured external deployment base."""

    origin, mount = external_base_parts(settings.public_base_url.strip())
    parsed = urlsplit(path)
    if not is_local_path(path) or parsed.query or parsed.fragment:
        raise ValueError("Expected an application-local path")
    url = origin + prefix_local_path(path, mount)
    if query:
        items = query.items() if isinstance(query, Mapping) else query
        if any(value is None for _, value in items):
            raise ValueError("External link query values must be specified")
        url += "?" + urlencode(query, doseq=True)
    if fragment is not None:
        if any(ord(char) < 32 for char in fragment):
            raise ValueError("Invalid external link fragment")
        url += "#" + quote(fragment, safe="")
    return url
