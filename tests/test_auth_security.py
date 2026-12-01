"""Auth, CSRF, logout, password recovery, and rate-limit coverage for Hedron UI."""

from __future__ import annotations

import json
from contextlib import closing
from datetime import datetime, timedelta
from urllib.parse import urljoin

import pytest
from fastapi.testclient import TestClient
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
from app.security.cookies import ACCESS_COOKIE, REFRESH_COOKIE, SESSION_CSRF_COOKIE
from app.security.tokens import hash_token
from app.services.user_roles import PromotionResult, promote_user
from tests.helpers import (
    ADMIN_EMAIL,
    ADMIN_PASSWORD,
    NEW_PASSWORD,
    USER_PASSWORD,
    csrf_from,
    latest_email_token,
    login_csrf_from,
    preauth_post,
    web_login,
)


def test_ready_endpoint(client) -> None:
    response = client.get("/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready"}


@pytest.mark.parametrize(
    "access_app", ["sqlite", pytest.param("postgres", marks=pytest.mark.postgres)], indirect=True
)
def test_login_rejects_missing_csrf_and_bad_credentials(client) -> None:
    missing = client.post(
        "/login",
        data={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD, "next": "/profile"},
    )
    assert missing.status_code == 403

    preauth = login_csrf_from(client.get("/login").text)
    wrong = client.post(
        "/login",
        data={
            "email": ADMIN_EMAIL,
            "password": "definitely-wrong",
            "next": "/profile",
            "preauth_csrf_token": preauth,
        },
    )
    assert wrong.status_code == 400
    assert "Unable to sign in" in wrong.text


def test_login_accepts_mount_cookie_when_stale_root_duplicate_follows(client) -> None:
    page = client.get("/login")
    preauth = login_csrf_from(page.text)
    client.cookies.clear()
    signed_in = client.post(
        "/login",
        data={
            "email": ADMIN_EMAIL,
            "password": ADMIN_PASSWORD,
            "next": "/profile",
            "preauth_csrf_token": preauth,
        },
        headers={
            "Cookie": (
                f"access_registry_login_csrf={preauth}; access_registry_login_csrf=stale-root-value"
            )
        },
    )
    assert signed_in.status_code == 303


def test_auth_accepts_mount_cookie_when_stale_root_duplicate_follows(client) -> None:
    web_login(client)
    access = client.cookies.get("access_registry_access")
    assert access
    client.cookies.clear()
    profile = client.get(
        "/profile",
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
        "/profile",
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

    first = client.get("/profile", headers=stale_cookies)
    client.cookies.clear()
    second = client.get("/profile", headers=stale_cookies)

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
        "/profile",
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
        "/profile",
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
    assert client.get("/profile", headers=stale_cookies).status_code == 200
    with SessionLocal() as db:
        history = db.scalar(select(RefreshTokenHistory))
        assert history
        history.consumed_at = utcnow() - timedelta(minutes=1)
        db.commit()

    client.cookies.clear()
    denied = client.get("/profile", headers=stale_cookies)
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
        "/profile",
        headers={"Cookie": f"access_registry_access=expired; access_registry_refresh={original}"},
    )
    successor = first.cookies.get("access_registry_refresh")
    assert first.status_code == 200 and successor
    client.cookies.clear()
    second = client.get(
        "/profile",
        headers={"Cookie": f"access_registry_access=expired; access_registry_refresh={successor}"},
    )
    assert second.status_code == 200

    client.cookies.clear()
    denied = client.get(
        "/profile",
        headers={"Cookie": f"access_registry_access=expired; access_registry_refresh={original}"},
    )
    assert denied.status_code == 401
    with SessionLocal() as db:
        session = db.scalar(select(RefreshSession))
        assert session and session.revoked_at is not None


