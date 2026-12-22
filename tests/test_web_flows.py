"""Admin directory, toggle, audit, secrets, and profile coverage for Hedron UI."""

from __future__ import annotations

from contextlib import closing

from fastapi.testclient import TestClient

from tests.helpers import (
    ADMIN_EMAIL,
    ADMIN_PASSWORD,
    API,
    NEW_PASSWORD,
    USER_PASSWORD,
    csrf_headers,
    latest_email_token,
    preauth_post,
    web_login,
)


def test_profile_mutations_require_csrf_and_are_persisted(client):
    web_login(client)
    profile = {"full_name": "Updated Analyst", "organization": "Operations", "phone": "555-0110"}
    assert client.patch(f"{API}/account", json=profile).status_code == 403
    headers = csrf_headers(client)
    saved = client.patch(f"{API}/account", headers=headers, json=profile)
    assert saved.status_code == 200, saved.text
    stored = client.get(f"{API}/account").json()["user"]
    assert all(stored[field] == value for field, value in profile.items())
    assert (
        client.put(
            f"{API}/account/theme", headers=headers, json={"color_mode": "light"}
        ).status_code
        == 200
    )
    assert client.get(f"{API}/account").json()["user"]["preferred_color_mode"] == "light"


def test_password_change_and_recovery_revoke_sessions(client, access_app):
    web_login(client)
    with closing(TestClient(access_app)) as second:
        web_login(second)
        requested = preauth_post(client, "/password/forgot", {"email": ADMIN_EMAIL})
        assert requested.status_code == 200
        first_reset = latest_email_token(ADMIN_EMAIL, subject_like="%reset%")
        changed = client.post(
            f"{API}/account/password",
            headers=csrf_headers(client),
            json={
                "current_password": ADMIN_PASSWORD,
                "new_password": NEW_PASSWORD,
                "password_confirm": NEW_PASSWORD,
            },
        )
        assert changed.status_code == 200, changed.text
        assert second.get(f"{API}/account").status_code == 401
        credentials = {
            "token": first_reset,
            "password": USER_PASSWORD,
            "password_confirm": USER_PASSWORD,
        }
        assert preauth_post(client, "/password/reset", credentials).status_code == 400
        web_login(client, password=NEW_PASSWORD)
        assert preauth_post(client, "/password/forgot", {"email": ADMIN_EMAIL}).status_code == 200
        token = latest_email_token(ADMIN_EMAIL, subject_like="%reset%")
        short = preauth_post(
            client,
            "/password/reset",
            {"token": token, "password": "short", "password_confirm": "short"},
        )
        assert (short.status_code, short.json()["detail"]) == (422, "Use at least 15 characters.")
        reset = preauth_post(client, "/password/reset", {**credentials, "token": token})
        assert reset.status_code == 200, reset.text
        assert client.get(f"{API}/account").status_code == 401
        assert (
            preauth_post(client, "/password/reset", {**credentials, "token": token}).status_code
            == 400
        )
        web_login(client, password=USER_PASSWORD)


def test_team_access_promote_and_disable_enforce_current_session(client, access_app, make_user):
    user = make_user("promotion@example.gov")
    web_login(client)
    with closing(TestClient(access_app)) as member:
        web_login(member, user.email, USER_PASSWORD)
        root = f"{API}/admin/users/{user.id}"
        assert member.get(f"{API}/admin/users").status_code == 403
        assert member.post(f"{root}/promote", headers=csrf_headers(member)).status_code == 403
        assert client.post(f"{root}/promote").status_code == 403
        headers = csrf_headers(client)
        promoted = client.post(f"{root}/promote", headers=headers)
        assert promoted.status_code == 200, promoted.text
        assert member.get(f"{API}/admin/users").status_code == 401
        web_login(member, user.email, USER_PASSWORD)
        assert member.get(f"{API}/admin/users").status_code == 200
        disabled = client.post(f"{root}/action", headers=headers, json={"action": "toggle"})
        assert disabled.status_code == 200, disabled.text
        assert member.get(f"{API}/account").status_code == 401
        audit = client.get(f"{API}/admin/audit")
        assert audit.status_code == 200 and "admin.user.status_changed" in audit.text


