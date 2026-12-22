"""Account registration, eligibility, and email verification through the browser API."""

from sqlalchemy import func, select

from app.database import SessionLocal
from app.models import RegistrationVerification, User
from tests.helpers import (
    API,
    USER_PASSWORD,
    csrf_headers,
    latest_email_token,
    preauth_post,
    web_login,
)


def test_registration_requires_verified_email_and_admin_approval(client):
    email = "registrant@example.gov"
    requested = preauth_post(client, "/register", {"email": email, "full_name": "New Member"})
    assert requested.status_code == 202, requested.text
    duplicate = preauth_post(client, "/register", {"email": email})
    assert duplicate.json() == requested.json()
    token = latest_email_token(email, subject_like="Verify your%registration")
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == email))
        assert user is not None and user.email_verified_at is None
        user_id = user.id
        assert db.scalar(select(func.count()).select_from(RegistrationVerification)) == 1
    web_login(client)
    headers = csrf_headers(client)
    action = f"{API}/admin/users/{user_id}/action"
    assert client.post(action, json={"action": "approve"}, headers=headers).status_code == 409

    credentials = {"token": token, "password": USER_PASSWORD, "password_confirm": USER_PASSWORD}
    mismatch = preauth_post(client, "/verify", {**credentials, "password_confirm": "different"})
    assert mismatch.status_code == 422
    short = preauth_post(
        client, "/verify", {**credentials, "password": "short", "password_confirm": "short"}
    )
    assert (short.status_code, short.json()["detail"]) == (422, "Use at least 15 characters.")
    verified = preauth_post(client, "/verify", credentials)
    assert verified.status_code == 200, verified.text
    assert verified.json() == {"status": "pending", "verified": True}
    assert preauth_post(client, "/verify", credentials).status_code == 400
    assert (
        preauth_post(client, "/login", {"email": email, "password": USER_PASSWORD}).status_code
        == 401
    )
    approved = client.post(action, json={"action": "approve"}, headers=headers)
    assert approved.status_code == 200 and approved.json()["user"]["status"] == "active"
    client.cookies.clear()
    web_login(client, email, USER_PASSWORD)


def test_registration_rejects_unapproved_address_and_forged_proof(client):
    invalid = preauth_post(client, "/register", {"email": "outside@example.net"})
    assert invalid.status_code == 422
    rejected = client.post(
        f"{API}/auth/register", json={"email": "any@example.gov", "csrf_token": "bogus"}
    )
    assert rejected.status_code == 403
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(RegistrationVerification)) == 0