def test_login_cookie_diagnostics_never_log_secrets(client, monkeypatch, capsys) -> None:
    monkeypatch.setenv("ACCESS_REGISTRY_DEV_TRACE", "1")
    page = client.get("/login")
    preauth = login_csrf_from(page.text)
    password = "diagnostic-password-that-must-not-be-logged"
    client.post(
        "/login",
        data={
            "email": ADMIN_EMAIL,
            "password": password,
            "next": "/profile",
            "preauth_csrf_token": preauth,
        },
    )
    output = capsys.readouterr().out
    assert "csrf.preauth.cookie.issued" in output
    assert "csrf.preauth.accepted" in output
    assert "auth.password.rejected" in output
    assert preauth not in output
    assert password not in output


def test_authenticated_home_and_login_redirect(client) -> None:
    web_login(client)
    home = client.get("/")
    assert home.status_code == 303
    assert "/pipeline" in home.headers["location"]
    login_page = client.get("/login?next=/security")
    assert login_page.status_code == 303
    assert "/security" in login_page.headers["location"]


def test_login_redirect_preserves_local_query_parameters(client) -> None:
    next_path = "/pipeline?notice=saved&pipeline_id=route-123"
    preauth = login_csrf_from(client.get(f"/login?next={next_path}").text)
    response = client.post(
        "/login",
        data={
            "email": ADMIN_EMAIL,
            "password": ADMIN_PASSWORD,
            "next": next_path,
            "preauth_csrf_token": preauth,
        },
    )

    assert response.status_code == 303
    assert response.headers["location"] == next_path


def test_logout_clears_session(client) -> None:
    web_login(client)
    profile = client.get("/profile")
    assert profile.status_code == 200
    csrf = csrf_from(profile.text)
    logged_out = client.post("/logout", data={"csrf_token": csrf})
    assert logged_out.status_code == 303
    assert "/login" in logged_out.headers["location"]
    blocked = client.get("/profile")
    assert blocked.status_code in {302, 303, 401}
    if blocked.status_code in {302, 303}:
        assert "/login" in blocked.headers["location"]


def test_session_csrf_required_for_profile_mutation(client) -> None:
    web_login(client)
    rejected = client.post(
        "/profile",
        data={
            "full_name": "Forged",
            "organization": "",
            "job_title": "",
            "phone": "",
        },
    )
    assert rejected.status_code == 403


def test_password_recovery_flow(client) -> None:
    unknown = preauth_post(client, "/password/forgot", {"email": "unknown@example.gov"})
    assert unknown.status_code == 200
    assert "reset link was sent" in unknown.text.lower() or "account exists" in unknown.text.lower()

    requested = preauth_post(client, "/password/forgot", {"email": ADMIN_EMAIL})
    assert requested.status_code == 200
    token = latest_email_token(ADMIN_EMAIL, subject_like="%password%")
    page = client.get(f"/password/reset?token={token}")
    assert page.status_code == 200

    mismatch = client.post(
        "/password/reset",
        data={
            "token": token,
            "password": NEW_PASSWORD,
            "password_confirm": "different-password",
        },
    )
    assert mismatch.status_code == 400
    assert 'name="password"' in mismatch.text
    assert "Passwords do not match" in mismatch.text

    changed = client.post(
        "/password/reset",
        data={
            "token": token,
            "password": NEW_PASSWORD,
            "password_confirm": NEW_PASSWORD,
        },
    )
    assert changed.status_code in {200, 303}
    web_login(client, ADMIN_EMAIL, NEW_PASSWORD)

    # Single-use token
    replay = client.post(
        "/password/reset",
        data={
            "token": token,
            "password": NEW_PASSWORD,
            "password_confirm": NEW_PASSWORD,
        },
    )
    assert replay.status_code == 400
    assert 'name="password"' not in replay.text
    assert "Request a new reset link" in replay.text


