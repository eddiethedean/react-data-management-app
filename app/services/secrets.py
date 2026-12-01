from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from hashlib import sha256
from hmac import compare_digest
from urllib.parse import urlsplit

from fastapi import Request
from sqlalchemy import case, delete, select, update
from sqlalchemy.orm import Session

from app.application.feedback import connection_failure
from app.application.ports import RequestMetadata
from app.config import Settings
from app.connectors.base import ConnectionTester
from app.connectors.errors import ConnectorError, TransferErrorCode
from app.connectors.redaction import redact_text
from app.connectors.registry import connection_tester_for
from app.db_compat import execute_dml, insert_for, supports_returning
from app.domain.token_expiry import TokenExpiry, expiry_from_credentials, parse_expiry_input
from app.logging_config import log_event, safe_exception_traceback
from app.models import (
    ApiTokenKeyUsage,
    DatabricksComputeAttempt,
    PipelineCatalogCache,
    User,
    UserSecret,
    new_id,
    utcnow,
)
from app.services.audit import record_event
from app.services.secret_catalog import (
    SECRET_CATALOG,
    SECRET_PROVIDER_MAP,
    SECRET_PROVIDERS,
)
from app.services.secret_crypto import (
    CredentialEnvelope,
    CredentialEnvelopeError,
)
from app.services.secret_validation import CredentialValidator
from app.services.secrets_types import CredentialField, SecretProvider

__all__ = [
    "CredentialField",
    "SecretProvider",
    "SECRET_PROVIDERS",
    "SECRET_PROVIDER_MAP",
    "SecretStorageError",
    "decrypt_user_credentials_for_run",
    "decrypt_user_secret_for_run",
    "delete_user_secret",
    "list_user_secrets",
    "require_secret_provider",
    "store_user_credentials",
    "store_user_credentials_if_changed",
    "store_user_secret",
    "test_user_connection",
    "decrypt_user_credentials_for_run_with_revision",
]

_FIELD_MAX_BYTES = 8192
log = logging.getLogger(__name__)


class SecretStorageError(CredentialEnvelopeError):
    pass


class ConnectionNotConfiguredError(SecretStorageError):
    """Raised when a connection test has no stored credential bundle."""


class ConnectionEditConflict(ValueError):
    """An edit was submitted for a different revision of the saved connection."""


@dataclass(frozen=True)
class StoredCredentials:
    secret: UserSecret
    changed: bool
    requires_test: bool = True


def connection_edit_revision(secret: UserSecret) -> str:
    # The encrypted envelope changes on every edit, even when the connection's
    # operational generation does not. Return an opaque form fence, not any
    # credential or encryption metadata.
    identity = f"{secret.id}:{secret.updated_at.isoformat(timespec='microseconds')}:{secret.nonce}:{secret.key_nonce}"
    return sha256(identity.encode()).hexdigest()


@dataclass(frozen=True)
class ConnectionEditHints:
    present_fields: frozenset[str]
    startup_policy: str = ""
    readable: bool = True
    entered_expiry: str = ""


def connection_edit_hints(settings: Settings, secret: UserSecret | None) -> ConnectionEditHints:
    """Expose field presence and startup preference only; never return saved credentials."""
    if secret is None:
        return ConnectionEditHints(frozenset())
    try:
        credentials = CredentialEnvelope.decrypt(settings, secret)
    except CredentialEnvelopeError:
        return ConnectionEditHints(frozenset(), readable=False)
    policy = credentials.get("startup_policy", "manual") if secret.provider == "databricks" else ""
    entered_expiry = ""
    if credentials.get("token_expires_at"):
        try:
            entered_expiry = parse_expiry_input(credentials["token_expires_at"]).strftime(
                "%Y-%m-%d %H:%M UTC"
            )
        except ValueError:
            pass
    return ConnectionEditHints(
        frozenset(name for name, value in credentials.items() if value),
        policy if policy in {"manual", "allow_start"} else "",
        entered_expiry=entered_expiry,
    )


