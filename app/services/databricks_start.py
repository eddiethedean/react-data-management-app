"""Durable operator-requested Databricks compute startup."""

from __future__ import annotations

from typing import cast

from sqlalchemy import select, update

from app.application.ports import RequestMetadata
from app.config import Settings
from app.connectors.errors import ConnectorError, TransferErrorCode
from app.connectors.registry import connection_tester_for
from app.database import current_session_factory
from app.models import User, UserSecret, utcnow
from app.services.secrets import SecretStorageError, decrypt_user_credentials_for_run


def start_databricks_compute_in_thread(
    settings: Settings,
    user_id: str,
    request_id: str = "",
    reference_id: str = "",
) -> dict[str, str]:
    """Submit an explicitly requested provider start with an owner-scoped credential."""

    from app.services.audit import record_event
    from app.services.databricks_compute import (
        create_compute_attempt,
        record_start_failure,
        record_start_submission,
        record_start_uncertain,
    )

    with current_session_factory()() as db:
        user = db.get(User, user_id)
        if user is None or not user.is_active:
            raise SecretStorageError("The account is no longer available.")
        credentials = decrypt_user_credentials_for_run(
            db,
            settings,
            user=user,
            provider="databricks",
            request=RequestMetadata(request_id=request_id, reference_id=reference_id),
            purpose="compute_start",
        )
        attempt, created = create_compute_attempt(
            db,
            user=user,
            credentials=credentials,
            settings=settings,
        )
        if not created:
            return {
                "outcome": "already_starting",
                "state": attempt.last_state,
                "kind": attempt.compute_kind,
            }
        db.commit()

        # The attempt is durable before the provider side effect. Re-read the
        # credential revision immediately before starting shared compute.
        with current_session_factory()() as revision_db:
            active_revision = revision_db.scalar(
                select(UserSecret.updated_at).where(
                    UserSecret.user_id == user.id,
                    UserSecret.provider == "databricks",
                )
            )
        active_generation = (
            active_revision.isoformat(timespec="microseconds")
            if active_revision is not None
            else ""
        )
        if active_generation != attempt.connection_generation:
            error = ConnectorError(
                TransferErrorCode.CREDENTIALS_STALE,
                "The Databricks connection changed before compute could be started. Save the connection and try again.",
                retryable=False,
            )
            record_start_failure(db, attempt_id=attempt.id, error=error)
            raise error

        stored = db.scalar(
            select(UserSecret).where(
                UserSecret.user_id == user.id,
                UserSecret.provider == "databricks",
            )
        )
        if stored is not None:
            db.execute(
                update(UserSecret)
                .where(
                    UserSecret.id == stored.id,
                    UserSecret.updated_at == stored.updated_at,
                )
                .values(
                    runtime_status="STARTING",
                    runtime_updated_at=utcnow(),
                    updated_at=stored.updated_at,
                )
            )
            db.commit()
        connector = connection_tester_for("databricks")
        start = getattr(connector, "start_compute", None)
        if not callable(start):
            raise ConnectorError(
                TransferErrorCode.INTERNAL_ERROR,
                "The Databricks connector does not support compute startup.",
                retryable=False,
            )
        try:
            result = cast(dict[str, str], start(credentials))
        except ConnectorError as exc:
            if exc.code in {
                TransferErrorCode.COMPUTE_NOT_READY,
                TransferErrorCode.CONNECTION_TIMEOUT,
                TransferErrorCode.PROVIDER_UNAVAILABLE,
                TransferErrorCode.RATE_LIMITED,
            }:
                record_start_uncertain(db, attempt_id=attempt.id, error=exc)
                return {
                    "outcome": "start_uncertain",
                    "state": attempt.last_state,
                    "kind": attempt.compute_kind,
                }
            record_start_failure(db, attempt_id=attempt.id, error=exc)
            raise
        record_start_submission(
            db,
            attempt_id=attempt.id,
            result=result,
            settings=settings,
        )
        stored = db.scalar(
            select(UserSecret).where(
                UserSecret.user_id == user.id,
                UserSecret.provider == "databricks",
            )
        )
        if stored is not None:
            db.execute(
                update(UserSecret)
                .where(
                    UserSecret.id == stored.id,
                    UserSecret.updated_at == stored.updated_at,
                )
                .values(
                    runtime_status="RUNNING"
                    if result["outcome"] == "already_running"
                    else "STARTING",
                    runtime_updated_at=utcnow(),
                    updated_at=stored.updated_at,
                )
            )
        record_event(
            db,
            "databricks.compute_start_requested",
            request=RequestMetadata(request_id=request_id, reference_id=reference_id),
            actor=user,
            target=user,
            detail={
                "kind": result["kind"],
                "outcome": result["outcome"],
                "compute_id": credentials.get("compute_id", ""),
                "attempt_id": attempt.id,
            },
        )
        db.commit()
        return result