def test_password_reset_email_goes_only_to_account_holder(client) -> None:
    from app.models import EmailOutbox
    from app.services.auth import accept_invitation, create_invitation

    settings = get_settings()
    invited_email = "invited.reset@example.gov"
    with SessionLocal() as db:
        admin = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert admin is not None
        invitation, raw_token = create_invitation(
            db,
            settings,
            email=invited_email,
            role_name="user",
            inviter=admin,
        )
        accept_invitation(
            db,
            settings,
            raw_token=raw_token,
            password=USER_PASSWORD,
            full_name="Invited Reset User",
        )

    requested = preauth_post(client, "/password/forgot", {"email": invited_email})
    assert requested.status_code == 200
    with SessionLocal() as db:
        email = db.scalar(
            select(EmailOutbox)
            .where(
                EmailOutbox.recipient == invited_email,
                EmailOutbox.subject.like("Reset your%password"),
            )
            .order_by(EmailOutbox.created_at.desc())
        )
        assert email is not None
        assert "token=" in email.body_text
    token = latest_email_token(invited_email, subject_like="Reset your%password")
    completed = client.post(
        "/password/reset",
        data={"token": token, "password": NEW_PASSWORD, "password_confirm": NEW_PASSWORD},
    )
    assert completed.status_code in {200, 303}
    with SessionLocal() as db:
        reset_emails = list(
            db.scalars(
                select(EmailOutbox).where(
                    EmailOutbox.subject.like("Reset your%password"),
                )
            )
        )
        assert reset_emails
        assert all(message.recipient == invited_email for message in reset_emails)


def test_password_change_signs_out(client) -> None:
    web_login(client)
    account = client.get("/profile")
    assert account.status_code == 200
    csrf = csrf_from(account.text)
    wrong = client.post(
        "/profile/password",
        data={
            "csrf_token": csrf,
            "current_password": "wrong",
            "new_password": NEW_PASSWORD,
            "new_password_confirm": NEW_PASSWORD,
        },
    )
    assert wrong.status_code == 400
    assert "Current password is incorrect" in wrong.text

    changed = client.post(
        "/profile/password",
        data={
            "csrf_token": csrf_from(client.get("/profile").text),
            "current_password": ADMIN_PASSWORD,
            "new_password": NEW_PASSWORD,
            "new_password_confirm": NEW_PASSWORD,
        },
    )
    assert changed.status_code == 303
    assert "password=changed" in changed.headers["location"]
    blocked = client.get("/profile")
    assert blocked.status_code in {302, 303, 401}


def test_password_change_invalidates_previously_issued_reset_link(client) -> None:
    from app.models import PasswordReset

    requested = preauth_post(client, "/password/forgot", {"email": ADMIN_EMAIL})
    assert requested.status_code == 200
    reset_token = latest_email_token(ADMIN_EMAIL, subject_like="%password%")

    web_login(client)
    profile = client.get("/profile")
    changed = client.post(
        "/profile/password",
        data={
            "csrf_token": csrf_from(profile.text),
            "current_password": ADMIN_PASSWORD,
            "new_password": NEW_PASSWORD,
            "new_password_confirm": NEW_PASSWORD,
        },
    )
    assert changed.status_code == 303

    with SessionLocal() as db:
        reset = db.scalar(select(PasswordReset))
        assert reset is not None
        assert reset.used_at is not None

    rejected = client.post(
        "/password/reset",
        data={
            "token": reset_token,
            "password": "Cedar-Maple-94!Blue",
            "password_confirm": "Cedar-Maple-94!Blue",
        },
    )
    assert rejected.status_code == 400
    assert "invalid or expired" in rejected.text.lower()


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


