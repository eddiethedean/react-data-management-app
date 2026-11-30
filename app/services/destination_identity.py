"""Stable, non-secret identities for configured destination connections."""

from __future__ import annotations

import hashlib
import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import UserSecret
from app.services.secret_crypto import CredentialEnvelope, CredentialEnvelopeError


def destination_connection_identity(db: Session, *, user_id: str, provider: str) -> str | None:
    """Fingerprint a destination endpoint without including credentials or owner IDs."""
    if provider.casefold() != "postgres":
        return None
    secret = db.scalar(
        select(UserSecret).where(
            UserSecret.user_id == user_id,
            UserSecret.provider == provider.casefold(),
        )
    )
    if secret is None:
        return None
    try:
        credentials = CredentialEnvelope.decrypt(get_settings(), secret)
    except CredentialEnvelopeError:
        return None
    return destination_connection_identity_from_credentials(provider, credentials)


def destination_connection_identity_from_credentials(
    provider: str, credentials: dict[str, str]
) -> str | None:
    if provider.casefold() != "postgres":
        return None
    host = str(credentials.get("host") or "").strip().casefold().rstrip(".")
    raw_port = str(credentials.get("port") or "5432").strip()
    database = str(credentials.get("database") or "").strip()
    if not host or not database:
        return None
    try:
        port = str(int(raw_port))
    except ValueError:
        return None
    canonical = json.dumps(
        {"host": host, "port": port, "database": database},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(f"postgres:{canonical}".encode()).hexdigest()
