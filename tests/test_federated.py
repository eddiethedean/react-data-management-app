"""Trusted-header authentication and passwordless enrolment through the browser API."""

from contextlib import closing

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import get_settings
from app.database import SessionLocal
from app.models import User
from app.services.invitations import create_invitation
from tests.helpers import ADMIN_EMAIL, API, latest_email_token, preauth_post


def test_federated_sign_in_requires_a_trusted_proxy(access_app, client, request_settings_override):
    settings = get_settings().model_copy(
        update={
            "authentication_mode": "trusted_header",
            "trusted_proxy_ips": "127.0.0.1",
        }
    )
    request_settings_override(settings)
    headers = {settings.trusted_identity_header: ADMIN_EMAIL}
    session = client.get(f"{API}/session").json()
    assert session["authentication_mode"] == "trusted_header"
    assert session["features"]["registration"]
    response = preauth_post(client, "/federated", {"next": "/profile"}, headers=headers)
    assert response.status_code == 200 and response.json()["next"] == "/profile"
    assert client.get(f"{API}/account").json()["local_password"] is False
    assert preauth_post(client, "/password/forgot", {"email": ADMIN_EMAIL}).status_code == 404
    with closing(TestClient(access_app, client=("198.51.100.25", 50000))) as spoofed:
        denied = preauth_post(spoofed, "/federated", {}, headers=headers)
        assert denied.status_code == 401
        assert denied.json()["reference_id"] == denied.headers["X-Support-Reference"]


def test_federated_enrolment_never_requires_a_password(client, request_settings_override):
    settings = get_settings().model_copy(update={"authentication_mode": "trusted_header"})
    request_settings_override(settings)
    registration = "federated.reg@example.gov"
    invitee = "federated.invite@example.gov"
    requested = preauth_post(client, "/register", {"email": registration})
    assert requested.status_code == 202, requested.text
    verification = latest_email_token(registration, subject_like="Verify your%registration")
    verified = preauth_post(client, "/verify", {"token": verification})
    assert verified.status_code == 200, verified.text
    with SessionLocal() as db:
        inviter = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert inviter is not None
        create_invitation(db, settings, email=invitee, role_name="user", inviter=inviter)
    invitation = latest_email_token(invitee)
    accepted = preauth_post(
        client, "/invitations/accept", {"token": invitation, "full_name": "New Member"}
    )
    assert accepted.status_code == 200, accepted.text
    with SessionLocal() as db:
        users = list(db.scalars(select(User).where(User.email.in_([registration, invitee]))))
        assert len(users) == 2
        assert all(user.password_hash is None and user.email_verified_at for user in users)
