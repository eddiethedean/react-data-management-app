"""API-token secret storage and HTMX UI coverage for Hedron."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.database import SessionLocal
from app.models import ApiTokenKeyUsage, User, UserSecret
from app.services.secrets import (
    SecretStorageError,
    decrypt_user_credentials_for_run,
    decrypt_user_secret_for_run,
    store_user_credentials,
)
from tests.helpers import (
    API,
    MSS_TOKEN,
    USER_PASSWORD,
    csrf_headers,
    web_login,
)


def test_databricks_startup_consent_requires_contract_and_resets_on_compute_change(
    make_user,
) -> None:
    user = make_user("databricks.startup-consent@example.gov")
    settings = get_settings().model_copy(
        update={
            "pipeline_enable_databricks": True,
            "pipeline_databricks_startup_contract_verified": False,
            "pipeline_allowed_https_hosts": "dbc-12345678.cloud.databricks.com",
        }
    )
    credentials = {
        "workspace_url": "https://dbc-12345678.cloud.databricks.com",
        "token": "synthetic-api-token",
        "compute_kind": "warehouse",
        "compute_id": "warehouse-1",
        "http_path": "sql/1.0/warehouses/warehouse-1",
        "startup_policy": "allow_start",
    }

    with SessionLocal() as db:
        with pytest.raises(ValueError, match="provider contract is accepted"):
            store_user_credentials(
                db,
                settings,
                user=user,
                provider="databricks",
                credentials=credentials,
            )

        approved = settings.model_copy(
            update={"pipeline_databricks_startup_contract_verified": True}
        )
        store_user_credentials(
            db,
            approved,
            user=user,
            provider="databricks",
            credentials=credentials,
        )
        saved = decrypt_user_credentials_for_run(db, approved, user=user, provider="databricks")
        assert saved["startup_policy"] == "allow_start"

        changed = {
            **credentials,
            "compute_id": "warehouse-2",
            "http_path": "sql/1.0/warehouses/warehouse-2",
        }
        store_user_credentials(
            db,
            approved,
            user=user,
            provider="databricks",
            credentials=changed,
        )
        saved = decrypt_user_credentials_for_run(db, approved, user=user, provider="databricks")
        assert saved["startup_policy"] == "manual"

        reconsented = {**changed, "startup_policy": "allow_start"}
        store_user_credentials(
            db,
            approved,
            user=user,
            provider="databricks",
            credentials=reconsented,
        )
        rotated = {**reconsented, "token": "rotated-synthetic-api-token"}
        store_user_credentials(
            db,
            approved,
            user=user,
            provider="databricks",
            credentials=rotated,
        )
        saved = decrypt_user_credentials_for_run(db, approved, user=user, provider="databricks")
        assert saved["startup_policy"] == "manual"


def test_secret_is_encrypted_replaceable_and_wrap_limited(client, make_user) -> None:
    user = make_user("secrets.crypto@example.gov")
    settings = get_settings()

    with SessionLocal() as db:
        owner = db.get(User, user.id)
        assert owner is not None
        store_user_credentials(
            db,
            settings,
            user=owner,
            provider="mss",
            credentials={"endpoint": "https://mss.example", "token": MSS_TOKEN},
            request=None,
        )
        stored = db.scalar(
            select(UserSecret).where(UserSecret.user_id == user.id, UserSecret.provider == "mss")
        )
        assert stored is not None
        assert MSS_TOKEN not in stored.ciphertext
        assert decrypt_user_secret_for_run(db, settings, user=owner, provider="mss") == MSS_TOKEN

    original_limit = settings.api_token_max_wraps_per_key
    settings.api_token_max_wraps_per_key = 1
    try:
        with SessionLocal() as db:
            owner = db.get(User, user.id)
            assert owner is not None
            with pytest.raises(SecretStorageError, match="rotate"):
                store_user_credentials(
                    db,
                    settings,
                    user=owner,
                    provider="mss",
                    credentials={
                        "endpoint": "https://mss.example",
                        "token": "replacement-token-value-999",
                    },
                    request=None,
                )
            usage = db.get(ApiTokenKeyUsage, settings.api_token_active_key_id)
            assert usage is not None and usage.wrap_count == 1
            assert (
                decrypt_user_secret_for_run(db, settings, user=owner, provider="mss") == MSS_TOKEN
            )
    finally:
        settings.api_token_max_wraps_per_key = original_limit


def test_partial_databricks_edit_token_rotation_resets_consent_and_expiry(make_user) -> None:
    from app.services.secret_crypto import CredentialEnvelope
    from app.services.secrets import connection_edit_revision, edit_saved_connection

    user = make_user("partial.token.rotation@example.gov")
    settings = get_settings()
    with SessionLocal() as db:
        stored = store_user_credentials(
            db,
            settings,
            user=user,
            provider="databricks",
            credentials={
                "workspace_url": "https://databricks.demo.invalid",
                "token": MSS_TOKEN,
                "compute_kind": "warehouse",
                "compute_id": "synthetic-warehouse",
                "http_path": "sql/1.0/warehouses/synthetic-warehouse",
                "startup_policy": "allow_start",
                "token_expires_at": "2030-01-02T12:00",
            },
        )
        edited = edit_saved_connection(
            db,
            settings,
            user=user,
            provider="databricks",
            revision=connection_edit_revision(stored),
            changes={"token": "rotated-synthetic-token"},
            clear_fields=set(),
        )
        assert edited.requires_test
        saved = CredentialEnvelope.decrypt(settings, edited.secret)
        assert saved["startup_policy"] == "manual"
        assert "token_expires_at" not in saved
        assert edited.secret.token_expiry_source == "unknown"


@pytest.mark.parametrize(
    ("provider", "credentials", "changes", "credential_field"),
    [
        (
            "mss",
            {"endpoint": "https://mss.example", "token": MSS_TOKEN},
            {"endpoint": "https://other.example"},
            "token",
        ),
        (
            "postgres",
            {
                "host": "db.example",
                "port": "5432",
                "database": "analytics",
                "username": "user",
                "password": "synthetic-database-password",
                "sslmode": "require",
            },
            {"port": "5433"},
            "password",
        ),
    ],
)
def test_saved_authentication_secret_cannot_be_forwarded_to_changed_server(
    make_user, provider, credentials, changes, credential_field
) -> None:
    from app.services.secret_crypto import CredentialEnvelope
    from app.services.secrets import connection_edit_revision, edit_saved_connection

    user = make_user(f"origin-change.{provider}@example.gov")
    settings = get_settings()
    with SessionLocal() as db:
        stored = store_user_credentials(
            db, settings, user=user, provider=provider, credentials=credentials
        )
        revision = connection_edit_revision(stored)
        original = CredentialEnvelope.decrypt(settings, stored)
        with pytest.raises(ValueError, match=f"requires re-entering the saved {credential_field}"):
            edit_saved_connection(
                db,
                settings,
                user=user,
                provider=provider,
                revision=revision,
                changes=changes,
                clear_fields=set(),
            )
        db.rollback()
        assert CredentialEnvelope.decrypt(settings, stored) == original
        assert connection_edit_revision(stored) == revision
        edited = edit_saved_connection(
            db,
            settings,
            user=user,
            provider=provider,
            revision=revision,
            changes={**changes, credential_field: credentials[credential_field]},
            clear_fields=set(),
        )
        assert edited.requires_test
        assert CredentialEnvelope.decrypt(settings, edited.secret) == {**original, **changes}


def test_policy_edit_revokes_active_compute_consent_and_enforces_operator_gate(make_user) -> None:
    from app.connectors.locators import databricks_workspace_id
    from app.services.databricks_compute import create_compute_attempt
    from app.services.secret_crypto import CredentialEnvelope
    from app.services.secrets import connection_edit_revision, edit_saved_connection

    user = make_user("partial.databricks.revocation@example.gov")
    settings = get_settings()
    with SessionLocal() as db:
        stored = store_user_credentials(
            db,
            settings,
            user=user,
            provider="databricks",
            credentials={
                "workspace_url": "https://databricks.demo.invalid",
                "token": MSS_TOKEN,
                "compute_kind": "warehouse",
                "compute_id": "synthetic-warehouse",
                "http_path": "sql/1.0/warehouses/synthetic-warehouse",
                "startup_policy": "allow_start",
            },
        )
        credentials = CredentialEnvelope.decrypt(settings, stored)
        credentials.update(
            workspace_id=databricks_workspace_id(credentials["workspace_url"]),
            connection_generation=stored.updated_at.isoformat(timespec="microseconds"),
        )
        attempt, _ = create_compute_attempt(
            db, user=user, credentials=credentials, settings=settings
        )
        stored.runtime_status = "STARTING"
        db.commit()
        revision = connection_edit_revision(stored)
        blocked = settings.model_copy(
            update={"pipeline_databricks_startup_contract_verified": False}
        )
        with pytest.raises(ValueError, match="provider contract is accepted"):
            edit_saved_connection(
                db,
                blocked,
                user=user,
                provider="databricks",
                revision=revision,
                changes={"startup_policy": "allow_start"},
                clear_fields=set(),
            )
        db.rollback()
        changed = edit_saved_connection(
            db,
            blocked,
            user=user,
            provider="databricks",
            revision=revision,
            changes={"token_expires_at": "2030-01-02T12:00"},
            clear_fields=set(),
        )
        assert changed.changed and not changed.requires_test
        assert CredentialEnvelope.decrypt(blocked, changed.secret)["startup_policy"] == "manual"
        assert changed.secret.runtime_status == ""
        db.refresh(attempt)
        assert attempt.status == "stale"
        assert attempt.active_key is None


@pytest.mark.parametrize(
    ("provider", "credentials", "change", "credential_field"),
    [
        (
            "mss",
            {"endpoint": "https://mss.example", "token": MSS_TOKEN, "ca_profile": "system"},
            {"ca_profile": "nipr"},
            "token",
        ),
        (
            "mcscop",
            {"endpoint": "https://mcscop.example", "token": MSS_TOKEN, "ca_profile": "nipr"},
            {"ca_profile": "system"},
            "token",
        ),
        (
            "postgres",
            {
                "host": "db.example",
                "database": "analytics",
                "username": "user",
                "password": "synthetic-password",
                "sslmode": "verify-full",
            },
            {"sslmode": "require"},
            "password",
        ),
    ],
)
def test_partial_transport_trust_changes_require_explicit_credentials(
    make_user, provider, credentials, change, credential_field
) -> None:
    from app.services.secret_crypto import CredentialEnvelope
    from app.services.secrets import connection_edit_revision, edit_saved_connection

    user = make_user(f"partial.trust.{provider}@example.gov")
    settings = get_settings()
    with SessionLocal() as db:
        stored = store_user_credentials(
            db, settings, user=user, provider=provider, credentials=credentials
        )
        revision = connection_edit_revision(stored)
        original = CredentialEnvelope.decrypt(settings, stored)
        with pytest.raises(ValueError, match="TLS trust settings requires re-entering"):
            edit_saved_connection(
                db,
                settings,
                user=user,
                provider=provider,
                revision=revision,
                changes=change,
                clear_fields=set(),
            )
        db.rollback()
        assert CredentialEnvelope.decrypt(settings, stored) == original
        result = edit_saved_connection(
            db,
            settings,
            user=user,
            provider=provider,
            revision=revision,
            changes={**change, credential_field: original[credential_field]},
            clear_fields=set(),
        )
        assert result.requires_test
        assert CredentialEnvelope.decrypt(settings, result.secret) == {**original, **change}


@pytest.mark.parametrize("provider", ["mss", "mcscop"])
def test_ca_profile_must_match_supported_choices(make_user, provider) -> None:
    from app.services.secrets import connection_edit_revision, edit_saved_connection

    user = make_user(f"ca.profile.{provider}@example.gov")
    settings = get_settings()
    credentials = {"endpoint": "https://provider.example", "token": MSS_TOKEN}
    with SessionLocal() as db:
        with pytest.raises(ValueError, match="TLS CA profile"):
            store_user_credentials(
                db,
                settings,
                user=user,
                provider=provider,
                credentials={**credentials, "ca_profile": "unsupported-profile"},
            )
        db.rollback()
        stored = store_user_credentials(
            db, settings, user=user, provider=provider, credentials=credentials
        )
        with pytest.raises(ValueError, match="TLS CA profile"):
            edit_saved_connection(
                db,
                settings,
                user=user,
                provider=provider,
                revision=connection_edit_revision(stored),
                changes={"ca_profile": "unsupported-profile", "token": MSS_TOKEN},
                clear_fields=set(),
            )
        db.rollback()


def test_expiry_edit_keeps_databricks_compute_attempt_and_diagnostic_identity(make_user) -> None:
    from sqlalchemy import update

    from app.connectors.locators import databricks_workspace_id
    from app.services.databricks_compute import create_compute_attempt
    from app.services.live_diagnostics import _credential_identity
    from app.services.secret_crypto import CredentialEnvelope
    from app.services.secrets import connection_edit_revision, edit_saved_connection

    user = make_user("partial.expiry.active@example.gov")
    settings = get_settings()
    with SessionLocal() as db:
        stored = store_user_credentials(
            db,
            settings,
            user=user,
            provider="databricks",
            credentials={
                "workspace_url": "https://databricks.demo.invalid",
                "token": MSS_TOKEN,
                "compute_kind": "warehouse",
                "compute_id": "synthetic-warehouse",
                "http_path": "sql/1.0/warehouses/synthetic-warehouse",
                "startup_policy": "allow_start",
            },
        )
        credentials = CredentialEnvelope.decrypt(settings, stored)
        credentials.update(
            workspace_id=databricks_workspace_id(credentials["workspace_url"]),
            connection_generation=stored.updated_at.isoformat(timespec="microseconds"),
        )
        attempt, _ = create_compute_attempt(
            db, user=user, credentials=credentials, settings=settings
        )
        db.execute(
            update(UserSecret)
            .where(UserSecret.id == stored.id)
            .values(
                runtime_status="STARTING",
                validation_check_id="ongoing-health-check",
                updated_at=stored.updated_at,
            )
        )
        db.commit()
        identity = _credential_identity(db, user.id, "databricks")
        revision = connection_edit_revision(stored)
        result = edit_saved_connection(
            db,
            settings,
            user=user,
            provider="databricks",
            revision=revision,
            changes={"token_expires_at": "2030-01-02T12:00"},
            clear_fields=set(),
        )
        assert result.changed and not result.requires_test
        assert _credential_identity(db, user.id, "databricks") == identity
        assert connection_edit_revision(result.secret) != revision
        assert result.secret.runtime_status == "STARTING"
        assert result.secret.validation_check_id == "ongoing-health-check"
        db.refresh(attempt)
        assert attempt.status == "starting"
        assert attempt.active_key is not None


def test_inflight_health_check_does_not_overwrite_new_advisory_expiry(make_user) -> None:
    from datetime import datetime

    from sqlalchemy import update

    from app.connectors.base import ConnectionHealth
    from app.connectors.registry import connection_tester_for
    from app.services.secrets import (
        connection_edit_revision,
        edit_saved_connection,
        test_user_connection,
    )

    user = make_user("partial.expiry.health.race@example.gov")
    settings = get_settings()
    with SessionLocal() as db:
        stored = store_user_credentials(
            db,
            settings,
            user=user,
            provider="mss",
            credentials={
                "endpoint": "https://mss.example",
                "token": MSS_TOKEN,
                "token_expires_at": "2030-01-02T12:00",
            },
        )
        db.execute(
            update(UserSecret)
            .where(UserSecret.id == stored.id)
            .values(
                token_expiry_source="unknown", token_expires_at=None, updated_at=stored.updated_at
            )
        )
        db.commit()
        secret_id = stored.id
        generation = stored.updated_at
        revision = connection_edit_revision(stored)

    class ConnectionTester:
        capabilities = connection_tester_for("mss").capabilities

        def test_connection(self, credentials):
            assert credentials["token_expires_at"] == "2030-01-02T12:00:00"
            with SessionLocal() as edit_db:
                result = edit_saved_connection(
                    edit_db,
                    settings,
                    user=user,
                    provider="mss",
                    revision=revision,
                    changes={"token_expires_at": "2032-01-02T12:00"},
                    clear_fields=set(),
                )
                assert result.changed and not result.requires_test
            return ConnectionHealth("connected", "synthetic connection", 1)

    with SessionLocal() as db:
        checked = test_user_connection(
            db,
            user=user,
            settings=settings,
            provider="mss",
            connector_resolver=lambda _: ConnectionTester(),
        )
        assert checked.id == secret_id
        assert checked.updated_at == generation
        assert checked.validation_status == "connected"
        assert checked.token_expiry_source == "user"
        assert checked.token_expires_at == datetime(2032, 1, 2, 12)


def test_partial_edit_lost_envelope_update_rolls_back_reserved_key_usage(
    make_user, monkeypatch
) -> None:
    from types import SimpleNamespace

    from sqlalchemy.sql.dml import Update

    from app.services import secrets
    from app.services.secret_crypto import CredentialEnvelope

    user = make_user("partial.envelope.conflict@example.gov")
    settings = get_settings()
    with SessionLocal() as db:
        stored = store_user_credentials(
            db,
            settings,
            user=user,
            provider="mss",
            credentials={
                "endpoint": "https://mss.example",
                "token": MSS_TOKEN,
            },
        )
        revision = secrets.connection_edit_revision(stored)
        previous = CredentialEnvelope.decrypt(settings, stored)
        usage_before = db.get(ApiTokenKeyUsage, settings.api_token_active_key_id)
        assert usage_before is not None
        wraps = usage_before.wrap_count
        execute = secrets.execute_dml

        def lose_update(session, statement):
            if (
                isinstance(statement, Update)
                and getattr(statement.table, "name", "") == "user_secrets"
            ):
                return SimpleNamespace(rowcount=0)
            return execute(session, statement)

        monkeypatch.setattr(secrets, "execute_dml", lose_update)
        with pytest.raises(secrets.ConnectionEditConflict, match="saved connection changed"):
            secrets.edit_saved_connection(
                db,
                settings,
                user=user,
                provider="mss",
                revision=revision,
                changes={"token_expires_at": "2030-01-02T12:00"},
                clear_fields=set(),
            )
        db.refresh(stored)
        assert secrets.connection_edit_revision(stored) == revision
        assert CredentialEnvelope.decrypt(settings, stored) == previous
        usage_after = db.get(ApiTokenKeyUsage, settings.api_token_active_key_id)
        assert usage_after is not None and usage_after.wrap_count == wraps


def test_health_check_superseded_by_operational_policy_edit_never_contacts_provider(
    make_user, monkeypatch
) -> None:
    from app.services import secrets
    from app.services.secret_crypto import CredentialEnvelope

    user = make_user("policy.health.claim.race@example.gov")
    settings = get_settings()
    with SessionLocal() as db:
        stored = store_user_credentials(
            db,
            settings,
            user=user,
            provider="databricks",
            credentials={
                "workspace_url": "https://databricks.demo.invalid",
                "token": MSS_TOKEN,
                "compute_kind": "warehouse",
                "compute_id": "synthetic-warehouse",
                "http_path": "sql/1.0/warehouses/synthetic-warehouse",
                "startup_policy": "manual",
            },
        )
        revision = secrets.connection_edit_revision(stored)

    decrypt = secrets.decrypt_user_credentials_for_run

    def decrypt_then_edit(*args, **kwargs):
        credentials = decrypt(*args, **kwargs)
        with SessionLocal() as edit_db:
            owner = edit_db.get(User, user.id)
            assert owner is not None
            edited = secrets.edit_saved_connection(
                edit_db,
                settings,
                user=owner,
                provider="databricks",
                revision=revision,
                changes={"startup_policy": "allow_start"},
                clear_fields=set(),
            )
            assert edited.changed
        return credentials

    monkeypatch.setattr(secrets, "decrypt_user_credentials_for_run", decrypt_then_edit)
    with SessionLocal() as db:
        current = secrets.test_user_connection(
            db,
            settings=settings,
            user=user,
            provider="databricks",
            connector_resolver=lambda _: pytest.fail("superseded check reached provider"),
        )
        assert CredentialEnvelope.decrypt(settings, current)["startup_policy"] == "allow_start"
        assert current.validation_check_id is None


def test_legacy_invalid_entered_date_is_not_echoed_in_edit_hints(make_user, monkeypatch) -> None:
    from app.services import secrets
    from app.services.secret_crypto import CredentialEnvelope

    user = make_user("partial.invalid.date@example.gov")
    settings = get_settings()
    with SessionLocal() as db:
        stored = store_user_credentials(
            db,
            settings,
            user=user,
            provider="mss",
            credentials={
                "endpoint": "https://mss.example",
                "token": MSS_TOKEN,
            },
        )
        with monkeypatch.context() as patch:
            patch.setattr(
                CredentialEnvelope,
                "decrypt",
                lambda *args: {"token": MSS_TOKEN, "token_expires_at": "not-a-date"},
            )
            hints = secrets.connection_edit_hints(settings, stored)
        assert hints.readable
        assert hints.entered_expiry == ""
        assert "token_expires_at" in hints.present_fields
        assert hints.startup_policy == ""


def _tag_for_id(markup: str, element_id: str) -> str:
    import re

    match = re.search(r'<[^>]+\bid="' + re.escape(element_id) + r'"[^>]*>', markup)
    assert match is not None
    return match.group(0)


def _select_markup(markup: str, element_id: str) -> str:
    import re

    match = re.search(
        r'<select[^>]+\bid="' + re.escape(element_id) + r'"[^>]*>.*?</select>', markup, re.S
    )
    assert match is not None
    return match.group(0)


@pytest.mark.parametrize("provider", ["mss", "mcscop", "postgres"])
def test_connection_save_test_and_noop_keep_credentials_private(
    client, make_user, monkeypatch, provider
):
    from app import api
    from app.services.demo import DEMO_CONNECTION_CREDENTIALS
    from app.services.secrets import connection_edit_revision

    owner = make_user(f"connection.{provider}@example.gov")
    web_login(client, owner.email, USER_PASSWORD)
    credentials = DEMO_CONNECTION_CREDENTIALS[provider]
    hidden = credentials["password" if provider == "postgres" else "token"]
    headers = csrf_headers(client)
    endpoint = f"{API}/connections/{provider}"
    checks = []
    actual_test = api.test_user_connection

    def count_test(*args, **kwargs):
        checks.append(kwargs["provider"])
        return actual_test(*args, **kwargs)

    monkeypatch.setattr(api, "test_user_connection", count_test)

    invalid = client.put(endpoint, headers=headers, json={"changes": {"username": "only"}})
    assert invalid.status_code == 422
    saved = client.put(endpoint, headers=headers, json={"changes": credentials})
    assert saved.status_code == 200, saved.text
    assert hidden not in saved.text
    assert checks == [provider]
    item = next(item for item in saved.json()["items"] if item["provider"] == provider)
    assert item["configured"] and item["status"] == "connected"
    revision = item["revision"]
    with SessionLocal() as db:
        stored = db.scalar(select(UserSecret).where(UserSecret.user_id == owner.id))
        assert stored is not None and stored.validated_at is not None
        assert hidden not in stored.ciphertext
        ciphertext = stored.ciphertext
        validated = stored.validated_at
        assert connection_edit_revision(stored) == revision

    replay = client.put(
        endpoint, headers=headers, json={"revision": revision, "changes": credentials}
    )
    assert replay.status_code == 200, replay.text
    assert checks == [provider]
    with SessionLocal() as db:
        stored = db.scalar(select(UserSecret).where(UserSecret.user_id == owner.id))
        assert (
            stored is not None
            and stored.ciphertext == ciphertext
            and stored.validated_at == validated
        )
    retested = client.post(f"{endpoint}/test", headers=headers)
    assert retested.status_code == 200 and retested.json()["status"] == "connected"
    assert hidden not in retested.text
    assert client.delete(endpoint, headers=headers).status_code == 200
    with SessionLocal() as db:
        assert db.scalar(select(UserSecret).where(UserSecret.user_id == owner.id)) is None


def test_unreadable_connection_requires_full_replacement(client, make_user):
    from sqlalchemy import update

    from app.services.secret_crypto import CredentialEnvelope
    from app.services.secrets import connection_edit_revision

    user = make_user("connection.replacement@example.gov")
    settings = get_settings()
    credentials = {"endpoint": "https://mss.example", "token": MSS_TOKEN}
    with SessionLocal() as db:
        stored = store_user_credentials(
            db, settings, user=user, provider="mss", credentials=credentials
        )
        db.execute(
            update(UserSecret)
            .where(UserSecret.id == stored.id)
            .values(
                encrypted_data_key="invalid",
                updated_at=stored.updated_at,
            )
        )
        db.commit()
        revision = connection_edit_revision(stored)
    web_login(client, user.email, USER_PASSWORD)
    headers = csrf_headers(client)
    endpoint = f"{API}/connections/mss"
    refused = client.put(
        endpoint, headers=headers, json={"revision": revision, "changes": {"branch": "custom"}}
    )
    assert refused.status_code == 503 and MSS_TOKEN not in refused.text
    replacement = {**credentials, "token": "synthetic-replacement-token"}
    accepted = client.put(
        endpoint,
        headers=headers,
        json={"revision": revision, "replace_all": True, "changes": replacement},
    )
    assert accepted.status_code == 200, accepted.text
    assert replacement["token"] not in accepted.text
    with SessionLocal() as db:
        stored = db.scalar(select(UserSecret).where(UserSecret.user_id == user.id))
        assert (
            stored is not None
            and CredentialEnvelope.decrypt(settings, stored)["token"] == replacement["token"]
        )


def test_connection_save_reports_failed_health_check_as_a_distinct_outcome(
    client, make_user, monkeypatch
):
    from app import api
    from app.services.demo import DEMO_CONNECTION_CREDENTIALS
    from app.services.secrets import SecretStorageError

    user = make_user("connection.health.failure@example.gov")
    web_login(client, user.email, USER_PASSWORD)
    credentials = DEMO_CONNECTION_CREDENTIALS["mss"]

    def fail_test(*args, **kwargs):
        raise SecretStorageError("synthetic untrusted failure")

    monkeypatch.setattr(api, "test_user_connection", fail_test)
    response = client.put(
        f"{API}/connections/mss", headers=csrf_headers(client), json={"changes": credentials}
    )
    assert response.status_code == 503
    assert "credentials were saved" in response.json()["detail"]
    assert credentials["token"] not in response.text
    assert "synthetic untrusted failure" not in response.text
    with SessionLocal() as db:
        assert db.scalar(select(UserSecret.id).where(UserSecret.user_id == user.id))


def test_mss_connection_without_dataset_remains_untested(client, make_user) -> None:
    user = make_user("mss.cluster@example.gov")
    web_login(client, user.email, USER_PASSWORD)
    endpoint = f"{API}/connections/mss"
    headers = csrf_headers(client)
    response = client.put(
        endpoint,
        headers=headers,
        json={"changes": {"endpoint": "https://mss.example", "token": MSS_TOKEN}},
    )
    assert response.status_code == 200, response.text
    status = client.post(f"{endpoint}/test", headers=headers)
    assert status.status_code == 200
    assert status.json()["status"] == "untested"
    assert "default dataset RID" in status.text
    with SessionLocal() as db:
        stored = db.scalar(
            select(UserSecret).where(
                UserSecret.user_id == user.id,
                UserSecret.provider == "mss",
            )
        )
        assert stored is not None
        assert stored.validation_status == "untested"
        assert stored.validated_at is not None


def test_connection_missing_unknown_and_stale_mutations_fail_closed(client, make_user):
    user = make_user("connection.scoped@example.gov")
    web_login(client, user.email, USER_PASSWORD)
    headers = csrf_headers(client)
    root = f"{API}/connections"
    assert client.put(f"{root}/unknown", headers=headers, json={}).status_code == 404
    assert client.delete(f"{root}/mss", headers=headers).status_code == 200
    assert client.post(f"{root}/mss/test", headers=headers).status_code in {404, 422}
    assert (
        client.put(f"{root}/mss", headers=headers, json={"clear_fields": ["branch"]}).status_code
        == 422
    )
    saved = client.put(
        f"{root}/mss",
        headers=headers,
        json={
            "changes": {"endpoint": "https://mss.example", "token": MSS_TOKEN},
        },
    )
    assert saved.status_code == 200
    assert (
        client.put(
            f"{root}/mss",
            headers=headers,
            json={"revision": "old", "changes": {"branch": "different"}},
        ).status_code
        == 409
    )
