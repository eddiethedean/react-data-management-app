"""API-token secret storage and HTMX UI coverage for Hedron."""

from __future__ import annotations

import pytest
from hedron.testing import assert_fragment_body, assert_html_contains
from sqlalchemy import func, select

from app.config import get_settings
from app.database import SessionLocal
from app.models import ApiTokenKeyUsage, DatabricksComputeAttempt, User, UserSecret, utcnow
from app.services.secrets import (
    SecretStorageError,
    decrypt_user_credentials_for_run,
    decrypt_user_secret_for_run,
    store_user_credentials,
)
from tests.helpers import (
    MSS_TOKEN,
    USER_PASSWORD,
    as_adapter,
    csrf_from,
    web_login,
)


def test_secret_slots_render_and_htmx_never_reveals_token(client, htmx, make_user) -> None:
    user = make_user("secrets.htmx@example.gov")
    web_login(client, user.email, USER_PASSWORD)
    # Seed cookies onto the HTMX client
    for key, value in client.cookies.items():
        htmx.cookies.set(key, value)

    security = htmx.get("/security")
    assert security.status_code == 200
    assert all(label in security.text for label in ("MSS", "MCS-COP", "PostgreSQL"))
    assert "Analytics API" not in security.text
    assert 'id="postgres-host"' in security.text
    assert 'id="postgres-username"' in security.text
    assert 'id="postgres-password"' in security.text
    assert 'id="mcscop-endpoint"' in security.text
    assert 'id="mss-token"' in security.text

    rejected = client.post(
        "/security/secrets/mss",
        data={"token": MSS_TOKEN},
    )
    assert rejected.status_code == 403

    csrf = csrf_from(security.text)
    saved = htmx.post(
        "/security/secrets/mss",
        data={
            "csrf_token": csrf,
            "endpoint": "https://mss.example",
            "token": MSS_TOKEN,
        },
        headers={"HX-Target": "#secret-slot-mss"},
    )
    adapter = as_adapter(saved)
    assert_fragment_body(adapter, contains="secret-slot-mss")
    assert_html_contains(adapter, "Configured")
    assert MSS_TOKEN not in saved.text
    assert "ciphertext" not in saved.text
    assert saved.text.count('id="connection-status-list"') == 1
    stored_mss = select(UserSecret.id).where(
        UserSecret.user_id == user.id, UserSecret.provider == "mss"
    )
    with SessionLocal() as db:
        assert db.scalar(stored_mss) is not None

    deleted = htmx.post(
        "/security/secrets/mss/delete",
        data={"csrf_token": csrf_from(htmx.get("/security").text)},
        headers={"HX-Target": "#secret-slot-mss"},
    )
    assert_fragment_body(as_adapter(deleted), contains="secret-slot-mss")
    assert MSS_TOKEN not in deleted.text
    assert ">Not configured<" in deleted.text
    assert ">Configured<" not in deleted.text
    with SessionLocal() as db:
        assert db.scalar(stored_mss) is None


def test_postgres_credentials_are_saved_tested_and_available_at_run_boundary(
    client, make_user
) -> None:
    user = make_user("postgres.credentials@example.gov")
    web_login(client, user.email, USER_PASSWORD)
    page = client.get("/security")
    credentials = {
        "host": "warehouse.internal.example",
        "port": "5432",
        "database": "readiness",
        "username": "relay_service",
        "password": "database-password-42!",
        "sslmode": "verify-full",
        "connect_timeout": "10",
        "application_name": "data-mover",
    }

    incomplete = client.post(
        "/security/secrets/postgres",
        data={"csrf_token": csrf_from(page.text), "host": credentials["host"]},
    )
    assert incomplete.status_code == 400
    assert "Port is required" in incomplete.text

    saved = client.post(
        "/security/secrets/postgres",
        data={"csrf_token": csrf_from(page.text), **credentials},
        headers={
            "HX-Request": "true",
            "HX-Target": "secret-slot-postgres",
            "Accept": "text/html",
        },
    )
    assert saved.status_code == 200
    assert "PostgreSQL credentials saved" in saved.text

    with SessionLocal() as db:
        owner = db.get(User, user.id)
        stored = db.scalar(
            select(UserSecret).where(
                UserSecret.user_id == user.id,
                UserSecret.provider == "postgres",
            )
        )
        assert owner is not None and stored is not None
        assert credentials["password"] not in stored.ciphertext
        assert credentials["host"] not in stored.ciphertext
        assert stored.validation_status == "connected"
        assert stored.validated_at is not None
        assert "Emulated connection only" in stored.validation_message
        assert (
            decrypt_user_credentials_for_run(
                db,
                get_settings(),
                user=owner,
                provider="postgres",
            )
            == credentials
        )
        assert (
            decrypt_user_secret_for_run(
                db,
                get_settings(),
                user=owner,
                provider="postgres",
            )
            == credentials["password"]
        )