def test_login_rate_limit_html(client, request_settings_override, monkeypatch) -> None:
    monkeypatch.setattr("app.services.rate_limit.utcnow", lambda: datetime(2026, 9, 23, 12, 0, 15))
    settings = get_settings()
    original_source = settings.rate_limit_login_per_source
    original_account = settings.rate_limit_login_per_account
    settings.rate_limit_login_per_source = 1
    settings.rate_limit_login_per_account = 1
    request_settings_override(settings)
    try:
        preauth = login_csrf_from(client.get("/login").text)
        rejected = client.post(
            "/login",
            data={
                "email": "missing@example.gov",
                "password": "wrong",
                "next": "/profile",
                "preauth_csrf_token": preauth,
            },
        )
        assert rejected.status_code == 400
        preauth = login_csrf_from(rejected.text)
        limited = client.post(
            "/login",
            data={
                "email": "missing@example.gov",
                "password": "wrong",
                "next": "/profile",
                "preauth_csrf_token": preauth,
            },
            headers={"Accept": "text/html"},
        )
        assert limited.status_code == 429
        assert limited.headers.get("retry-after")
        with SessionLocal() as db:
            assert db.scalars(select(RateLimitBucket)).first() is not None
            event = db.scalar(
                select(AuditEvent).where(AuditEvent.event_type == "security.rate_limited")
            )
            assert event is not None
    finally:
        settings.rate_limit_login_per_source = original_source
        settings.rate_limit_login_per_account = original_account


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


def test_session_revoke_success(client, make_user, access_app) -> None:
    from fastapi.testclient import TestClient

    from app.dependencies import ACCESS_COOKIE
    from app.security.tokens import decode_access_token

    user = make_user("sessions.user@example.gov")
    web_login(client, user.email, USER_PASSWORD)
    other = TestClient(access_app, follow_redirects=False)
    web_login(other, user.email, USER_PASSWORD)

    current_sid = decode_access_token(client.cookies.get(ACCESS_COOKIE), get_settings())["sid"]
    with SessionLocal() as db:
        remote = db.scalar(
            select(RefreshSession).where(
                RefreshSession.user_id == user.id,
                RefreshSession.id != current_sid,
                RefreshSession.revoked_at.is_(None),
            )
        )
        assert remote is not None
        remote_id = remote.id

    csrf = csrf_from(client.get("/profile").text)
    revoked = client.post(
        f"/profile/sessions/{remote_id}/revoke",
        data={"csrf_token": csrf},
    )
    assert revoked.status_code == 303
    assert "session-revoked" in revoked.headers["location"]
    notice = client.get(revoked.headers["location"])
    assert "browser session was revoked" in notice.text
    with SessionLocal() as db:
        session = db.get(RefreshSession, remote_id)
        assert session is not None and session.revoked_at is not None

    # HTMX revoke of another remote session
    third = TestClient(access_app, follow_redirects=False)
    web_login(third, user.email, USER_PASSWORD)
    current_sid = decode_access_token(client.cookies.get(ACCESS_COOKIE), get_settings())["sid"]
    with SessionLocal() as db:
        remote = db.scalar(
            select(RefreshSession).where(
                RefreshSession.user_id == user.id,
                RefreshSession.id != current_sid,
                RefreshSession.revoked_at.is_(None),
            )
        )
        assert remote is not None
        remote_id = remote.id
    htmx = client.post(
        f"/profile/sessions/{remote_id}/revoke",
        data={"csrf_token": csrf_from(client.get("/profile").text)},
        headers={"HX-Request": "true", "HX-Target": "#session-list"},
    )
    assert htmx.status_code == 200
    assert 'id="session-list"' in htmx.text
    assert "<html" not in htmx.text.lower()


def test_login_lockout_is_generic_audited_and_blocks_correct_password(client) -> None:
    for _attempt in range(5):
        preauth = login_csrf_from(client.get("/login").text)
        rejected = client.post(
            "/login",
            data={
                "email": ADMIN_EMAIL,
                "password": "definitely-wrong",
                "next": "/profile",
                "preauth_csrf_token": preauth,
            },
        )
        assert rejected.status_code == 400
        assert "Unable to sign in" in rejected.text
        assert "temporarily locked" not in rejected.text

    preauth = login_csrf_from(client.get("/login").text)
    locked = client.post(
        "/login",
        data={
            "email": ADMIN_EMAIL,
            "password": ADMIN_PASSWORD,
            "next": "/profile",
            "preauth_csrf_token": preauth,
        },
    )
    assert locked.status_code == 400
    assert "Unable to sign in" in locked.text
    assert "temporarily locked" not in locked.text

    preauth = login_csrf_from(client.get("/login").text)
    unknown = client.post(
        "/login",
        data={
            "email": "unknown@example.gov",
            "password": "definitely-wrong",
            "next": "/profile",
            "preauth_csrf_token": preauth,
        },
    )
    assert unknown.status_code == 400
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


