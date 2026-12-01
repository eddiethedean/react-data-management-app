from __future__ import annotations

import stat
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from app.local_secrets import development_api_token_key_ring, development_password


def test_development_password_is_private_and_stable(tmp_path: Path) -> None:
    secret_path = tmp_path / ".dev-password"

    first = development_password(secret_path)
    second = development_password(secret_path)

    assert first == second
    assert len(first) >= 32
    assert stat.S_IMODE(secret_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(tmp_path.stat().st_mode) == 0o700


def test_development_api_key_ring_contains_a_32_byte_key(tmp_path: Path) -> None:
    key_path = tmp_path / ".dev-api-token-key"

    first = development_api_token_key_ring(key_path)
    second = development_api_token_key_ring(key_path)

    assert first == second
    assert set(first) == {"development-v1", "development-v2"}
    assert first["development-v1"] != first["development-v2"]
    assert len(first["development-v2"]) == 44
    assert stat.S_IMODE(key_path.with_name(key_path.name + "-v2").stat().st_mode) == 0o600
    assert len(first["development-v1"]) == 44
    assert stat.S_IMODE(key_path.stat().st_mode) == 0o600


def test_local_secret_creation_is_safe_under_concurrent_starts(tmp_path: Path) -> None:
    secret_path = tmp_path / ".dev-password"

    with ThreadPoolExecutor(max_workers=8) as pool:
        values = list(pool.map(lambda _: development_password(secret_path), range(24)))

    assert len(set(values)) == 1
    assert list(tmp_path.glob(".dev-password-*")) == []


def test_local_secret_refuses_a_symlink(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.write_text("do not read", encoding="ascii")
    secret_path = tmp_path / ".dev-password"
    secret_path.symlink_to(target)

    with pytest.raises(OSError):
        development_password(secret_path)

    assert target.read_text(encoding="ascii") == "do not read"


def test_local_secret_refuses_group_or_world_readable_files(tmp_path: Path) -> None:
    secret_path = tmp_path / ".dev-password"
    secret_path.write_text("already-created-secret", encoding="ascii")
    secret_path.chmod(0o644)

    with pytest.raises(RuntimeError, match="private owned file"):
        development_password(secret_path)


def test_local_secret_refuses_oversized_files(tmp_path: Path) -> None:
    secret_path = tmp_path / ".dev-password"
    secret_path.write_text("x" * 129, encoding="ascii")
    secret_path.chmod(0o600)

    with pytest.raises(RuntimeError, match="secret file is invalid"):
        development_password(secret_path)


def test_saving_unchanged_demo_credentials_reencrypts_old_key(access_app, tmp_path: Path) -> None:
    from sqlalchemy import select

    from app.config import get_settings
    from app.database import SessionLocal
    from app.models import User
    from app.services.secret_crypto import CredentialEnvelope
    from app.services.secrets import store_user_credentials_if_changed
    from tests.helpers import ADMIN_EMAIL

    previous = get_settings()
    keys = development_api_token_key_ring(tmp_path / "key-ring")
    updated = previous.model_copy(
        update={
            "app_env": "development",
            "api_token_encryption_keys": keys,
            "api_token_active_key_id": "development-v2",
        }
    )
    credentials = {"endpoint": "https://mss.example", "token": "synthetic-test-token"}
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert user is not None
        original = store_user_credentials_if_changed(
            db, previous, user=user, provider="mss", credentials=credentials
        )
        assert original.secret.master_key_id == "development-v1"
        expected = CredentialEnvelope.decrypt(previous, original.secret)
        assert CredentialEnvelope.decrypt(updated, original.secret) == expected
        migrated = store_user_credentials_if_changed(
            db, updated, user=user, provider="mss", credentials=credentials
        )
        assert migrated.changed
        assert migrated.secret.master_key_id == "development-v2"
        assert CredentialEnvelope.decrypt(updated, migrated.secret) == expected
        repeated = store_user_credentials_if_changed(
            db, updated, user=user, provider="mss", credentials=credentials
        )
        assert not repeated.changed


@pytest.mark.parametrize("active_id", [None, "development-v1", "development-v2"])
def test_generated_demo_ring_resolves_before_active_id_validation(tmp_path, monkeypatch, active_id):
    from app import config
    from app.config import Settings

    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("DATA_MOVER_MODE", "demo")
    monkeypatch.delenv("API_TOKEN_ENCRYPTION_KEYS", raising=False)
    if active_id is None:
        monkeypatch.delenv("API_TOKEN_ACTIVE_KEY_ID", raising=False)
    else:
        monkeypatch.setenv("API_TOKEN_ACTIVE_KEY_ID", active_id)
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    settings = Settings()
    assert settings.api_token_active_key_id == "development-v2"
    assert settings.api_token_encryption_keys == development_api_token_key_ring(
        tmp_path / ".dev-api-token-key"
    )


def test_custom_active_key_id_requires_explicit_key_material(tmp_path, monkeypatch):
    from app import config
    from app.config import Settings

    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    monkeypatch.delenv("API_TOKEN_ENCRYPTION_KEYS", raising=False)
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    with pytest.raises(ValueError, match="requires API_TOKEN_ENCRYPTION_KEYS"):
        Settings(
            app_env="development",
            data_mover_mode="demo",
            api_token_active_key_id="custom-v3",
        )
    assert not list(tmp_path.iterdir())


def test_unchanged_partial_edit_migrates_old_demo_key_without_retest(access_app, tmp_path) -> None:
    from sqlalchemy import select

    from app.config import get_settings
    from app.database import SessionLocal
    from app.models import User
    from app.services.secret_crypto import CredentialEnvelope
    from app.services.secrets import (
        connection_edit_revision,
        edit_saved_connection,
        store_user_credentials,
    )
    from tests.helpers import ADMIN_EMAIL

    old = get_settings()
    updated = old.model_copy(
        update={
            "app_env": "development",
            "api_token_encryption_keys": development_api_token_key_ring(tmp_path / "partial-key"),
            "api_token_active_key_id": "development-v2",
        }
    )
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert user is not None
        stored = store_user_credentials(
            db,
            old,
            user=user,
            provider="mss",
            credentials={
                "endpoint": "https://mss.example",
                "token": "synthetic-test-token",
            },
        )
        expected = CredentialEnvelope.decrypt(old, stored)
        result = edit_saved_connection(
            db,
            updated,
            user=user,
            provider="mss",
            revision=connection_edit_revision(stored),
            changes={},
            clear_fields=set(),
        )
        assert result.changed and not result.requires_test
        assert result.secret.master_key_id == "development-v2"
        assert CredentialEnvelope.decrypt(updated, result.secret) == expected