def test_unchanged_connection_is_not_reencrypted_or_retested(
    client, make_user, monkeypatch
) -> None:
    import app.ui.routes.security as security_routes

    user = make_user("unchanged.credentials@example.gov")
    web_login(client, user.email, USER_PASSWORD)
    credentials = {
        "host": "warehouse.internal.example",
        "port": "5432",
        "database": "readiness",
        "username": "relay_service",
        "password": "database-password-42!",
        "sslmode": "verify-full",
        "connect_timeout": "10",
        "application_name": "data-mover",
    }
    original_test = security_routes.test_user_connection
    calls = 0

    def counted_test(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original_test(*args, **kwargs)

    monkeypatch.setattr(security_routes, "test_user_connection", counted_test)
    page = client.get("/security")
    first = client.post(
        "/security/secrets/postgres",
        data={"csrf_token": csrf_from(page.text), **credentials},
        headers={"HX-Request": "true", "HX-Target": "secret-slot-postgres"},
    )
    assert first.status_code == 200
    assert calls == 1
    with SessionLocal() as db:
        stored = db.scalar(
            select(UserSecret).where(
                UserSecret.user_id == user.id,
                UserSecret.provider == "postgres",
            )
        )
        assert stored is not None
        original_ciphertext = stored.ciphertext
        original_updated_at = stored.updated_at
        original_validated_at = stored.validated_at

    unchanged = client.post(
        "/security/secrets/postgres",
        data={"csrf_token": csrf_from(page.text), **credentials},
        headers={"HX-Request": "true", "HX-Target": "secret-slot-postgres"},
    )
    assert unchanged.status_code == 200
    assert "No credential changes detected" in unchanged.text
    assert calls == 1
    with SessionLocal() as db:
        stored = db.scalar(
            select(UserSecret).where(
                UserSecret.user_id == user.id,
                UserSecret.provider == "postgres",
            )
        )
        assert stored is not None
        assert stored.ciphertext == original_ciphertext
        assert stored.updated_at == original_updated_at
        assert stored.validated_at == original_validated_at

    changed = client.post(
        "/security/secrets/postgres",
        data={
            "csrf_token": csrf_from(page.text),
            **credentials,
            "password": "replacement-database-password-43!",
        },
        headers={"HX-Request": "true", "HX-Target": "secret-slot-postgres"},
    )
    assert changed.status_code == 200
    assert calls == 2
    with SessionLocal() as db:
        stored = db.scalar(
            select(UserSecret).where(
                UserSecret.user_id == user.id,
                UserSecret.provider == "postgres",
            )
        )
        assert stored is not None
        assert stored.ciphertext != original_ciphertext
        assert stored.validation_status == "connected"


def test_mss_connection_without_dataset_remains_untested(client, make_user) -> None:
    user = make_user("mss.cluster@example.gov")
    web_login(client, user.email, USER_PASSWORD)
    page = client.get("/security")
    saved = client.post(
        "/security/secrets/mss",
        data={
            "csrf_token": csrf_from(page.text),
            "endpoint": "https://mss.example",
            "token": MSS_TOKEN,
        },
    )
    assert saved.status_code == 303

    status_page = client.get("/security")
    assert "Connection status" in status_page.text
    assert "Palantir Foundry" in status_page.text
    assert "Wake cluster" not in status_page.text

    retested = client.post(
        "/security/secrets/mss/test",
        data={"csrf_token": csrf_from(status_page.text)},
        headers={
            "HX-Request": "true",
            "HX-Target": "connection-status-list",
            "Accept": "text/html",
        },
    )
    assert retested.status_code == 200
    assert "Needs setup" in retested.text
    assert "default dataset RID" in retested.text
    assert 'id="security-activity"' not in retested.text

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


def test_databricks_startup_history_is_owner_scoped(client, make_user) -> None:
    owner = make_user("databricks.audit.owner@example.gov")
    other = make_user("databricks.audit.other@example.gov")
    now = utcnow()
    with SessionLocal() as db:
        active_attempt = DatabricksComputeAttempt(
            user_id=owner.id,
            workspace_id="owner-workspace",
            compute_key="d" * 64,
            active_key="d" * 64,
            compute_kind="warehouse",
            compute_id="active-owner-warehouse",
            connection_generation="owner-generation",
            status="starting",
            last_state="STARTING",
            poll_count=1,
            requested_at=now,
            deadline_at=now,
            next_poll_at=now,
        )
        db.add_all(
            [
                DatabricksComputeAttempt(
                    user_id=owner.id,
                    workspace_id="owner-workspace",
                    compute_key="a" * 64,
                    compute_kind="warehouse",
                    compute_id="owner-warehouse-id",
                    connection_generation="owner-generation",
                    status="failed",
                    last_state="STOPPED",
                    poll_count=3,
                    requested_at=now,
                    deadline_at=now,
                    next_poll_at=now,
                    error_code="compute_start_failed",
                ),
                DatabricksComputeAttempt(
                    user_id=other.id,
                    workspace_id="other-workspace",
                    compute_key="b" * 64,
                    compute_kind="classic_cluster",
                    compute_id="other-private-cluster-id",
                    connection_generation="other-generation",
                    status="ready",
                    last_state="RUNNING",
                    poll_count=2,
                    requested_at=now,
                    deadline_at=now,
                    next_poll_at=now,
                ),
                active_attempt,
            ]
        )
        db.commit()
        active_attempt_id = active_attempt.id

    web_login(client, owner.email, USER_PASSWORD)
    response = client.get("/security")

    assert response.status_code == 200
    assert "Databricks startup history" in response.text
    assert "owner-warehouse-id" in response.text
    assert "other-private-cluster-id" not in response.text
    assert "Stop readiness checks" in response.text

    stopped = client.post(
        f"/security/secrets/databricks/start/{active_attempt_id}/cancel",
        data={"csrf_token": csrf_from(response.text)},
        headers={
            "HX-Request": "true",
            "HX-Target": "connection-status-list",
            "Accept": "text/html",
        },
    )
    assert stopped.status_code == 200
    assert "Databricks compute was not stopped" in stopped.text
    assert "Resume readiness checks" in stopped.text
    assert "other-private-cluster-id" not in stopped.text
    with SessionLocal() as db:
        saved = db.get(DatabricksComputeAttempt, active_attempt_id)
        assert saved is not None
        assert saved.status == "cancelled"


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


def test_native_connection_test_failure_stays_visible_with_status_and_reference(
    client, make_user, monkeypatch
) -> None:
    user = make_user("native.connection.failure@example.gov")
    web_login(client, user.email, USER_PASSWORD)
    page = client.get("/security")
    client.post(
        "/security/secrets/mss",
        data={
            "csrf_token": csrf_from(page.text),
            "endpoint": "https://mss.example",
            "token": MSS_TOKEN,
        },
    )

    def fail_connection(*args, **kwargs):
        raise SecretStorageError("credential storage is unavailable")

    monkeypatch.setattr("app.ui.routes.security.test_user_connection", fail_connection)
    response = client.post(
        "/security/secrets/mss/test",
        data={"csrf_token": csrf_from(client.get("/security").text)},
    )

    assert response.status_code == 503
    assert "connection test could not be completed" in response.text.casefold()
    assert "MSS:" in response.text
    assert "ref-" in response.text
    fragment = client.post(
        "/security/secrets/mss/test",
        data={"csrf_token": csrf_from(client.get("/security").text)},
        headers={"HX-Request": "true", "HX-Target": "connection-status-list"},
    )
    assert fragment.status_code == 503
    assert 'data-feedback-scope="connection-health:mss"' in fragment.text
    assert "MSS:" in fragment.text


def test_mcscop_credentials_are_saved_tested_and_available_at_run_boundary(
    client, make_user
) -> None:
    user = make_user("mcscop.credentials@example.gov")
    web_login(client, user.email, USER_PASSWORD)
    page = client.get("/security")
    credentials = {
        "endpoint": "https://mcscop.example",
        "token": "mcscop-secret-token-value-123456",
        "dataset_rid": "ri.foundry.main.dataset.demo-destination",
        "branch": "master",
        "ca_profile": "system",
    }

    saved = client.post(
        "/security/secrets/mcscop",
        data={"csrf_token": csrf_from(page.text), **credentials},
        headers={
            "HX-Request": "true",
            "HX-Target": "secret-slot-mcscop",
            "Accept": "text/html",
        },
    )
    assert saved.status_code == 200
    assert "MCS-COP credentials saved" in saved.text

    with SessionLocal() as db:
        owner = db.get(User, user.id)
        stored = db.scalar(
            select(UserSecret).where(
                UserSecret.user_id == user.id,
                UserSecret.provider == "mcscop",
            )
        )
        assert owner is not None and stored is not None
        assert all(value not in stored.ciphertext for value in credentials.values())
        assert stored.validation_status == "connected"
        assert stored.validated_at is not None
        assert (
            decrypt_user_credentials_for_run(
                db,
                get_settings(),
                user=owner,
                provider="mcscop",
            )
            == credentials
        )
        assert (
            decrypt_user_secret_for_run(
                db,
                get_settings(),
                user=owner,
                provider="mcscop",
            )
            == credentials["token"]
        )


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


def test_secret_validation_ownership_and_tampering(client, make_user) -> None:
    first = make_user("first.secret@example.gov")
    second = make_user("second.secret@example.gov")
    web_login(client, first.email, USER_PASSWORD)
    csrf = csrf_from(client.get("/security").text)

    whitespace = client.post(
        "/security/secrets/mss",
        data={
            "csrf_token": csrf,
            "endpoint": "https://mss.example",
            "token": " token-with-whitespace ",
        },
    )
    assert whitespace.status_code == 400
    assert "API tokens must contain" in whitespace.text

    unknown = client.post(
        "/security/secrets/custom",
        data={"csrf_token": csrf, "token": "custom-secret-token"},
    )
    assert unknown.status_code == 422

    saved = client.post(
        "/security/secrets/mss",
        data={
            "csrf_token": csrf,
            "endpoint": "https://mss.example",
            "token": "first-user-mss-token",
        },
    )
    assert saved.status_code == 303

    client.cookies.clear()
    web_login(client, second.email, USER_PASSWORD)
    with SessionLocal() as db:
        assert (
            db.scalar(
                select(func.count()).select_from(UserSecret).where(UserSecret.user_id == second.id)
            )
            == 0
        )
        owner = db.get(User, first.id)
        other = db.get(User, second.id)
        stored = db.scalar(
            select(UserSecret).where(UserSecret.user_id == first.id, UserSecret.provider == "mss")
        )
        assert owner is not None and other is not None and stored is not None
        settings = get_settings()
        with pytest.raises(SecretStorageError):
            decrypt_user_secret_for_run(db, settings, user=other, provider="mss")
        stored.ciphertext = stored.ciphertext[:-4] + "dead"
        db.commit()
        with pytest.raises(SecretStorageError):
            decrypt_user_secret_for_run(db, settings, user=owner, provider="mss")


@pytest.mark.parametrize(
    ("provider", "credentials", "field", "new_value", "retest"),
    [
        (
            "mss",
            {
                "endpoint": "https://mss.example",
                "token": MSS_TOKEN,
                "dataset_rid": "ri.foundry.main.dataset.synthetic",
            },
            "token_expires_at",
            "2030-01-02T12:00",
            False,
        ),
        (
            "mcscop",
            {"endpoint": "https://mcscop.example", "token": MSS_TOKEN},
            "token_expires_at",
            "2030-02-03T13:00",
            False,
        ),
        (
            "postgres",
            {
                "host": "synthetic.postgres.internal",
                "port": "5432",
                "database": "analytics",
                "username": "synthetic-db-user",
                "password": "synthetic-db-password",
                "sslmode": "require",
            },
            "connect_timeout",
            "20",
            True,
        ),
        (
            "databricks",
            {
                "workspace_url": "https://databricks.demo.invalid",
                "token": MSS_TOKEN,
                "compute_kind": "warehouse",
                "compute_id": "synthetic-warehouse",
                "http_path": "sql/1.0/warehouses/synthetic-warehouse",
                "startup_policy": "manual",
            },
            "startup_policy",
            "allow_start",
            False,
        ),
        (
            "databricks",
            {
                "workspace_url": "https://databricks.demo.invalid",
                "token": MSS_TOKEN,
                "compute_kind": "warehouse",
                "compute_id": "synthetic-warehouse",
                "http_path": "sql/1.0/warehouses/synthetic-warehouse",
                "startup_policy": "allow_start",
            },
            "token_expires_at",
            "2030-03-04T14:00",
            False,
        ),
    ],
)
def test_saved_connection_can_edit_one_field_without_reentering_other_values(
    client, make_user, monkeypatch, provider, credentials, field, new_value, retest
) -> None:
    from app.models import AuditEvent
    from app.services.secret_crypto import CredentialEnvelope
    from app.services.secrets import connection_edit_revision

    user = make_user(f"partial.{provider}.{field}@example.gov")
    settings = get_settings()
    with SessionLocal() as db:
        stored = store_user_credentials(
            db, settings, user=user, provider=provider, credentials=credentials
        )
        stored.validation_status = "connected"
        stored.validated_at = utcnow()
        # Explicitly retain the credential revision while simulating validation.
        from sqlalchemy import update

        db.execute(
            update(UserSecret)
            .where(UserSecret.id == stored.id)
            .values(
                validation_status="connected",
                validated_at=stored.validated_at,
                updated_at=stored.updated_at,
            )
        )
        db.commit()
        revision = connection_edit_revision(stored)
        previous = CredentialEnvelope.decrypt(settings, stored)
        previous_validation = stored.validated_at
        usage_count = db.scalar(
            select(func.count())
            .select_from(AuditEvent)
            .where(AuditEvent.event_type == "api_token.used", AuditEvent.actor_user_id == user.id)
        )

    calls = []
    original = __import__(
        "app.ui.routes.security", fromlist=["_test_user_connection_in_thread"]
    )._test_user_connection_in_thread

    def test_connection(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr("app.ui.routes.security._test_user_connection_in_thread", test_connection)

    web_login(client, user.email, USER_PASSWORD)
    page = client.get("/security")
    assert page.status_code == 200
    assert 'name="edit_revision"' in page.text
    assert "•••••••• Saved" in page.text
    assert credentials.get("token", credentials.get("password")) not in page.text
    assert "Save changes" in page.text
    response = client.post(
        f"/security/secrets/{provider}",
        data={"csrf_token": csrf_from(page.text), "edit_revision": revision, field: new_value},
        headers={"HX-Request": "true", "HX-Target": f"secret-slot-{provider}"},
    )
    assert response.status_code == 200
    assert credentials.get("token", credentials.get("password")) not in response.text
    assert len(calls) == int(retest)
    assert (
        "connection settings saved" in response.text
        if not retest
        else "credentials saved" in response.text
    )
    with SessionLocal() as db:
        stored = db.scalar(
            select(UserSecret).where(UserSecret.user_id == user.id, UserSecret.provider == provider)
        )
        assert stored is not None
        current = CredentialEnvelope.decrypt(settings, stored)
        expected = dict(previous)
        expected[field] = new_value + ":00" if field == "token_expires_at" else new_value
        assert current == expected
        if not retest:
            assert stored.validation_status == "connected"
            assert stored.validated_at == previous_validation
            assert (
                db.scalar(
                    select(func.count())
                    .select_from(AuditEvent)
                    .where(
                        AuditEvent.event_type == "api_token.used",
                        AuditEvent.actor_user_id == user.id,
                    )
                )
                == usage_count
            )
        if field == "token_expires_at":
            assert stored.token_expiry_source == "user"
            assert stored.token_expires_at is not None
        assert connection_edit_revision(stored) != revision

    stale = client.post(
        f"/security/secrets/{provider}",
        data={"csrf_token": csrf_from(page.text), "edit_revision": revision, field: new_value},
        headers={"HX-Request": "true", "HX-Target": f"secret-slot-{provider}"},
    )
    assert stale.status_code == 409
    assert "saved connection changed" in stale.text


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


def test_clear_entered_token_expiry_without_retest(client, make_user, monkeypatch) -> None:
    from app.services.secret_crypto import CredentialEnvelope
    from app.services.secrets import connection_edit_revision

    user = make_user("partial.clear.expiry@example.gov")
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
        revision = connection_edit_revision(stored)
    web_login(client, user.email, USER_PASSWORD)
    page = client.get("/security")
    assert 'name="clear_token_expires_at"' in page.text
    monkeypatch.setattr(
        "app.ui.routes.security._test_user_connection_in_thread",
        lambda *args: pytest.fail("unexpected remote test"),
    )
    response = client.post(
        "/security/secrets/mss",
        data={
            "csrf_token": csrf_from(page.text),
            "edit_revision": revision,
            "clear_token_expires_at": "1",
        },
        headers={"HX-Request": "true", "HX-Target": "secret-slot-mss"},
    )
    assert response.status_code == 200
    with SessionLocal() as db:
        stored = db.scalar(
            select(UserSecret).where(UserSecret.user_id == user.id, UserSecret.provider == "mss")
        )
        assert stored is not None and stored.token_expires_at is None
        assert "token_expires_at" not in CredentialEnvelope.decrypt(settings, stored)
        assert CredentialEnvelope.decrypt(settings, stored)["token"] == MSS_TOKEN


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


def test_saved_edit_noop_optional_clear_and_validation_guards(
    client, make_user, monkeypatch
) -> None:
    from app.services.secret_crypto import CredentialEnvelope
    from app.services.secrets import connection_edit_revision, edit_saved_connection

    user = make_user("partial.clear.optional@example.gov")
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
                "dataset_rid": "ri.foundry.main.dataset.synthetic",
                "branch": "custom",
            },
        )
        revision = connection_edit_revision(stored)
        ciphertext = stored.ciphertext
        for changes, clear, message in (
            ({"unknown": "value"}, set(), "Unsupported"),
            ({}, {"token"}, "Only optional"),
            ({}, {"ca_profile"}, "Only optional"),
            ({"dataset_rid": "new"}, {"dataset_rid"}, "not both"),
            ({"token": "x" * 8192}, set(), "too large"),
        ):
            with pytest.raises(ValueError, match=message):
                edit_saved_connection(
                    db,
                    settings,
                    user=user,
                    provider="mss",
                    revision=revision,
                    changes=changes,
                    clear_fields=clear,
                )
            db.rollback()
        assert stored.ciphertext == ciphertext

    web_login(client, user.email, USER_PASSWORD)
    page = client.get("/security")
    assert "Clear saved value" in page.text
    assert "Reset to default" in page.text
    monkeypatch.setattr(
        "app.ui.routes.security._test_user_connection_in_thread",
        lambda *args: pytest.fail("unexpected remote test"),
    )
    unchanged = client.post(
        "/security/secrets/mss",
        data={
            "csrf_token": csrf_from(page.text),
            "edit_revision": revision,
            "endpoint": "",
            "token": "",
            "branch": "",
            "ca_profile": "",
            "dataset_rid": "",
            "token_expires_at": "",
        },
        headers={"HX-Request": "true", "HX-Target": "secret-slot-mss"},
    )
    assert unchanged.status_code == 200
    assert "No credential changes detected" in unchanged.text
    with SessionLocal() as db:
        stored = db.scalar(select(UserSecret).where(UserSecret.user_id == user.id))
        assert stored is not None
        assert connection_edit_revision(stored) == revision
        assert stored.ciphertext == ciphertext
        result = edit_saved_connection(
            db,
            settings,
            user=user,
            provider="mss",
            revision=revision,
            changes={},
            clear_fields={"branch", "dataset_rid"},
        )
        assert result.changed and result.requires_test
        current = CredentialEnvelope.decrypt(settings, result.secret)
        assert current["branch"] == "master"
        assert "dataset_rid" not in current