def test_htmx_unauthenticated_redirect_and_admin_error_retarget(client) -> None:
    unauthenticated = client.post(
        "/profile",
        data={"csrf_token": "expired", "full_name": "Expired"},
        headers={"HX-Request": "true", "HX-Target": "#profile-form-region"},
    )
    assert unauthenticated.status_code == 200
    assert unauthenticated.headers.get("HX-Redirect", "").startswith("/login?next=")

    web_login(client)
    users = client.get("/admin/users")
    csrf = csrf_from(users.text)
    with SessionLocal() as db:
        admin = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert admin is not None
        admin_id = admin.id
    rejected = client.post(
        f"/admin/users/{admin_id}/toggle",
        data={"csrf_token": csrf},
        headers={"HX-Request": "true", "HX-Target": "#user-directory-body"},
    )
    assert rejected.status_code == 400
    assert rejected.headers.get("HX-Retarget") == "#hedron-toast"
    assert rejected.headers.get("HX-Reswap") == "innerHTML"
    assert "cannot disable your own account" in rejected.text.lower()
    assert "<html" not in rejected.text.lower()


def test_htmx_unauthenticated_redirect_is_root_local_when_workbench_is_active(
    client, monkeypatch
) -> None:
    from app.main import app

    monkeypatch.setattr(app.state, "hedron_workbench_active", True, raising=False)
    response = client.post(
        "/profile",
        data={"csrf_token": "expired", "full_name": "Expired"},
        headers={"HX-Request": "true", "HX-Target": "#profile-form-region"},
    )

    assert response.status_code == 200
    assert response.headers.get("HX-Redirect") == "/login?next=%2Fprofile"


def test_promotion_requires_current_admin_session_and_csrf(client, make_user) -> None:
    member = make_user("promotion.unauthorized@example.gov")
    other = make_user("promotion.other@example.gov")
    target = f"/admin/users/{other.id}/promote"
    htmx = {"HX-Request": "true", "HX-Target": "#user-directory-body"}
    expired = client.post(target, data={"csrf_token": "expired"}, headers=htmx)
    assert expired.status_code == 200
    assert expired.headers["HX-Redirect"] == "/login?next=%2Fadmin%2Fusers"
    ordinary = client.post(target, headers={"Accept": "text/html"})
    assert ordinary.status_code == 303
    assert ordinary.headers["location"] == "/login?next=%2Fadmin%2Fusers"

    web_login(client, member.email, USER_PASSWORD)
    csrf = csrf_from(client.get("/profile").text)
    for user_id in (member.id, other.id):
        forbidden = client.post(
            f"/admin/users/{user_id}/promote",
            data={"csrf_token": csrf, "roles": "administrator", "actor_id": other.id},
        )
        assert forbidden.status_code == 403

    client.cookies.clear()
    web_login(client)
    for form in ({}, {"csrf_token": "not-the-session-csrf"}):
        denied = client.post(target, data=form, headers=htmx)
        assert denied.status_code == 403
        assert denied.headers["HX-Retarget"] == "#hedron-toast"
    with SessionLocal() as db:
        for original in (member, other):
            current = db.get(User, original.id)
            assert current is not None and current.role_names == ["user"]
            assert current.security_version == original.security_version
        assert (
            db.scalar(select(AuditEvent).where(AuditEvent.event_type == "admin.user.roles_changed"))
            is None
        )


