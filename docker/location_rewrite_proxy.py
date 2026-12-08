#!/usr/bin/env python3
"""ASGI reverse proxy that reproduces Workbench's Location rewrite bug.

Path-absolute Locations (``/s/…/login``) get prefixed with ``/proxy/<port>``, which is
what SOCOM Workbench did to Data Mover redirects. Scheme-absolute Locations
(``https://…/s/…/login``) pass through unchanged.
"""

from __future__ import annotations

import os
from urllib.parse import urlsplit, urlunsplit

import httpx2
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

UPSTREAM = os.environ.get("REWRITE_UPSTREAM", "http://app:8000").rstrip("/")
PROXY_PREFIX = os.environ.get("REWRITE_PROXY_PREFIX", "/proxy/8000").rstrip("/")
LISTEN_HOST = os.environ.get("REWRITE_HOST", "0.0.0.0")
LISTEN_PORT = int(os.environ.get("REWRITE_PORT", "8788"))


def _upstream_parts():
    parsed = urlsplit(UPSTREAM)
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("REWRITE_UPSTREAM must have a valid port") from exc
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or "\\" in UPSTREAM
        or any(character.isspace() for character in UPSTREAM)
    ):
        raise ValueError("REWRITE_UPSTREAM must be an absolute HTTP(S) URL without credentials")
    return parsed


_UPSTREAM = _upstream_parts()


def _rewrite_location(value: str) -> str:
    candidate = value.strip()
    if not candidate:
        return candidate
    parsed = urlsplit(candidate)
    if parsed.scheme and parsed.netloc:
        # Scheme-absolute — Workbench leaves these alone.
        return candidate
    if candidate.startswith(PROXY_PREFIX):
        return candidate
    if candidate.startswith("/"):
        return f"{PROXY_PREFIX}{candidate}"
    return candidate


async def proxy(
    request: Request,
) -> Response:  # skylos: ignore[SKY-D216] The upstream origin is fixed by validated deployment configuration; request input can only set its relative path and query.
    request_path = request.url.path
    if request_path == PROXY_PREFIX or request_path.startswith(PROXY_PREFIX + "/"):
        request_path = request_path.removeprefix(PROXY_PREFIX) or "/"
    parsed_path = urlsplit(request_path)
    if not request_path.startswith("/") or parsed_path.scheme or parsed_path.netloc:
        raise ValueError("The proxy request path must be origin-relative.")
    target = urlunsplit(
        (
            _UPSTREAM.scheme,
            _UPSTREAM.netloc,
            f"{_UPSTREAM.path.rstrip('/')}/{request_path.lstrip('/')}",
            request.url.query,
            "",
        )
    )
    parsed_target = urlsplit(target)
    if (parsed_target.scheme, parsed_target.netloc) != (_UPSTREAM.scheme, _UPSTREAM.netloc):
        raise ValueError("The proxy request cannot change the configured upstream origin.")

    headers = {
        key: value
        for key, value in request.headers.items()
        if key.casefold() not in {"host", "content-length"}
    }
    body = await request.body()

    async with httpx2.AsyncClient(follow_redirects=False, timeout=30.0) as client:
        upstream = await client.request(  # skylos: ignore[SKY-D216] Only the configured and origin-checked upstream receives this relative request path.
            request.method,
            target,
            headers=headers,
            content=body,
        )

    response_headers = []
    for key, value in upstream.headers.multi_items():
        lowered = key.casefold()
        if lowered in {"content-length", "transfer-encoding", "connection"}:
            continue
        if lowered == "location":
            value = _rewrite_location(value)
        response_headers.append((key, value))

    response = Response(
        content=upstream.content,
        status_code=upstream.status_code,
        media_type=upstream.headers.get("content-type"),
    )
    # Preserve every Set-Cookie; dict(headers) would collapse duplicates and drop
    # access/refresh tokens after login.
    for key, value in response_headers:
        if key.casefold() == "set-cookie":
            response.headers.append("set-cookie", value)
        else:
            response.headers[key] = value
    return response


app = Starlette(
    routes=[
        Route(
            "/{path:path}",
            endpoint=proxy,
            methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
        ),
        Route(
            "/",
            endpoint=proxy,
            methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
        ),
    ]
)


def main() -> None:
    uvicorn.run(app, host=LISTEN_HOST, port=LISTEN_PORT, log_level="info")


if __name__ == "__main__":
    main()