def _reserve_master_key_use(db: Session, settings: Settings, key_id: str) -> int:
    values = {"key_id": key_id, "wrap_count": 1, "updated_at": utcnow()}
    statement = (
        insert_for(db, ApiTokenKeyUsage)
        .values(**values)
        .on_conflict_do_update(
            index_elements=[ApiTokenKeyUsage.key_id],
            set_={
                "wrap_count": ApiTokenKeyUsage.wrap_count + 1,
                "updated_at": values["updated_at"],
            },
            where=ApiTokenKeyUsage.wrap_count < settings.api_token_max_wraps_per_key,
        )
    )
    if supports_returning(db):
        count = db.scalar(statement.returning(ApiTokenKeyUsage.wrap_count))
    else:
        result = execute_dml(db, statement)
        if result.rowcount == 0:
            count = None
        else:
            count = db.scalar(
                select(ApiTokenKeyUsage.wrap_count).where(ApiTokenKeyUsage.key_id == key_id)
            )
    if count is None:
        raise SecretStorageError(
            "The active API-token encryption key reached its usage limit; rotate the key."
        )
    return int(count)


def require_secret_provider(provider: str, settings: Settings | None = None) -> SecretProvider:
    specification = SECRET_CATALOG.require(provider)
    if specification.enabled_setting:
        if settings is None:
            from app.connectors.registry import connector_settings

            settings = connector_settings()
        if not getattr(settings, specification.enabled_setting, False):
            raise ValueError("This connection provider is disabled by the operator.")
    return specification


def list_user_secrets(
    db: Session, user: User, settings: Settings | None = None
) -> list[tuple[SecretProvider, UserSecret | None]]:
    if settings is None:
        from app.connectors.registry import connector_settings

        settings = connector_settings()
    stored = {
        secret.provider: secret
        for secret in db.scalars(select(UserSecret).where(UserSecret.user_id == user.id)).all()
    }
    providers = []
    for provider in SECRET_CATALOG.providers:
        if provider.enabled_setting is not None and not getattr(
            settings, provider.enabled_setting, False
        ):
            continue
        if provider.name == "databricks":
            fields = tuple(
                replace(
                    field,
                    options=(
                        ("manual", "allow_start")
                        if settings.pipeline_databricks_startup_contract_verified
                        else ("manual",)
                    ),
                )
                if field.name == "startup_policy"
                else field
                for field in provider.fields
            )
            provider = replace(provider, fields=fields)
        providers.append((provider, stored.get(provider.name)))
    return providers


def store_user_secret(
    db: Session,
    settings: Settings,
    *,
    user: User,
    provider: str,
    token: str,
    request: Request | RequestMetadata | None = None,
) -> UserSecret:
    """Backward-compatible token-only wrapper for API providers."""
    return store_user_credentials(
        db,
        settings,
        user=user,
        provider=provider,
        credentials={"token": token},
        request=request,
    )


def store_user_credentials(
    db: Session,
    settings: Settings,
    *,
    user: User,
    provider: str,
    credentials: Mapping[str, str],
    request: Request | RequestMetadata | None = None,
) -> UserSecret:
    return store_user_credentials_if_changed(
        db,
        settings,
        user=user,
        provider=provider,
        credentials=credentials,
        request=request,
    ).secret


def store_user_credentials_if_changed(
    db: Session,
    settings: Settings,
    *,
    user: User,
    provider: str,
    credentials: Mapping[str, str],
    request: Request | RequestMetadata | None = None,
) -> StoredCredentials:
    """Store a normalized bundle only when its encrypted value would change."""

    specification = require_secret_provider(provider, settings)
    normalized = _validate_credentials(specification, credentials, settings=settings)
    if specification.name == "databricks":
        existing = db.scalar(
            select(UserSecret).where(
                UserSecret.user_id == user.id,
                UserSecret.provider == specification.name,
            )
        )
        if existing is not None:
            try:
                previous = CredentialEnvelope.decrypt(settings, existing)
            except CredentialEnvelopeError:
                normalized["startup_policy"] = "manual"
            else:
                identity_fields = (
                    "workspace_url",
                    "token",
                    "compute_kind",
                    "compute_id",
                    "http_path",
                )
                if any(
                    previous.get(name, "") != normalized.get(name, "") for name in identity_fields
                ):
                    normalized["startup_policy"] = "manual"
    encoded_token = CredentialEnvelope.serialize(normalized)
    if len(encoded_token) > _FIELD_MAX_BYTES:
        raise ValueError("Connection credentials are too large to store.")

    return _store_encrypted_value(
        db,
        settings,
        user=user,
        specification=specification,
        encoded_value=encoded_token,
        expiry=expiry_from_credentials(normalized),
        request=request,
    )