def test_application_invites_can_be_reissued_accepted_or_revoked(client):
    web_login(client)
    headers = csrf_headers(client)
    route = f"{API}/admin/invitations"
    assert (
        client.post(route, headers=headers, json={"email": "outside@example.net"}).status_code
        == 422
    )
    assert (
        client.post(
            route, headers=headers, json={"email": "member@example.gov", "role_name": "owner"}
        ).status_code
        == 422
    )
    email = "invited.user@example.gov"
    first = client.post(route, headers=headers, json={"email": email, "role_name": "user"})
    assert first.status_code == 200, first.text
    first_id = first.json()["id"]
    first_token = latest_email_token(email)
    second = client.post(route, headers=headers, json={"email": email, "role_name": "user"})
    assert second.status_code == 200 and second.json()["id"] != first_id
    current_token = latest_email_token(email)
    assert first_token != current_token
    by_id = {item["id"]: item for item in client.get(route).json()["items"]}
    assert by_id[first_id]["revoked"] and not by_id[second.json()["id"]]["revoked"]
    details = {
        "full_name": "Invited User",
        "password": USER_PASSWORD,
        "password_confirm": USER_PASSWORD,
    }
    assert (
        preauth_post(client, "/invitations/accept", {**details, "token": first_token}).status_code
        == 400
    )
    assert (
        preauth_post(
            client,
            "/invitations/accept",
            {**details, "token": current_token, "password_confirm": "mismatch"},
        ).status_code
        == 422
    )
    short = {"token": current_token, "password": "short", "password_confirm": "short"}
    rejected = preauth_post(client, "/invitations/accept", {**details, **short})
    assert (rejected.status_code, rejected.json()["detail"]) == (422, "Use at least 15 characters.")
    assert (
        preauth_post(client, "/invitations/accept", {**details, "token": current_token}).status_code
        == 200
    )
    assert client.delete(f"{route}/{second.json()['id']}", headers=headers).status_code == 409
    revoke = client.post(route, headers=headers, json={"email": "invited.revoke@example.gov"})
    assert revoke.status_code == 200, revoke.text
    assert client.delete(f"{route}/{revoke.json()['id']}", headers=headers).status_code == 200
    assert client.delete(f"{route}/missing", headers=headers).status_code == 404
    client.cookies.clear()
    web_login(client, email, USER_PASSWORD)


def test_account_can_revoke_other_sessions_without_revealing_tokens(client, access_app):
    web_login(client)
    with closing(TestClient(access_app)) as other:
        web_login(other)
        sessions = client.get(f"{API}/account/sessions")
        assert sessions.status_code == 200
        items = sessions.json()["items"]
        assert len(items) == 2 and sum(item["current"] for item in items) == 1
        other_id = next(item["id"] for item in items if not item["current"])
        headers = csrf_headers(client)
        assert client.delete(f"{API}/account/sessions/missing", headers=headers).status_code == 404
        assert (
            client.delete(f"{API}/account/sessions/{other_id}", headers=headers).status_code == 200
        )
        assert other.get(f"{API}/account").status_code == 401
    activity = client.get(f"{API}/account/activity")
    assert activity.status_code == 200
    assert "auth.session.revoked" in activity.text


def test_team_cannot_toggle_pending_accounts_and_supports_reenabling_members(client, make_user):
    pending = make_user("pending@example.gov", status="pending", verified=False)
    disabled = make_user("disabled@example.gov", status="disabled", verified=False)
    active = make_user("active@example.gov")
    web_login(client)
    admin = client.get(f"{API}/account").json()["user"]["id"]
    headers = csrf_headers(client)

    def apply(user_id, action):
        return client.post(
            f"{API}/admin/users/{user_id}/action",
            headers=headers,
            json={"action": action},
        )

    assert apply(pending.id, "toggle").status_code == 400
    assert apply(disabled.id, "toggle").status_code == 400
    assert apply(admin, "toggle").status_code == 400
    assert apply("missing", "toggle").status_code == 404
    assert apply(pending.id, "deny").status_code == 200
    assert apply(active.id, "toggle").json()["user"]["status"] == "disabled"
    assert apply(active.id, "toggle").json()["user"]["status"] == "active"
