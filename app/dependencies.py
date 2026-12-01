from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from hmac import compare_digest
from typing import Annotated

from fastapi import Depends, Form, Header, HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings  # noqa: F401
from app.database import get_db
from app.dev_trace import dev_trace
from app.models import RefreshSession, Role, User, UserStatus, utcnow
from app.security.cookies import (
    ACCESS_COOKIE,
    REFRESH_COOKIE,
    SESSION_CSRF_COOKIE,
    delete_application_cookie,
    request_cookie_values,
    set_application_cookie,
)
from app.security.csrf import assert_csrf
from app.security.tokens import AccessTokenError, decode_access_token, hash_token
from app.services.auth import SessionTokens, TokenFlowError, rotate_session
from app.services.auth_common import ADMINISTRATOR_ROLE, RefreshOverlapRetry

DbSession = Annotated[Session, Depends(get_db)]


def request_settings(request: Request) -> Settings:
    """Return the settings captured by the request's execution runtime."""

    captured = getattr(request.state, "settings", None)
    if captured is None:
        state = getattr(request.app, "state", None)
        if getattr(state, "runtime_lifecycle", None) == "fixture":
            captured = getattr(state, "settings", None)
    if captured is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE)
    return captured


SettingsDep = Annotated[Settings, Depends(request_settings)]


@dataclass
class AuthContext:
    user: User
    session: RefreshSession
    security_version: int
    via_bearer: bool = False


@dataclass(frozen=True)
class SessionCookieProof:
    """Values needed to issue a session CSRF cookie after the DB session closes."""

    csrf_token: str
    absolute_expires_at: datetime


def _session_cookie_proof(session: RefreshSession) -> SessionCookieProof:
    return SessionCookieProof(
        csrf_token=session.csrf_token,
        absolute_expires_at=session.absolute_expires_at,
    )


def _bearer_token(request: Request) -> str | None:
    authorization = request.headers.get("authorization", "")
    scheme, _, token = authorization.partition(" ")
    if scheme.casefold() == "bearer" and token:
        return token
    return None


def get_optional_auth(
    request: Request,
    db: DbSession,
    settings: SettingsDep,
) -> AuthContext | None:
    bearer = _bearer_token(request)
    access_cookie_values = request_cookie_values(request, ACCESS_COOKIE)
    refresh_values = request_cookie_values(request, REFRESH_COOKIE)
    access_tokens = [bearer] if bearer else access_cookie_values
    dev_trace(
        "auth.resolve.start",
        bearer=bool(bearer),
        access_cookie_count=len(access_cookie_values),
        refresh_cookie_count=len(refresh_values),
    )
    for index, access_token in enumerate(access_tokens):
        if not access_token:
            continue
        try:
            payload = decode_access_token(access_token, settings)
            user = db.get(User, payload["sub"])
            session = db.get(RefreshSession, payload["sid"])
            if (
                user
                and session
                and session.user_id == user.id
                and user.is_active
                and user.security_version == payload.get("sv")
                and not session.revoked_at
                and session.idle_expires_at > utcnow()
                and session.absolute_expires_at > utcnow()
            ):
                if not bearer:
                    request.state.session_csrf_proof = _session_cookie_proof(session)
                dev_trace(
                    "auth.access.accepted",
                    source="bearer" if bearer else "cookie",
                    candidate_index=index,
                    candidate_count=len(access_tokens),
                )
                request.state.audit_user_id = user.id
                return AuthContext(
                    user=user,
                    session=session,
                    security_version=user.security_version,
                    via_bearer=bool(bearer),
                )
        except AccessTokenError:
            continue
    if bearer:
        dev_trace("auth.anonymous", reason="invalid_bearer")
        return None
    if not refresh_values:
        dev_trace(
            "auth.anonymous",
            reason="no_session_cookies" if not access_tokens else "invalid_access_no_refresh",
        )
        return None
    now = utcnow()
    selected_refresh_index = 0
    for index, value in enumerate(refresh_values):
        active_session_id = db.scalar(
            select(RefreshSession.id).where(
                RefreshSession.refresh_token_hash == hash_token(value, settings.session_pepper),
                RefreshSession.revoked_at.is_(None),
                RefreshSession.idle_expires_at > now,
                RefreshSession.absolute_expires_at > now,
            )
        )
        if active_session_id:
            selected_refresh_index = index
            break
    raw_refresh = refresh_values[selected_refresh_index]
    try:
        rotated = rotate_session(db, settings, raw_refresh, request)
    except RefreshOverlapRetry:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Session refresh is still being applied. Please retry this request.",
            headers={"Retry-After": "1"},
        ) from None
    except TokenFlowError:
        dev_trace(
            "auth.anonymous",
            reason="invalid_refresh",
            refresh_cookie_count=len(refresh_values),
        )
        return None
    request.state.rotated_tokens = rotated
    request.state.session_csrf_proof = _session_cookie_proof(rotated.session)
    dev_trace(
        "auth.refresh.accepted",
        candidate_index=selected_refresh_index,
        candidate_count=len(refresh_values),
    )
    request.state.audit_user_id = rotated.session.user.id
    return AuthContext(
        user=rotated.session.user,
        session=rotated.session,
        security_version=rotated.security_version,
    )