@pytest.mark.parametrize("mode", ["local_password", "trusted_header"])
def test_promotion_ends_old_sessions_and_fresh_sign_in_grants_access(
    client, access_app, make_user, monkeypatch, mode
) -> None:
    target = make_user("promotion.sessions@example.gov")
    settings = get_settings()
    monkeypatch.setattr(settings, "authentication_mode", mode)
    if mode == "trusted_header":
        with SessionLocal() as db:
            account = db.get(User, target.id)
            assert account is not None
            account.password_hash = None
            db.commit()

    def sign_in(browser, email, password) -> None:
        if mode == "local_password":
            web_login(browser, email, password)
        else:
            signed_in = browser.post(
                "/login/federated",
                data={"preauth_csrf_token": login_csrf_from(browser.get("/login").text)},
                headers={settings.trusted_identity_header: email},
            )
            assert signed_in.status_code == 303, signed_in.text

    with closing(
        TestClient(access_app, follow_redirects=False, client=("127.0.0.1", 50001))
    ) as member:
        sign_in(member, target.email, USER_PASSWORD)
        access = member.cookies[ACCESS_COOKIE]
        refresh = member.cookies[REFRESH_COOKIE]
        assert member.get("/admin/users").status_code == 403
        sign_in(client, ADMIN_EMAIL, ADMIN_PASSWORD)
        directory = client.get("/admin/users")
        path = f"/admin/users/{target.id}/promote"
        assert f'data-promotion-action="{path}"' in directory.text
        promoted = client.post(path, data={"csrf_token": csrf_from(directory.text)})
        assert promoted.status_code == 303
        assert client.get("/admin/users").status_code == 200

        assert member.get("/profile").status_code == 401
        assert (
            member.get("/admin/audit", headers={"Authorization": f"Bearer {access}"}).status_code
            == 401
        )
        assert (
            member.get("/profile", headers={"Cookie": f"{REFRESH_COOKIE}={refresh}"}).status_code
            == 401
        )
        member.cookies.clear()
        sign_in(member, target.email, USER_PASSWORD)
        assert member.get("/admin/users").status_code == 200
        assert member.get("/admin/audit").status_code == 200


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
    delayed = client.get("/admin/audit", headers={"Authorization": f"Bearer {access}"})
    assert promoted
    assert delayed.status_code == 401


def test_password_change_and_reset_validation_edges(client) -> None:
    web_login(client)
    csrf = csrf_from(client.get("/profile").text)

    mismatch = client.post(
        "/profile/password",
        data={
            "csrf_token": csrf,
            "current_password": ADMIN_PASSWORD,
            "new_password": NEW_PASSWORD,
            "new_password_confirm": "different-password",
        },
    )
    assert mismatch.status_code == 400
    assert "do not match" in mismatch.text.lower()

    weak = client.post(
        "/profile/password",
        data={
            "csrf_token": csrf_from(client.get("/profile").text),
            "current_password": ADMIN_PASSWORD,
            "new_password": "too-short",
            "new_password_confirm": "too-short",
        },
        headers={"HX-Request": "true", "HX-Target": "#password-form-region"},
    )
    assert weak.status_code == 400
    assert "at least 15" in weak.text
    assert "<html" not in weak.text.lower()

    missing_session = client.post(
        "/profile/sessions/00000000-0000-0000-0000-000000000000/revoke",
        data={"csrf_token": csrf_from(client.get("/profile").text)},
    )
    assert missing_session.status_code == 404

    client.cookies.clear()
    assert preauth_post(client, "/password/forgot", {"email": ADMIN_EMAIL}).status_code == 200
    token = latest_email_token(ADMIN_EMAIL, subject_like="%password%")
    mismatch_reset = client.post(
        "/password/reset",
        data={
            "token": token,
            "password": NEW_PASSWORD,
            "password_confirm": "different-password",
        },
    )
    assert mismatch_reset.status_code == 400
    weak_reset = client.post(
        "/password/reset",
        data={"token": token, "password": "too-short", "password_confirm": "too-short"},
    )
    assert weak_reset.status_code == 400