def test_unreadable_saved_connection_can_only_be_replaced_with_complete_credentials(
    client, make_user
) -> None:
    from sqlalchemy import update

    from app.services.secret_crypto import CredentialEnvelope
    from app.services.secrets import connection_edit_revision

    user = make_user("partial.unreadable@example.gov")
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
    page = client.get("/security")
    assert "Replace entire connection" in page.text
    assert MSS_TOKEN not in page.text
    failure = client.post(
        "/security/secrets/mss",
        data={"csrf_token": csrf_from(page.text), "edit_revision": revision, "branch": "custom"},
        follow_redirects=False,
    )
    assert failure.status_code == 503
    replacement = client.post(
        "/security/secrets/mss",
        data={
            "csrf_token": csrf_from(page.text),
            "edit_revision": revision,
            "replace_all": "1",
            "endpoint": "https://mss.example",
            "token": "synthetic-replacement-token",
        },
        follow_redirects=False,
    )
    assert replacement.status_code == 303
    with SessionLocal() as db:
        stored = db.scalar(select(UserSecret).where(UserSecret.user_id == user.id))
        assert stored is not None
        assert (
            CredentialEnvelope.decrypt(settings, stored)["token"] == "synthetic-replacement-token"
        )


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


def test_expiry_edit_preserves_intentionally_absent_optional_fields(
    client, make_user, monkeypatch
) -> None:
    from app.services.secret_crypto import CredentialEnvelope
    from app.services.secrets import connection_edit_revision

    user = make_user("partial.omitted.defaults@example.gov")
    settings = get_settings()
    with SessionLocal() as db:
        # The full form historically accepted deliberate blanks rather than storing defaults.
        stored = store_user_credentials(
            db,
            settings,
            user=user,
            provider="mss",
            credentials={
                "endpoint": "https://mss.example",
                "token": MSS_TOKEN,
                "branch": "",
                "ca_profile": "",
            },
        )
        previous = CredentialEnvelope.decrypt(settings, stored)
        assert "branch" not in previous and "ca_profile" not in previous
        revision = connection_edit_revision(stored)
        generation = stored.updated_at
    web_login(client, user.email, USER_PASSWORD)
    page = client.get("/security")
    monkeypatch.setattr(
        "app.ui.routes.security._test_user_connection_in_thread",
        lambda *args: pytest.fail("metadata edit must not retest"),
    )
    response = client.post(
        "/security/secrets/mss",
        data={
            "csrf_token": csrf_from(page.text),
            "edit_revision": revision,
            "token_expires_at": "2030-01-02T12:00",
        },
        headers={"HX-Request": "true", "HX-Target": "secret-slot-mss"},
    )
    assert response.status_code == 200
    with SessionLocal() as db:
        stored = db.scalar(select(UserSecret).where(UserSecret.user_id == user.id))
        assert stored is not None
        assert CredentialEnvelope.decrypt(settings, stored) == {
            **previous,
            "token_expires_at": "2030-01-02T12:00:00",
        }
        assert stored.updated_at == generation
        assert connection_edit_revision(stored) != revision