def _store_encrypted_value(
    db: Session,
    settings: Settings,
    *,
    user: User,
    specification: SecretProvider,
    encoded_value: bytes,
    expiry: TokenExpiry,
    request: Request | RequestMetadata | None,
) -> StoredCredentials:
    # The user row is a stable lock target even when this provider has no secret yet.
    # This prevents concurrent first-time writes from racing the unique constraint.
    db.scalar(select(User).where(User.id == user.id).with_for_update())
    stored = db.scalar(
        select(UserSecret).where(
            UserSecret.user_id == user.id, UserSecret.provider == specification.name
        )
    )
    event_type = "api_token.replaced" if stored else "api_token.created"
    if stored is not None:
        try:
            current = CredentialEnvelope.decrypt(settings, stored)
        except CredentialEnvelopeError:
            current = None
        # A local demo upgrade should re-encrypt old v1 records when their
        # owner explicitly saves them, even if the credential value is unchanged.
        migrate_local_key = (
            settings.app_env == "development"
            and settings.is_demo_mode
            and stored.master_key_id == "development-v1"
            and settings.api_token_active_key_id == "development-v2"
        )
        if (
            not migrate_local_key
            and current is not None
            and compare_digest(CredentialEnvelope.serialize(current), encoded_value)
        ):
            db.commit()
            db.refresh(stored)
            return StoredCredentials(secret=stored, changed=False)
    if not stored:
        stored = UserSecret(id=new_id(), user_id=user.id, provider=specification.name)
        db.add(stored)

    key_id = settings.api_token_active_key_id
    with db.no_autoflush:
        _reserve_master_key_use(db, settings, key_id)
    envelope = CredentialEnvelope.encrypt(
        settings,
        user_id=user.id,
        secret_id=stored.id,
        provider=specification.name,
        plaintext=encoded_value,
        key_id=key_id,
    )
    stored.ciphertext = envelope.ciphertext
    stored.nonce = envelope.nonce
    stored.encrypted_data_key = envelope.encrypted_data_key
    stored.key_nonce = envelope.key_nonce
    stored.master_key_id = envelope.master_key_id
    stored.token_expires_at = expiry.expires_at
    stored.token_expiry_source = expiry.source
    stored.updated_at = utcnow()
    stored.validation_status = "untested"
    stored.validated_at = None
    stored.validation_check_id = None
    stored.validation_mode = "untested"
    stored.validation_scope = ""
    stored.validation_code = "connection_saved_untested"
    stored.validation_reference = ""
    stored.validation_message = "Saved. Connection check pending."
    stored.runtime_status = ""
    stored.runtime_updated_at = None
    if specification.name == "databricks":
        _invalidate_databricks_compute_attempts(db, user.id)
    db.execute(
        delete(PipelineCatalogCache).where(
            PipelineCatalogCache.user_id == user.id,
            PipelineCatalogCache.provider == specification.name,
        )
    )
    record_event(
        db,
        event_type,
        request=request,
        actor=user,
        target=user,
        detail={"provider": specification.name},
    )
    db.commit()
    db.refresh(stored)
    return StoredCredentials(secret=stored, changed=True)