OptionalAuth = Annotated[AuthContext | None, Depends(get_optional_auth)]


def _authentication_required() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Authentication required",
        headers={"WWW-Authenticate": "Bearer"},
    )


def require_auth(context: OptionalAuth) -> AuthContext:
    if context is None:
        raise _authentication_required()
    return context


Auth = Annotated[AuthContext, Depends(require_auth)]


def require_admin(context: Auth, db: DbSession) -> AuthContext:
    # Read the role and session together. A promotion must not elevate a request
    # whose old session was accepted just before the role was granted.
    now = utcnow()
    is_administrator = db.scalar(
        select(User.roles.any(Role.name == ADMINISTRATOR_ROLE))
        .select_from(User)
        .join(RefreshSession, RefreshSession.user_id == User.id)
        .where(
            User.id == context.user.id,
            User.status == UserStatus.ACTIVE.value,
            User.security_version == context.security_version,
            RefreshSession.id == context.session.id,
            RefreshSession.revoked_at.is_(None),
            RefreshSession.idle_expires_at > now,
            RefreshSession.absolute_expires_at > now,
        )
    )
    if is_administrator is None:
        raise _authentication_required()
    if not is_administrator:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Administrator required")
    return context


AdminAuth = Annotated[AuthContext, Depends(require_admin)]


def enforce_session_csrf(
    auth: Auth,
    csrf_token: Annotated[str, Form(max_length=256)] = "",
    x_csrf_token: Annotated[str | None, Header()] = None,
) -> None:
    """Validate session CSRF from ``X-CSRF-Token`` or form ``csrf_token``."""
    submitted = (x_csrf_token or "").strip() or csrf_token
    try:
        assert_csrf(submitted, auth.session.csrf_token)
    except HTTPException:
        dev_trace(
            "csrf.session.rejected",
            submitted=bool(submitted),
            source="header" if (x_csrf_token or "").strip() else "form",
        )
        raise
    dev_trace(
        "csrf.session.accepted",
        source="header" if (x_csrf_token or "").strip() else "form",
    )


RequireCsrf = Annotated[None, Depends(enforce_session_csrf)]


def set_auth_cookies(
    response: Response, tokens: SessionTokens, settings: Settings, request: Request
) -> None:
    proof = getattr(request.state, "session_csrf_proof", None) or _session_cookie_proof(
        tokens.session
    )
    path = "/" if settings.cookie_path == "auto" else settings.cookie_path
    common = {
        "secure": settings.cookie_secure,
        "httponly": True,
        "samesite": "lax",
        "path": path,
    }
    if path not in {None, "/"}:
        legacy = {**common, "path": "/"}
        response.delete_cookie(ACCESS_COOKIE, **legacy)
        response.delete_cookie(REFRESH_COOKIE, **legacy)
        response.delete_cookie(SESSION_CSRF_COOKIE, **legacy)
    set_application_cookie(
        response,
        request,
        settings,
        ACCESS_COOKIE,
        tokens.access_token,
        max_age=tokens.access_expires_in,
    )
    refresh_remaining = int((proof.absolute_expires_at - utcnow()).total_seconds())
    set_application_cookie(
        response,
        request,
        settings,
        REFRESH_COOKIE,
        tokens.refresh_token,
        max_age=max(0, refresh_remaining),
    )
    set_session_csrf_cookie(response, request, settings, proof)
    dev_trace(
        "auth.cookies.issued",
        cookie_path=path,
        secure=settings.cookie_secure,
        samesite="lax",
        legacy_root_cleanup=path not in {None, "/"},
    )


def set_session_csrf_cookie(
    response: Response, request: Request, settings: Settings, proof: SessionCookieProof
) -> None:
    supplied = request_cookie_values(request, SESSION_CSRF_COOKIE)
    if any(compare_digest(value, proof.csrf_token) for value in supplied):
        return
    csrf_remaining = int((proof.absolute_expires_at - utcnow()).total_seconds())
    set_application_cookie(
        response,
        request,
        settings,
        SESSION_CSRF_COOKIE,
        proof.csrf_token,
        max_age=max(0, csrf_remaining),
        httponly=True,
    )


def clear_auth_cookies(response: Response, settings: Settings, request: Request) -> None:
    request.state.auth_cookies_cleared = True
    path = "/" if settings.cookie_path == "auto" else settings.cookie_path
    common = {
        "path": path,
        "secure": settings.cookie_secure,
        "httponly": True,
        "samesite": "lax",
    }
    delete_application_cookie(response, request, settings, ACCESS_COOKIE)
    delete_application_cookie(response, request, settings, REFRESH_COOKIE)
    delete_application_cookie(response, request, settings, SESSION_CSRF_COOKIE)
    if path not in {None, "/"}:
        legacy = {**common, "path": "/"}
        response.delete_cookie(ACCESS_COOKIE, **legacy)
        response.delete_cookie(REFRESH_COOKIE, **legacy)
        response.delete_cookie(SESSION_CSRF_COOKIE, **legacy)
    dev_trace(
        "auth.cookies.cleared",
        cookie_path=path,
        legacy_root_cleanup=path not in {None, "/"},
    )