@pytest.mark.parametrize("source", ["provider", "provider_no_expiry"])
def test_entered_expiry_edit_preserves_authoritative_provider_expiry(
    client, make_user, monkeypatch, source
) -> None:
    from datetime import datetime

    from sqlalchemy import update

    from app.services.secret_crypto import CredentialEnvelope
    from app.services.secrets import connection_edit_revision

    user = make_user(f"partial.expiry.{source}@example.gov")
    settings = get_settings()
    reported_date = datetime(2030, 1, 1) if source == "provider" else None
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
                "token_expires_at": "2031-01-02T12:00",
            },
        )
        db.execute(
            update(UserSecret)
            .where(UserSecret.id == stored.id)
            .values(
                token_expiry_source=source,
                token_expires_at=reported_date,
                updated_at=stored.updated_at,
            )
        )
        db.commit()
        revision = connection_edit_revision(stored)
        generation = stored.updated_at
    web_login(client, user.email, USER_PASSWORD)
    page = client.get("/security")
    monkeypatch.setattr(
        "app.ui.routes.security._test_user_connection_in_thread",
        lambda *args: pytest.fail("unexpected remote test"),
    )
    for change in ({"token_expires_at": "2032-01-02T12:00"}, {"clear_token_expires_at": "1"}):
        response = client.post(
            "/security/secrets/databricks",
            data={
                "csrf_token": csrf_from(page.text),
                "edit_revision": revision,
                **change,
            },
            headers={"HX-Request": "true", "HX-Target": "secret-slot-databricks"},
        )
        assert response.status_code == 200
        with SessionLocal() as db:
            stored = db.scalar(select(UserSecret).where(UserSecret.user_id == user.id))
            assert stored is not None
            assert stored.token_expiry_source == source
            assert stored.token_expires_at == reported_date
            assert stored.updated_at == generation
            assert connection_edit_revision(stored) != revision
            revision = connection_edit_revision(stored)
            if "token_expires_at" in change:
                assert "Saved entered date: 2032-01-02 12:00 UTC" in response.text
                assert (
                    CredentialEnvelope.decrypt(settings, stored)["token_expires_at"]
                    == "2032-01-02T12:00:00"
                )
            else:
                assert "token_expires_at" not in CredentialEnvelope.decrypt(settings, stored)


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