def edit_saved_connection(
    db: Session,
    settings: Settings,
    *,
    user: User,
    provider: str,
    revision: str,
    changes: Mapping[str, str],
    clear_fields: set[str],
    replace_all: bool = False,
    request: Request | RequestMetadata | None = None,
) -> StoredCredentials:
    """Merge an owner-scoped edit without disclosing or using the retained secrets."""
    specification = require_secret_provider(provider, settings)
    fields = {field.name: field for field in specification.fields}
    if set(changes) - fields.keys() or clear_fields - fields.keys():
        raise ValueError("Unsupported connection fields were submitted.")
    if any(fields[name].required or fields[name].options for name in clear_fields):
        raise ValueError("Only optional text or date fields can be cleared.")
    if clear_fields.intersection(changes):
        raise ValueError("Enter a new value or clear the saved value, not both.")

    db.scalar(select(User.id).where(User.id == user.id).with_for_update())
    stored = db.scalar(
        select(UserSecret)
        .where(UserSecret.user_id == user.id, UserSecret.provider == specification.name)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if stored is None or connection_edit_revision(stored) != revision:
        raise ConnectionEditConflict(
            "The saved connection changed. Review the current form and submit again."
        )
    try:
        previous = CredentialEnvelope.decrypt(settings, stored)
    except CredentialEnvelopeError as exc:
        if not replace_all:
            raise SecretStorageError("The saved connection could not be read.") from exc
        previous = {}
    # A stored optional field can intentionally be absent. Pass an explicit
    # blank for those fields so validation cannot reintroduce their form defaults.
    retained = {
        name: previous.get(name, field.default if field.required else "")
        for name, field in fields.items()
    }
    merged = dict(changes) if replace_all else {**retained, **previous, **changes}
    for name in clear_fields:
        merged[name] = fields[name].default
    if (
        "token" in changes
        and changes["token"] != previous.get("token")
        and "token_expires_at" not in changes
    ):
        # An entered expiry belongs to the old token, not its replacement.
        merged.pop("token_expires_at", None)
    if specification.name == "databricks":
        if (
            not settings.pipeline_databricks_startup_contract_verified
            and changes.get("startup_policy") != "allow_start"
        ):
            merged["startup_policy"] = "manual"
    normalized = _validate_credentials(specification, merged, settings=settings)
    origin_changed = bool(
        previous and _changed_authentication_origin(specification.name, previous, normalized)
    )
    trust_changed = bool(
        previous and _changed_transport_trust(specification.name, previous, normalized)
    )
    if origin_changed or trust_changed:
        credential_field = "password" if specification.name == "postgres" else "token"
        if not changes.get(credential_field):
            raise ValueError(
                f"Changing the connection server or TLS trust settings requires re-entering the saved {credential_field}."
            )
    if specification.name == "databricks" and any(
        previous.get(name, "") != normalized.get(name, "")
        for name in ("workspace_url", "token", "compute_kind", "compute_id", "http_path")
    ):
        normalized["startup_policy"] = "manual"

    changed_fields = {
        name
        for name in fields
        if (retained.get(name, "") if not replace_all else previous.get(name, ""))
        != normalized.get(name, "")
    }
    migrate_local_key = (
        settings.app_env == "development"
        and settings.is_demo_mode
        and stored.master_key_id == "development-v1"
        and settings.api_token_active_key_id == "development-v2"
    )
    if not changed_fields and not migrate_local_key:
        db.commit()
        return StoredCredentials(stored, False, False)
    requires_test = bool(changed_fields - {"startup_policy", "token_expires_at"})
    operational_change = requires_test or "startup_policy" in changed_fields
    generation = (
        max(utcnow(), stored.updated_at + timedelta(microseconds=1))
        if operational_change
        else stored.updated_at
    )
    encoded = CredentialEnvelope.serialize(normalized)
    if len(encoded) > _FIELD_MAX_BYTES:
        raise ValueError("Connection credentials are too large to store.")
    key_id = settings.api_token_active_key_id
    _reserve_master_key_use(db, settings, key_id)
    envelope = CredentialEnvelope.encrypt(
        settings,
        user_id=user.id,
        secret_id=stored.id,
        provider=specification.name,
        plaintext=encoded,
        key_id=key_id,
    )
    values = {
        "ciphertext": envelope.ciphertext,
        "nonce": envelope.nonce,
        "encrypted_data_key": envelope.encrypted_data_key,
        "key_nonce": envelope.key_nonce,
        "master_key_id": envelope.master_key_id,
        "updated_at": generation,
    }
    if operational_change:
        values["validation_check_id"] = None
    if requires_test or "token_expires_at" in changed_fields:
        expiry = expiry_from_credentials(normalized)
        same_token = (
            not origin_changed
            and previous.get("token") == normalized.get("token")
            and not replace_all
        )
        if same_token:
            # Preserve authoritative information, including a provider result
            # arriving from a concurrent check of this same token.
            provider_expiry = UserSecret.token_expiry_source.in_(("provider", "provider_no_expiry"))
            values.update(
                token_expires_at=case(
                    (provider_expiry, UserSecret.token_expires_at), else_=expiry.expires_at
                ),
                token_expiry_source=case(
                    (provider_expiry, UserSecret.token_expiry_source), else_=expiry.source
                ),
            )
        else:
            values.update(token_expires_at=expiry.expires_at, token_expiry_source=expiry.source)
    if requires_test:
        values.update(
            validation_status="untested",
            validated_at=None,
            validation_mode="untested",
            validation_scope="",
            validation_code="connection_saved_untested",
            validation_reference="",
            validation_message="Saved. Connection check pending.",
            runtime_status="",
            runtime_updated_at=None,
        )
    elif (
        operational_change
        and specification.name == "databricks"
        and stored.runtime_status == "STARTING"
    ):
        values.update(runtime_status="", runtime_updated_at=None)
    result = execute_dml(
        db,
        update(UserSecret)
        .where(
            UserSecret.id == stored.id,
            UserSecret.user_id == user.id,
            UserSecret.updated_at == stored.updated_at,
            UserSecret.nonce == stored.nonce,
            UserSecret.key_nonce == stored.key_nonce,
        )
        .values(**values),
    )
    if result.rowcount != 1:
        db.rollback()
        raise ConnectionEditConflict(
            "The saved connection changed. Review the current form and submit again."
        )
    if operational_change and specification.name == "databricks":
        _invalidate_databricks_compute_attempts(db, user.id)
    if requires_test:
        db.execute(
            delete(PipelineCatalogCache).where(
                PipelineCatalogCache.user_id == user.id,
                PipelineCatalogCache.provider == specification.name,
            )
        )
    record_event(
        db,
        "connection.settings.updated",
        request=request,
        actor=user,
        target=user,
        detail={
            "provider": specification.name,
            "fields": sorted(changed_fields),
            "key_migrated": migrate_local_key,
        },
    )
    db.commit()
    db.refresh(stored)
    return StoredCredentials(stored, True, requires_test)


def _changed_authentication_origin(
    provider: str, previous: Mapping[str, str], updated: Mapping[str, str]
) -> bool:
    """Never forward a hidden retained authentication secret to a different server."""
    if provider == "postgres":
        return (
            previous.get("host", "").casefold(),
            previous.get("port", "5432"),
        ) != (updated.get("host", "").casefold(), updated.get("port", "5432"))
    field = "workspace_url" if provider == "databricks" else "endpoint"

    def origin(value: str) -> tuple[str, str, int | None]:
        parsed = urlsplit(value)
        return (
            parsed.scheme.casefold(),
            (parsed.hostname or "").casefold(),
            parsed.port or {"https": 443, "http": 80}.get(parsed.scheme.casefold()),
        )

    try:
        return origin(previous.get(field, "")) != origin(updated.get(field, ""))
    except ValueError:
        # A malformed legacy origin cannot be assumed to be the same server.
        return True


def _changed_transport_trust(
    provider: str, previous: Mapping[str, str], updated: Mapping[str, str]
) -> bool:
    """A different TLS verification policy requires explicit credential entry."""
    if provider == "postgres":
        return (previous.get("sslmode") or "require") != (updated.get("sslmode") or "require")
    if provider in {"mss", "mcscop"}:
        return (previous.get("ca_profile") or "system") != (updated.get("ca_profile") or "system")
    return False


def test_user_connection(
    db: Session,
    *,
    user: User,
    provider: str,
    settings: Settings,
    request: Request | RequestMetadata | None = None,
    connector_resolver: Callable[[str], ConnectionTester] | None = None,
) -> UserSecret:
    """Decrypt credentials inside this call, test the connector, and persist health."""
    started = time.perf_counter()
    reference_id = _connection_reference(request)
    specification = require_secret_provider(provider, settings)
    try:
        stored = db.scalar(
            select(UserSecret).where(
                UserSecret.user_id == user.id,
                UserSecret.provider == specification.name,
            )
        )
        if stored is None:
            raise ConnectionNotConfiguredError("Configure the connection before testing it.")
        secret_id = stored.id
        credential_revision = stored.updated_at
        credential_nonce = stored.nonce
        credentials = decrypt_user_credentials_for_run(
            db,
            settings,
            user=user,
            provider=provider,
            request=request,
            purpose="connection_test",
        )
    except SecretStorageError as exc:
        log_event(
            log,
            "connection.test.failed",
            outcome="failed",
            error_code=(
                "connection_not_configured"
                if isinstance(exc, ConnectionNotConfiguredError)
                else str(TransferErrorCode.INTERNAL_ERROR)
            ),
            reference_id=reference_id,
            user_id=user.id,
            provider=specification.name,
            operation="test_connection",
            retryable=False,
            exception_type=type(exc).__name__,
            duration_ms=int((time.perf_counter() - started) * 1000),
        )
        raise
    check_id = new_id()
    claim_result = execute_dml(
        db,
        update(UserSecret)
        .where(
            UserSecret.id == secret_id,
            UserSecret.user_id == user.id,
            UserSecret.provider == specification.name,
            UserSecret.updated_at == credential_revision,
        )
        .values(
            updated_at=credential_revision,
            validation_check_id=check_id,
        ),
    )
    db.commit()
    if not claim_result.rowcount:
        log_event(
            log,
            "connection.test.completed",
            outcome="superseded",
            reference_id=reference_id,
            user_id=user.id,
            provider=specification.name,
            operation="test_connection",
            duration_ms=int((time.perf_counter() - started) * 1000),
        )
        db.expire_all()
        current = db.scalar(
            select(UserSecret).where(
                UserSecret.user_id == user.id,
                UserSecret.provider == specification.name,
            )
        )
        if current is None:
            raise ConnectionNotConfiguredError("Configure the connection before testing it.")
        return current

    validation_mode = "emulated" if settings.is_demo_mode else "live"
    validation_scope = (
        "Emulated provider configuration"
        if validation_mode == "emulated"
        else "Provider connectivity and authentication"
    )
    validation_status = "failed"
    validation_code = str(TransferErrorCode.INTERNAL_ERROR)
    validation_message = connection_failure(
        TransferErrorCode.INTERNAL_ERROR,
        reference_id=reference_id,
    ).message[:240]
    runtime_status = ""
    provider_expiry = None
    completed_outcome: str | None = None
    try:
        resolver = connector_resolver or connection_tester_for
        health = resolver(provider).test_connection(credentials)
        validation_status = health.status
        runtime_status = health.runtime_status
        validation_mode = (
            "emulated"
            if settings.is_demo_mode or "emulator" in str(health.server_identity or "").casefold()
            else "live"
        )
        if validation_mode == "live" and health.token_expiry.source in {
            "provider",
            "provider_no_expiry",
        }:
            provider_expiry = health.token_expiry
        validation_scope = (
            "Emulated provider configuration"
            if validation_mode == "emulated"
            else "API-token authentication, compute visibility, and SQL readiness"
            if specification.name == "databricks"
            else "Provider connectivity and authentication"
        )
        validation_message = redact_text(health.message)[:240]
        validation_code = (
            "connection_test_succeeded"
            if health.status == "connected"
            else "connection_test_incomplete"
        )
        completed_outcome = "success" if health.status == "connected" else "incomplete"
    except ConnectorError as exc:
        feedback = connection_failure(
            exc.code,
            reference_id=reference_id,
            message=exc.summary,
        )
        validation_code = str(feedback.code)
        validation_message = feedback.message[:240]
        log_event(
            log,
            "connection.test.failed",
            outcome="failed",
            error_code=str(exc.code),
            reference_id=reference_id,
            user_id=user.id,
            provider=specification.name,
            operation="test_connection",
            retryable=bool(exc.retryable),
            http_status=exc.http_status,
            sqlstate=exc.sqlstate,
            provider_correlation_id=exc.provider_correlation_id,
            duration_ms=int((time.perf_counter() - started) * 1000),
        )
    except Exception as exc:
        feedback = connection_failure(
            TransferErrorCode.INTERNAL_ERROR,
            reference_id=reference_id,
        )
        validation_code = str(feedback.code)
        validation_message = feedback.message[:240]
        log_event(
            log,
            "connection.test.failed",
            outcome="failed",
            error_code=str(TransferErrorCode.INTERNAL_ERROR),
            reference_id=reference_id,
            user_id=user.id,
            provider=specification.name,
            operation="test_connection",
            retryable=False,
            exception_type=type(exc).__name__,
            duration_ms=int((time.perf_counter() - started) * 1000),
            traceback=safe_exception_traceback((type(exc), exc, exc.__traceback__)),
        )
    latency_ms = int((time.perf_counter() - started) * 1000)
    if provider_expiry is None and stored.token_expiry_source == "unknown":
        candidate = expiry_from_credentials(credentials)
        if candidate.source != "unknown":
            provider_expiry = candidate
    if validation_status == "connected" and latency_ms:
        validation_message = f"{validation_message} · {latency_ms} ms"[:240]
    expiry_values = {}
    if provider_expiry is not None:
        if provider_expiry.source in {"provider", "provider_no_expiry"}:
            expiry_values = {
                "token_expires_at": provider_expiry.expires_at,
                "token_expiry_source": provider_expiry.source,
            }
        else:
            # A fallback from the tested envelope must not overwrite an
            # advisory expiry edited while the remote health check was running.
            same_envelope = UserSecret.nonce == credential_nonce
            expiry_values = {
                "token_expires_at": case(
                    (same_envelope, provider_expiry.expires_at),
                    else_=UserSecret.token_expires_at,
                ),
                "token_expiry_source": case(
                    (same_envelope, provider_expiry.source),
                    else_=UserSecret.token_expiry_source,
                ),
            }
    update_result = execute_dml(
        db,
        update(UserSecret)
        .where(
            UserSecret.id == secret_id,
            UserSecret.user_id == user.id,
            UserSecret.provider == specification.name,
            UserSecret.updated_at == credential_revision,
            UserSecret.validation_check_id == check_id,
        )
        .values(
            updated_at=credential_revision,
            validation_check_id=None,
            validation_status=validation_status,
            validated_at=utcnow(),
            validation_mode=validation_mode,
            validation_scope=validation_scope,
            validation_code=validation_code,
            validation_reference=reference_id,
            validation_message=validation_message,
            runtime_status=runtime_status,
            runtime_updated_at=utcnow() if runtime_status else None,
            **expiry_values,
        ),
    )
    db.commit()
    if not update_result.rowcount:
        log_event(
            log,
            "connection.test.completed",
            outcome="superseded",
            reference_id=reference_id,
            user_id=user.id,
            provider=specification.name,
            operation="test_connection",
            duration_ms=int((time.perf_counter() - started) * 1000),
        )
        db.expire_all()
        current = db.scalar(
            select(UserSecret).where(
                UserSecret.user_id == user.id,
                UserSecret.provider == specification.name,
            )
        )
        if current is None:
            raise ConnectionNotConfiguredError("Configure the connection before testing it.")
        return current
    if completed_outcome is not None:
        log_event(
            log,
            "connection.test.completed",
            outcome=completed_outcome,
            reference_id=reference_id,
            user_id=user.id,
            provider=specification.name,
            operation="test_connection",
            duration_ms=int((time.perf_counter() - started) * 1000),
        )
    record_event(
        db,
        "connection.tested",
        request=request,
        actor=user,
        target=user,
        detail={
            "provider": specification.name,
            "status": validation_status,
            "mode": validation_mode,
            "scope": validation_scope,
        },
    )
    db.commit()
    db.expire(stored)
    db.refresh(stored)
    return stored


def _connection_reference(request: Request | RequestMetadata | None) -> str:
    """Use the request correlation ID when available, otherwise mint a safe reference."""

    if isinstance(request, RequestMetadata):
        return request.reference_id or request.request_id or new_id()
    request_id = (
        getattr(getattr(request, "state", None), "support_reference", "") if request else ""
    )
    return request_id or new_id()


def delete_user_secret(
    db: Session,
    *,
    user: User,
    provider: str,
    request: Request | None = None,
    settings: Settings | None = None,
) -> bool:
    specification = require_secret_provider(provider, settings)
    db.scalar(select(User).where(User.id == user.id).with_for_update())
    remove = (
        delete(UserSecret)
        .where(UserSecret.user_id == user.id, UserSecret.provider == specification.name)
        .execution_options(synchronize_session=False)
    )
    if supports_returning(db):
        deleted_id = db.scalar(remove.returning(UserSecret.id))
    else:
        # Capture the id before DELETE — a post-write SELECT cannot see the removed row.
        existing = db.scalar(
            select(UserSecret.id).where(
                UserSecret.user_id == user.id, UserSecret.provider == specification.name
            )
        )
        result = execute_dml(db, remove)
        deleted_id = existing if result.rowcount else None
    if not deleted_id:
        db.rollback()
        return False
    db.execute(
        delete(PipelineCatalogCache).where(
            PipelineCatalogCache.user_id == user.id,
            PipelineCatalogCache.provider == specification.name,
        )
    )
    if specification.name == "databricks":
        _invalidate_databricks_compute_attempts(db, user.id)
    record_event(
        db,
        "api_token.deleted",
        request=request,
        actor=user,
        target=user,
        detail={"provider": specification.name},
    )
    db.commit()
    return True


def decrypt_user_secret_for_run(
    db: Session,
    settings: Settings,
    *,
    user: User,
    provider: str,
    request: Request | RequestMetadata | None = None,
) -> str:
    """Return a provider's primary secret; retained for token-only integrations."""
    credentials = decrypt_user_credentials_for_run(
        db,
        settings,
        user=user,
        provider=provider,
        request=request,
    )
    primary_field = "password" if provider.casefold() in {"postgres", "mongodb"} else "token"
    secret = credentials.get(primary_field)
    if not secret:
        raise SecretStorageError("The stored connection is missing its primary credential.")
    return secret


def decrypt_user_credentials_for_run(
    db: Session,
    settings: Settings,
    *,
    user: User,
    provider: str,
    request: Request | RequestMetadata | None = None,
    purpose: str = "run",
) -> dict[str, str]:
    """Return credentials at an authorized connector boundary; never expose them in a response."""
    credentials, _, _ = decrypt_user_credentials_for_run_with_revision(
        db,
        settings,
        user=user,
        provider=provider,
        request=request,
        purpose=purpose,
    )
    return credentials


def decrypt_user_credentials_for_run_with_revision(
    db: Session,
    settings: Settings,
    *,
    user: User,
    provider: str,
    request: Request | RequestMetadata | None = None,
    purpose: str = "run",
) -> tuple[dict[str, str], str, datetime]:
    """Return credentials and the stored generation they were decrypted from."""
    specification = require_secret_provider(provider, settings)
    stored = db.scalar(
        select(UserSecret).where(
            UserSecret.user_id == user.id, UserSecret.provider == specification.name
        )
    )
    if not stored:
        raise ConnectionNotConfiguredError("The requested connection is not configured.")
    try:
        credentials = CredentialEnvelope.decrypt(settings, stored)
    except CredentialEnvelopeError as exc:
        raise SecretStorageError(str(exc)) from exc
    secret_id = stored.id
    credential_revision = stored.updated_at
    if specification.name == "databricks":
        credentials["connection_generation"] = credential_revision.isoformat(
            timespec="microseconds"
        )
    db.execute(
        update(UserSecret)
        .where(
            UserSecret.id == stored.id,
            UserSecret.updated_at == credential_revision,
        )
        .values(last_used_at=utcnow(), updated_at=credential_revision)
    )
    record_event(
        db,
        "api_token.used",
        request=request,
        actor=user,
        target=user,
        detail={"provider": specification.name, "purpose": purpose},
    )
    db.commit()
    return credentials, secret_id, credential_revision


def _invalidate_databricks_compute_attempts(db: Session, user_id: str) -> None:
    """Credential replacement or deletion revokes outstanding startup consent."""

    now = utcnow()
    db.execute(
        update(DatabricksComputeAttempt)
        .where(
            DatabricksComputeAttempt.user_id == user_id,
            DatabricksComputeAttempt.active_key.is_not(None),
        )
        .values(
            status="stale",
            active_key=None,
            completed_at=now,
            checked_at=now,
            next_poll_at=now,
            lease_token=None,
            lease_expires_at=None,
            error_code="credentials_stale",
            error_summary="The saved Databricks connection changed during compute startup.",
        )
    )


def _validate_credentials(
    specification: SecretProvider,
    credentials: Mapping[str, str],
    *,
    settings: Settings | None = None,
) -> dict[str, str]:
    normalized = CredentialValidator(max_bytes=_FIELD_MAX_BYTES).validate(
        specification, credentials
    )
    if specification.name == "databricks":
        if normalized.get("startup_policy") == "allow_start" and (
            settings is None or not settings.pipeline_databricks_startup_contract_verified
        ):
            raise ValueError(
                "Automatic Databricks startup is disabled until its provider contract is accepted. Choose manual startup."
            )
        from urllib.parse import urlsplit

        parsed = urlsplit(normalized["workspace_url"])
        host = (parsed.hostname or "").casefold().rstrip(".")
        allowed_hosts = settings.allowed_https_hosts if settings is not None else set()
        demo_host = (
            settings is not None and settings.is_demo_mode and host == "databricks.demo.invalid"
        )
        if not demo_host and (not allowed_hosts or host not in allowed_hosts):
            raise ValueError("Workspace host is not approved by the operator.")
        if parsed.port not in {None, 443}:
            raise ValueError("Workspace URL must use the approved HTTPS port.")
        normalized["workspace_url"] = f"https://{host}"
        normalized["http_path"] = normalized["http_path"].strip().strip("/")
    return normalized
