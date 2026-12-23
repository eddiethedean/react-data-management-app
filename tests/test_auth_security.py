"""Auth, CSRF, logout, password recovery, and rate-limit coverage for the browser API."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from urllib.parse import urljoin

import pytest
from sqlalchemy import select

from app import dependencies as auth_dependencies
from app.config import get_settings
from app.database import SessionLocal
from app.models import (
    AuditEvent,
    RateLimitBucket,
    RefreshSession,
    RefreshTokenHistory,
    User,
    utcnow,
)
from app.security.cookies import ACCESS_COOKIE, SESSION_CSRF_COOKIE
from app.security.tokens import hash_token
from app.services.user_roles import PromotionResult, promote_user
from tests.helpers import (
    ADMIN_EMAIL,
    ADMIN_PASSWORD,
    API,
    NEW_PASSWORD,
    USER_PASSWORD,
    latest_email_token,
    preauth_post,
    preauth_proof,
    web_login,
)


@pytest.mark.parametrize(
    "access_app", ["sqlite", pytest.param("postgres", marks=pytest.mark.postgres)], indirect=True
)
def test_login_rejects_missing_csrf_and_bad_credentials(client) -> None:
    missing = client.post(
        f"{API}/auth/login",
        json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD, "next": "/profile"},
    )
    assert missing.status_code == 403

    preauth = preauth_proof(client)
    wrong = client.post(
        f"{API}/auth/login",
        json={
            "email": ADMIN_EMAIL,
            "password": "definitely-wrong",
            "next": "/profile",
            "csrf_token": preauth,
        },
    )
    assert wrong.status_code == 401
    assert "Unable to sign in" in wrong.text


def test_login_accepts_mount_cookie_when_stale_root_duplicate_follows(client) -> None:
    preauth = preauth_proof(client)
    client.cookies.clear()
    signed_in = client.post(
        f"{API}/auth/login",
        json={
            "email": ADMIN_EMAIL,
            "password": ADMIN_PASSWORD,
            "next": "/profile",
            "csrf_token": preauth,
        },
        headers={
            "Cookie": (
                f"access_registry_login_csrf={preauth}; access_registry_login_csrf=stale-root-value"
            )
        },
    )
    assert signed_in.status_code == 200


def test_auth_accepts_mount_cookie_when_stale_root_duplicate_follows(client) -> None:
    web_login(client)
    access = client.cookies.get("access_registry_access")
    assert access
    client.cookies.clear()
    profile = client.get(
        f"{API}/account",
        headers={
            "Cookie": (f"access_registry_access={access}; access_registry_access=stale-root-value")
        },
    )
    assert profile.status_code == 200


def test_refresh_accepts_mount_cookie_when_stale_root_duplicate_follows(client) -> None:
    web_login(client)
    refresh = client.cookies.get("access_registry_refresh")
    assert refresh
    client.cookies.clear()
    profile = client.get(
        f"{API}/account",
        headers={
            "Cookie": (
                "access_registry_access=expired-or-stale; "
                f"access_registry_refresh={refresh}; "
                "access_registry_refresh=stale-root-value"
            )
        },
    )
    assert profile.status_code == 200
    assert "access_registry_refresh" in profile.headers["set-cookie"]


def test_overlapping_refreshes_return_same_successor_without_revoking_session(client) -> None:
    web_login(client)
    original = client.cookies.get("access_registry_refresh")
    csrf_proof = client.cookies.get(SESSION_CSRF_COOKIE)
    assert original
    assert csrf_proof
    client.cookies.clear()
    stale_cookies = {
        "Cookie": (
            f"access_registry_access=expired; access_registry_refresh={original}; "
            f"{SESSION_CSRF_COOKIE}={csrf_proof}"
        )
    }

    first = client.get(f"{API}/account", headers=stale_cookies)
    client.cookies.clear()
    second = client.get(f"{API}/account", headers=stale_cookies)

    assert first.status_code == second.status_code == 200
    replacement = first.cookies.get("access_registry_refresh")
    assert replacement and replacement != original
    assert second.cookies.get("access_registry_refresh") == replacement
    with SessionLocal() as db:
        session = db.scalar(select(RefreshSession))
        assert session and session.revoked_at is None
        assert session.refresh_token_hash == hash_token(replacement, get_settings().session_pepper)
        assert len(db.scalars(select(RefreshTokenHistory)).all()) == 1
        assert db.scalar(
            select(AuditEvent).where(AuditEvent.event_type == "auth.session.refresh_duplicate")
        )
        assert not db.scalar(
            select(AuditEvent).where(AuditEvent.event_type == "auth.session.refresh_reuse")
        )


def test_overlapping_refresh_without_proof_retries_without_revoking_session(client) -> None:
    web_login(client)
    original = client.cookies.get("access_registry_refresh")
    csrf_proof = client.cookies.get(SESSION_CSRF_COOKIE)
    assert original and csrf_proof
    client.cookies.clear()

    first = client.get(
        f"{API}/account",
        headers={
            "Cookie": (
                f"access_registry_access=expired; access_registry_refresh={original}; "
                f"{SESSION_CSRF_COOKIE}={csrf_proof}"
            )
        },
    )
    replacement = first.cookies.get("access_registry_refresh")
    assert first.status_code == 200 and replacement

    client.cookies.clear()
    denied = client.get(
        f"{API}/account",
        headers={"Cookie": f"access_registry_access=expired; access_registry_refresh={original}"},
    )

    assert denied.status_code == 409
    assert denied.headers["retry-after"] == "1"
    with SessionLocal() as db:
        session = db.scalar(select(RefreshSession))
        event = db.scalar(
            select(AuditEvent).where(
                AuditEvent.event_type == "auth.session.refresh_duplicate_denied"
            )
        )
        assert session and session.revoked_at is None
        assert session.refresh_token_hash == hash_token(replacement, get_settings().session_pepper)
        assert event and event.outcome == "denied"
        assert event.actor_user_id == event.target_user_id == session.user_id
        assert json.loads(event.detail)["user_id"] == session.user_id


def test_old_refresh_reuse_after_overlap_window_revokes_session(client) -> None:
    web_login(client)
    original = client.cookies.get("access_registry_refresh")
    assert original
    client.cookies.clear()
    stale_cookies = {
        "Cookie": f"access_registry_access=expired; access_registry_refresh={original}"
    }
    assert client.get(f"{API}/account", headers=stale_cookies).status_code == 200
    with SessionLocal() as db:
        history = db.scalar(select(RefreshTokenHistory))
        assert history
        history.consumed_at = utcnow() - timedelta(minutes=1)
        db.commit()

    client.cookies.clear()
    denied = client.get(f"{API}/account", headers=stale_cookies)
    assert denied.status_code == 401
    with SessionLocal() as db:
        session = db.scalar(select(RefreshSession))
        assert session and session.revoked_at is not None
        assert db.scalar(
            select(AuditEvent).where(AuditEvent.event_type == "auth.session.refresh_reuse")
        )


def test_old_refresh_reuse_after_next_rotation_revokes_session(client) -> None:
    web_login(client)
    original = client.cookies.get("access_registry_refresh")
    assert original
    client.cookies.clear()
    first = client.get(
        f"{API}/account",
        headers={"Cookie": f"access_registry_access=expired; access_registry_refresh={original}"},
    )
    successor = first.cookies.get("access_registry_refresh")
    assert first.status_code == 200 and successor
    client.cookies.clear()
    second = client.get(
        f"{API}/account",
        headers={"Cookie": f"access_registry_access=expired; access_registry_refresh={successor}"},
    )
    assert second.status_code == 200

    client.cookies.clear()
    denied = client.get(
        f"{API}/account",
        headers={"Cookie": f"access_registry_access=expired; access_registry_refresh={original}"},
    )
    assert denied.status_code == 401
    with SessionLocal() as db:
        session = db.scalar(select(RefreshSession))
        assert session and session.revoked_at is not None


def test_login_cookie_diagnostics_never_log_secrets(client, monkeypatch, capsys) -> None:
    monkeypatch.setenv("ACCESS_REGISTRY_DEV_TRACE", "1")
    preauth = preauth_proof(client)
    password = "diagnostic-password-that-must-not-be-logged"
    client.post(
        f"{API}/auth/login",
        json={
            "email": ADMIN_EMAIL,
            "password": password,
            "next": "/profile",
            "csrf_token": preauth,
        },
    )
    output = capsys.readouterr().out
    assert "csrf.preauth.cookie.issued" in output
    assert "csrf.preauth.accepted" in output
    assert preauth not in output
    assert password not in output


@pytest.mark.parametrize(
    ("next_path", "expected"),
    [
        (
            "/pipeline?notice=saved&pipeline_id=route-123",
            "/pipeline?notice=saved&pipeline_id=route-123",
        ),
        ("//evil.example/phish", "/pipeline"),
    ],
)
def test_login_redirect_accepts_only_local_paths(client, next_path, expected) -> None:
    preauth = preauth_proof(client)
    response = client.post(
        f"{API}/auth/login",
        json={
            "email": ADMIN_EMAIL,
            "password": ADMIN_PASSWORD,
            "next": next_path,
            "csrf_token": preauth,
        },
    )

    assert response.status_code == 200
    assert response.json()["next"] == expected


def test_stale_reset_session_cannot_complete_after_password_change(access_app) -> None:
    import pytest

    from app.config import get_settings
    from app.database import SessionLocal
    from app.models import User
    from app.services.accounts import change_password
    from app.services.auth_common import TokenFlowError
    from app.services.password_reset import (
        complete_password_reset,
        get_valid_password_reset,
        request_password_reset,
    )

    settings = get_settings()
    with SessionLocal() as db:
        request_password_reset(db, settings, ADMIN_EMAIL)
    reset_token = latest_email_token(ADMIN_EMAIL, subject_like="%password%")

    with SessionLocal() as stale_db:
        stale_reset = get_valid_password_reset(stale_db, settings, reset_token)
        stale_db.commit()

        with SessionLocal() as db:
            user = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
            assert user is not None
            change_password(
                db,
                settings,
                user=user,
                current_password=ADMIN_PASSWORD,
                new_password=NEW_PASSWORD,
            )

        with pytest.raises(TokenFlowError, match="invalid or expired"):
            complete_password_reset(
                stale_db,
                settings,
                raw_token=reset_token,
                password="Cedar-Maple-94!Blue",
            )
        assert stale_reset.used_at is not None


@pytest.mark.parametrize("email", ["missing@example.gov", ADMIN_EMAIL])
def test_login_rate_limit_json(client, request_settings_override, monkeypatch, email) -> None:
    monkeypatch.setattr("app.services.rate_limit.utcnow", lambda: datetime(2026, 9, 23, 12, 0, 15))
    settings = get_settings().model_copy(
        update={"rate_limit_login_per_source": 1, "rate_limit_login_per_account": 1}
    )
    request_settings_override(settings)
    data = {"email": email, "password": "wrong-password-value!!", "next": "/profile"}
    rejected = preauth_post(client, "/login", data)
    assert rejected.status_code == 401
    limited = preauth_post(client, "/login", data, headers={"Accept": "text/html"})
    assert limited.status_code == 429
    assert int(limited.headers["retry-after"]) > 0
    with SessionLocal() as db:
        assert db.scalars(select(RateLimitBucket)).first() is not None
        assert (
            db.scalar(select(AuditEvent).where(AuditEvent.event_type == "security.rate_limited"))
            is not None
        )


def test_registration_and_reset_rate_limits(client, request_settings_override, monkeypatch) -> None:
    monkeypatch.setattr("app.services.rate_limit.utcnow", lambda: datetime(2026, 9, 23, 12, 0, 15))
    settings = get_settings()
    original_reg_source = settings.rate_limit_registration_per_source
    original_reg_account = settings.rate_limit_registration_per_account
    original_reset_source = settings.rate_limit_reset_per_source
    original_reset_account = settings.rate_limit_reset_per_account
    settings.rate_limit_registration_per_source = 1
    settings.rate_limit_registration_per_account = 1
    settings.rate_limit_reset_per_source = 1
    settings.rate_limit_reset_per_account = 1
    request_settings_override(settings)
    try:
        first = preauth_post(
            client, "/register", {"email": "rate.reg@example.gov", "full_name": "Rate Reg"}
        )
        limited = preauth_post(
            client, "/register", {"email": "rate.reg@example.gov", "full_name": "Rate Reg"}
        )
        assert first.status_code == 202
        assert limited.status_code == 429

        reset_first = preauth_post(client, "/password/forgot", {"email": "rate.reset@example.gov"})
        reset_limited = preauth_post(
            client, "/password/forgot", {"email": "rate.reset@example.gov"}
        )
        assert reset_first.status_code == 200
        assert reset_limited.status_code == 429
    finally:
        settings.rate_limit_registration_per_source = original_reg_source
        settings.rate_limit_registration_per_account = original_reg_account
        settings.rate_limit_reset_per_source = original_reset_source
        settings.rate_limit_reset_per_account = original_reset_account


def test_login_lockout_is_generic_audited_and_blocks_correct_password(client) -> None:
    for _attempt in range(5):
        preauth = preauth_proof(client)
        rejected = client.post(
            f"{API}/auth/login",
            json={
                "email": ADMIN_EMAIL,
                "password": "definitely-wrong",
                "next": "/profile",
                "csrf_token": preauth,
            },
        )
        assert rejected.status_code == 401
        assert "Unable to sign in" in rejected.text
        assert "temporarily locked" not in rejected.text

    preauth = preauth_proof(client)
    locked = client.post(
        f"{API}/auth/login",
        json={
            "email": ADMIN_EMAIL,
            "password": ADMIN_PASSWORD,
            "next": "/profile",
            "csrf_token": preauth,
        },
    )
    assert locked.status_code == 401
    assert "Unable to sign in" in locked.text
    assert "temporarily locked" not in locked.text

    preauth = preauth_proof(client)
    unknown = client.post(
        f"{API}/auth/login",
        json={
            "email": "unknown@example.gov",
            "password": "definitely-wrong",
            "next": "/profile",
            "csrf_token": preauth,
        },
    )
    assert unknown.status_code == 401
    assert "Unable to sign in" in unknown.text

    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert user is not None
        assert user.failed_login_attempts == 5
        assert user.locked_until is not None
        outcomes = db.scalars(
            select(AuditEvent.outcome)
            .where(AuditEvent.event_type == "auth.login")
            .order_by(AuditEvent.occurred_at)
        ).all()
        assert outcomes == ["failure"] * 4 + ["locked", "locked"]


def test_old_request_cannot_gain_admin_access_between_authentication_and_role_check(
    client, make_user, monkeypatch
) -> None:
    target = make_user("promotion.auth.boundary@example.gov")
    web_login(client, target.email, USER_PASSWORD)
    access = client.cookies[ACCESS_COOKIE]
    with SessionLocal() as db:
        actor_id = db.scalar(select(User.id).where(User.email == ADMIN_EMAIL))
    assert actor_id is not None

    promoted = False

    def promote_after_credential_acceptance(event: str, **_fields):
        nonlocal promoted
        if event != "auth.access.accepted":
            return
        with SessionLocal() as writer:
            assert (
                promote_user(
                    writer,
                    actor_id=actor_id,
                    target_id=target.id,
                    authentication_mode="local_password",
                )
                is PromotionResult.PROMOTED
            )
        promoted = True

    monkeypatch.setattr(auth_dependencies, "dev_trace", promote_after_credential_acceptance)
    delayed = client.get(f"{API}/admin/audit", headers={"Authorization": f"Bearer {access}"})
    assert promoted
    assert delayed.status_code == 401


def test_workbench_redirects_are_relative_for_both_entry_points() -> None:
    from starlette.requests import Request

    from app.infrastructure.http_mount import redirect_path

    login = Request(
        {
            "type": "http",
            "path": "/login",
            "root_path": "/s/session/p/port",
            "headers": [],
        }
    )
    assert redirect_path(login, "/profile") == "profile"

    admin = Request(
        {
            "type": "http",
            "path": "/admin/users",
            "root_path": "/s/session/p/port",
            "headers": [],
        }
    )
    assert redirect_path(admin, "/admin/users?notice=queued") == "users?notice=queued"

    pipeline_save = Request(
        {
            "type": "http",
            "path": "/pipeline/save",
            "root_path": "/s/session/p/port",
            "headers": [],
        }
    )
    saved_location = redirect_path(
        pipeline_save,
        "/pipeline?notice=saved&pipeline_id=route-123",
    )
    assert saved_location == "../pipeline?notice=saved&pipeline_id=route-123"
    assert urljoin(
        "https://workbench.example/s/session/p/port/pipeline/save",
        saved_location,
    ) == ("https://workbench.example/s/session/p/port/pipeline?notice=saved&pipeline_id=route-123")

    nested_action = Request(
        {
            "type": "http",
            "path": "/security/secrets/mss",
            "root_path": "/s/session/p/port",
            "headers": [],
        }
    )
    secret_location = redirect_path(nested_action, "/security?notice=secret-saved")
    assert secret_location == "../../security?notice=secret-saved"
    assert (
        urljoin(
            "https://workbench.example/s/session/p/port/security/secrets/mss",
            secret_location,
        )
        == "https://workbench.example/s/session/p/port/security?notice=secret-saved"
    )


def test_non_ascii_csrf_rejected_without_changing_session(client) -> None:
    preauth_proof(client)
    response = client.post(
        f"{API}/auth/login",
        json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD, "csrf_token": "é"},
    )
    assert response.status_code == 403
    assert client.get(f"{API}/session").json()["authenticated"] is False
    web_login(client)
    response = client.post(f"{API}/auth/logout", headers=[(b"X-CSRF-Token", "é".encode())])
    assert response.status_code == 403
    assert client.get(f"{API}/account").json()["user"]["email"] == ADMIN_EMAIL


@pytest.mark.parametrize(
    ("matches", "status", "detail"),
    [
        (False, 422, "Passwords do not match."),
        (True, 400, "This reset link is invalid or expired."),
    ],
)
def test_password_reset_errors_do_not_echo_secrets(client, matches, status, detail) -> None:
    response = preauth_post(
        client,
        "/password/reset",
        {
            "token": "invalid-reset-marker",
            "password": NEW_PASSWORD,
            "password_confirm": NEW_PASSWORD if matches else ADMIN_PASSWORD,
        },
    )
    assert response.status_code == status
    assert response.json()["detail"] == detail
    assert "invalid-reset-marker" not in response.text
    assert NEW_PASSWORD not in response.text