def test_login_next_rejects_open_redirect(client) -> None:
    preauth = login_csrf_from(client.get("/login").text)
    response = client.post(
        "/login",
        data={
            "email": ADMIN_EMAIL,
            "password": ADMIN_PASSWORD,
            "next": "//evil.example/phish",
            "preauth_csrf_token": preauth,
        },
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/pipeline"


def test_password_reset_supersedes_prior_and_rejects_expiry(client) -> None:
    from datetime import timedelta

    from app.models import PasswordReset, utcnow

    unknown = preauth_post(client, "/password/forgot", {"email": "nobody@example.gov"})
    assert unknown.status_code == 200
    with SessionLocal() as db:
        assert db.scalar(select(PasswordReset)) is None

    assert preauth_post(client, "/password/forgot", {"email": ADMIN_EMAIL}).status_code == 200
    first_token = latest_email_token(ADMIN_EMAIL, subject_like="%password%")
    assert preauth_post(client, "/password/forgot", {"email": ADMIN_EMAIL}).status_code == 200
    second_token = latest_email_token(ADMIN_EMAIL, subject_like="%password%")
    assert first_token != second_token

    with SessionLocal() as db:
        resets = list(db.scalars(select(PasswordReset).order_by(PasswordReset.created_at)).all())
        assert len(resets) == 2
        assert resets[0].used_at is not None
        assert resets[1].used_at is None
        resets[1].expires_at = utcnow() - timedelta(seconds=1)
        db.commit()

    expired = client.post(
        "/password/reset",
        data={
            "token": second_token,
            "password": NEW_PASSWORD,
            "password_confirm": NEW_PASSWORD,
        },
    )
    assert expired.status_code == 400
    assert "invalid or expired" in expired.text.lower()


def test_register_and_forgot_require_preauth_csrf(client) -> None:
    missing_register = client.post(
        "/register",
        data={"email": "csrf.reg@example.gov", "full_name": "CSRF Reg"},
    )
    assert missing_register.status_code == 403

    missing_forgot = client.post("/password/forgot", data={"email": ADMIN_EMAIL})
    assert missing_forgot.status_code == 403


@pytest.mark.parametrize(
    ("mount", "headers"),
    [
        pytest.param(
            "",
            {"RStudio-Connect-App-Base-URL": "https://connect.example.gov/content/abc"},
            id="untrusted-connect-header",
        ),
        pytest.param("/content/abc", {}, id="asgi-mount"),
    ],
)
def test_login_mount_prefixes_forms_and_assets(access_app, mount, headers) -> None:
    with closing(TestClient(access_app, root_path=mount, client=("192.0.2.10", 50000))) as browser:
        response = browser.get(f"{mount}/login", headers=headers, follow_redirects=False)

    assert response.status_code == 200
    assert f'action="{mount}/login"' in response.text
    assert f'src="{mount}/assets/app.js?' in response.text


def test_workbench_redirects_are_relative_for_both_entry_points() -> None:
    from types import SimpleNamespace

    from starlette.requests import Request

    from app.ui.urls import redirect_path

    app = SimpleNamespace(state=SimpleNamespace(hedron_workbench_active=True))
    login = Request(
        {
            "type": "http",
            "path": "/login",
            "root_path": "/s/session/p/port",
            "headers": [],
            "app": app,
        }
    )
    assert redirect_path(login, "/profile") == "profile"

    admin = Request(
        {
            "type": "http",
            "path": "/admin/users",
            "root_path": "/s/session/p/port",
            "headers": [],
            "app": app,
        }
    )
    assert redirect_path(admin, "/admin/users?notice=queued") == "users?notice=queued"

    pipeline_save = Request(
        {
            "type": "http",
            "path": "/pipeline/save",
            "root_path": "/s/session/p/port",
            "headers": [],
            "app": app,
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
            "app": app,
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


def test_htmx_redirect_path_is_root_local_for_workbench() -> None:
    from app.ui.urls import htmx_redirect_path

    assert htmx_redirect_path("/login?password=changed") == "/login?password=changed"
    assert htmx_redirect_path("login") == "/login"
