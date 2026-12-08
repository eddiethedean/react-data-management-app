"""Shared credentials and helpers for browser API tests."""

from __future__ import annotations

import re
import secrets
from urllib.parse import parse_qs, urlparse

from sqlalchemy import select

from app.database import SessionLocal
from app.models import EmailOutbox

ADMIN_EMAIL = "admin@example.gov"
ADMIN_PASSWORD = f"Test!{secrets.token_urlsafe(24)}"
USER_PASSWORD = f"Test!{secrets.token_urlsafe(24)}"
NEW_PASSWORD = f"Test!{secrets.token_urlsafe(24)}"
ADVANA_TOKEN = secrets.token_urlsafe(32)
MSS_TOKEN = secrets.token_urlsafe(32)

API = "/api/ui/v1"


def preauth_proof(client, *, mount: str = "", headers=None) -> str:
    response = client.get(f"{mount}{API}/auth/preauth", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["csrf_token"]


def preauth_post(client, path: str, data: dict, *, mount: str = "", headers=None):
    proof = preauth_proof(client, mount=mount, headers=headers)
    return client.post(
        f"{mount}{API}/auth{path}", json={**data, "csrf_token": proof}, headers=headers
    )


def csrf_headers(client, *, mount: str = "") -> dict[str, str]:
    response = client.get(f"{mount}{API}/session")
    assert response.status_code == 200 and response.json()["authenticated"], response.text
    return {"X-CSRF-Token": response.json()["csrf_token"]}


def copy_cookies(source, target) -> None:
    """Copy auth cookies from one TestClient jar onto another."""
    for key, value in source.cookies.items():
        target.cookies.set(key, value)


def web_login(
    client,
    email: str = ADMIN_EMAIL,
    password: str = ADMIN_PASSWORD,
    *,
    next_path: str = "/profile",
    mount: str = "",
    headers=None,
) -> None:
    response = preauth_post(
        client,
        "/login",
        {"email": email, "password": password, "next": next_path},
        mount=mount,
        headers=headers,
    )
    assert response.status_code == 200, response.text
    assert response.json()["next"] == next_path


def latest_email_token(recipient: str, *, subject_like: str | None = None) -> str:
    with SessionLocal() as db:
        statement = select(EmailOutbox).where(EmailOutbox.recipient == recipient)
        if subject_like:
            statement = statement.where(EmailOutbox.subject.like(subject_like))
        message = db.scalar(statement.order_by(EmailOutbox.created_at.desc()))
        assert message is not None, f"No email for {recipient}"
        match = re.search(r"https?://[^\s]+", message.body_text)
        assert match is not None, "No link in email body"
        return parse_qs(urlparse(match.group(0)).query)["token"][0]
