"""Focused tests for the extracted secret-domain policies."""

from __future__ import annotations

import pytest

from app.config import Settings
from app.models import UserSecret
from app.services.secret_catalog import SECRET_CATALOG, SECRET_PROVIDERS
from app.services.secret_crypto import CredentialEnvelope, CredentialEnvelopeError
from app.services.secret_validation import CredentialValidator


def test_secret_catalog_is_case_insensitive_and_immutable() -> None:
    assert SECRET_CATALOG.require("POSTGRES").name == "postgres"
    from dataclasses import FrozenInstanceError

    from app.domain.credentials import SecretCatalog

    values = list(SECRET_PROVIDERS)
    catalog = SecretCatalog(values)
    values.clear()
    assert catalog.providers == SECRET_PROVIDERS
    with pytest.raises(FrozenInstanceError):
        catalog.require("postgres").name = "changed"  # pyright: ignore[reportAttributeAccessIssue] Exercise frozen dataclass enforcement.
    with pytest.raises(ValueError, match="supported connection provider"):
        SECRET_CATALOG.require("unknown")


def test_credential_validator_normalizes_non_secret_fields() -> None:
    provider = SECRET_CATALOG.require("mss")
    normalized = CredentialValidator().validate(
        provider,
        {"endpoint": " https://mss.example ", "token": "secure-token-42"},
    )
    assert normalized == {
        "endpoint": "https://mss.example",
        "token": "secure-token-42",
        "branch": "master",
        "ca_profile": "system",
    }


@pytest.mark.parametrize(
    ("credentials", "message"),
    [
        ({"endpoint": "ftp://mss.example", "token": "secure-token-42"}, "HTTP or HTTPS"),
        ({"endpoint": "https://mss.example", "token": "short"}, "at least 8"),
        (
            {"endpoint": "https://user:password@mss.example", "token": "secure-token-42"},
            "without credentials",
        ),
        (
            {"endpoint": "https://mss.example?tenant=secret", "token": "secure-token-42"},
            "without credentials",
        ),
        (
            {"endpoint": "https://mss.example:99999", "token": "secure-token-42"},
            "invalid port",
        ),
    ],
)
def test_credential_validator_rejects_invalid_values(
    credentials: dict[str, str], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        CredentialValidator().validate(SECRET_CATALOG.require("mss"), credentials)


@pytest.mark.parametrize("timeout", ["abc", "0", "61"])
def test_credential_validator_rejects_invalid_postgres_connect_timeout(timeout: str) -> None:
    credentials = {
        "host": "localhost",
        "port": "5432",
        "database": "analytics",
        "username": "user",
        "password": "password",
        "sslmode": "require",
        "connect_timeout": timeout,
    }
    with pytest.raises(ValueError, match="Connect timeout"):
        CredentialValidator().validate(SECRET_CATALOG.require("postgres"), credentials)


def test_credential_envelope_round_trips_without_database_dependencies() -> None:
    settings = Settings(
        api_token_encryption_keys={
            "test": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
        },
        api_token_active_key_id="test",
    )
    stored = UserSecret(
        id="secret-1",
        user_id="user-1",
        provider="mss",
    )
    envelope = CredentialEnvelope.encrypt(
        settings,
        user_id=stored.user_id,
        secret_id=stored.id,
        provider=stored.provider,
        plaintext=CredentialEnvelope.serialize({"token": "secure-token-42"}),
        key_id="test",
    )
    stored.ciphertext = envelope.ciphertext
    stored.nonce = envelope.nonce
    stored.encrypted_data_key = envelope.encrypted_data_key
    stored.key_nonce = envelope.key_nonce
    stored.master_key_id = envelope.master_key_id

    assert CredentialEnvelope.decrypt(settings, stored) == {"token": "secure-token-42"}


def test_credential_envelope_rejects_tampering() -> None:
    settings = Settings(
        api_token_encryption_keys={
            "test": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
        },
        api_token_active_key_id="test",
    )
    stored = UserSecret(
        id="secret-1",
        user_id="user-1",
        provider="mss",
        ciphertext="tampered",
        nonce="tampered",
        encrypted_data_key="tampered",
        key_nonce="tampered",
        master_key_id="test",
    )
    with pytest.raises(CredentialEnvelopeError):
        CredentialEnvelope.decrypt(settings, stored)


@pytest.mark.parametrize("legacy_random", [False, True])
def test_generated_demo_key_ring_reads_both_previous_key_formats(tmp_path, legacy_random) -> None:
    import base64

    from app.local_secrets import development_api_token_key_ring

    path = tmp_path / ".dev-api-token-key"
    keys = development_api_token_key_ring(path)
    old_key = keys["development-v1"] if legacy_random else base64.b64encode(bytes(32)).decode()
    old = Settings(
        app_env="development",
        data_mover_mode="demo",
        api_token_encryption_keys={"development-v1": old_key},
        api_token_active_key_id="development-v1",
    )
    updated = old.model_copy(
        update={
            "api_token_encryption_keys": keys,
            "api_token_active_key_id": "development-v2",
        }
    )
    envelope = CredentialEnvelope.encrypt(
        old,
        user_id="user-1",
        secret_id="secret-1",
        provider="mss",
        plaintext=CredentialEnvelope.serialize({"token": "synthetic-test-token"}),
        key_id="development-v1",
    )
    stored = UserSecret(
        id="secret-1",
        user_id="user-1",
        provider="mss",
        ciphertext=envelope.ciphertext,
        nonce=envelope.nonce,
        encrypted_data_key=envelope.encrypted_data_key,
        key_nonce=envelope.key_nonce,
        master_key_id=envelope.master_key_id,
    )
    assert CredentialEnvelope.decrypt(updated, stored) == {"token": "synthetic-test-token"}
    if not legacy_random:
        with pytest.raises(CredentialEnvelopeError):
            CredentialEnvelope.decrypt(updated.model_copy(update={"app_env": "test"}), stored)
        with pytest.raises(CredentialEnvelopeError):
            CredentialEnvelope.decrypt(
                updated.model_copy(update={"data_mover_mode": "real"}), stored
            )
    new = CredentialEnvelope.encrypt(
        updated,
        user_id="user-1",
        secret_id="secret-1",
        provider="mss",
        plaintext=CredentialEnvelope.serialize({"token": "synthetic-test-token"}),
        key_id=updated.api_token_active_key_id,
    )
    assert new.master_key_id == "development-v2"