@pytest.mark.parametrize("htmx_requested", [False, True])
@pytest.mark.parametrize(
    "access_app", ["sqlite", pytest.param("postgres", marks=pytest.mark.postgres)], indirect=True
)
def test_connection_validation_preserves_safe_draft_for_credential_reentry(
    client, make_user, monkeypatch, htmx_requested
) -> None:
    from app.services.secret_crypto import CredentialEnvelope
    from app.services.secrets import connection_edit_revision

    user = make_user(f"draft.recovery.{htmx_requested}@example.gov")
    settings = get_settings()
    password = "synthetic-saved-db-password"
    with SessionLocal() as db:
        stored = store_user_credentials(
            db,
            settings,
            user=user,
            provider="postgres",
            credentials={
                "host": "db.example",
                "database": "analytics",
                "username": "db-user",
                "password": password,
                "sslmode": "require",
                "connect_timeout": "10",
            },
        )
        revision = connection_edit_revision(stored)
    web_login(client, user.email, USER_PASSWORD)
    page = client.get("/security")
    csrf = csrf_from(page.text)
    headers = {"HX-Request": "true", "HX-Target": "secret-slot-postgres"} if htmx_requested else {}
    calls = []
    import app.ui.routes.security as security_routes

    original = security_routes._test_user_connection_in_thread

    def check(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(security_routes, "_test_user_connection_in_thread", check)
    rejected = client.post(
        "/security/secrets/postgres",
        data={
            "csrf_token": csrf,
            "edit_revision": revision,
            "sslmode": "verify-full",
            "connect_timeout": "30",
        },
        headers=headers,
        follow_redirects=False,
    )
    assert rejected.status_code == 400
    assert "requires re-entering the saved password" in rejected.text
    assert 'value="30"' in _tag_for_id(rejected.text, "postgres-connect_timeout")
    import re

    assert re.search(
        r'<option[^>]*value="verify-full"[^>]*selected|<option[^>]*selected[^>]*value="verify-full"',
        _select_markup(rejected.text, "postgres-sslmode"),
    )
    assert 'value=""' in _tag_for_id(rejected.text, "postgres-password")
    assert password not in rejected.text
    assert not calls
    corrected = client.post(
        "/security/secrets/postgres",
        data={
            "csrf_token": csrf,
            "edit_revision": revision,
            "sslmode": "verify-full",
            "connect_timeout": "30",
            "password": password,
        },
        headers=headers,
        follow_redirects=False,
    )
    assert corrected.status_code == (200 if htmx_requested else 303)
    assert calls == [True]
    with SessionLocal() as db:
        current = db.scalar(select(UserSecret).where(UserSecret.user_id == user.id))
        assert current is not None
        saved = CredentialEnvelope.decrypt(settings, current)
        assert saved["sslmode"] == "verify-full" and saved["connect_timeout"] == "30"


def test_rejected_edit_never_reflects_secret_submission_and_retains_clear_choice(
    client, make_user
) -> None:
    from app.services.secrets import connection_edit_revision

    user = make_user("draft.hidden.secret@example.gov")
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
                "branch": "saved-branch",
            },
        )
        revision = connection_edit_revision(stored)
    web_login(client, user.email, USER_PASSWORD)
    page = client.get("/security")
    new_token = "synthetic-draft-token-never-echo"
    response = client.post(
        "/security/secrets/mss",
        data={
            "csrf_token": csrf_from(page.text),
            "edit_revision": revision,
            "branch": "new-branch",
            "clear_branch": "1",
            "token": new_token,
        },
        headers={"HX-Request": "true", "HX-Target": "secret-slot-mss"},
    )
    assert response.status_code == 400
    assert new_token not in response.text and MSS_TOKEN not in response.text
    assert 'value="new-branch"' in _tag_for_id(response.text, "mss-branch")
    assert "checked" in _tag_for_id(response.text, "mss-branch-clear")
    assert 'value=""' in _tag_for_id(response.text, "mss-token")
    assert "Re-enter any new credential you typed" in response.text


def test_connection_draft_excludes_unapproved_options_and_credential_like_url_values() -> None:
    from app.services.secrets import require_secret_provider
    from app.ui.routes.security import _safe_connection_draft

    settings = get_settings()
    spec = require_secret_provider("mss", settings)
    draft = _safe_connection_draft(
        spec,
        {
            "endpoint": "https://user:synthetic-url-secret@example.test",
            "token": "synthetic-user-entered-token",
            "dataset_rid": "synthetic-user-entered-token",
            "branch": "candidate-branch",
            "ca_profile": "unsupported-profile",
        },
    )
    assert draft["branch"] == "candidate-branch"
    assert not {"endpoint", "token", "dataset_rid", "ca_profile"}.intersection(draft)
