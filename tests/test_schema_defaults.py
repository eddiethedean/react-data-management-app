from __future__ import annotations

import json
import re
from collections.abc import Iterable
from pathlib import Path
from typing import cast

import pytest
from alembic import command
from sqlalchemy import URL, create_engine, inspect, text
from sqlalchemy.orm import Session

from app.api import _run_dto
from app.connectors.locators import postgres_table
from app.models import PipelineRun, User, utcnow
from app.schema import alembic_config, assert_schema_current, current_revision, head_revision
from app.services.pipeline_runs import (
    reconciliation_review_pending,
    record_reconciliation_review,
    require_destination_reconciled,
)


def test_alembic_revision_ids_fit_version_table_limit() -> None:
    versions_dir = Path(__file__).parents[1] / "migrations" / "versions"
    for migration in versions_dir.glob("*.py"):
        if migration.name == "__init__.py":
            continue
        match = re.search(
            r"^revision = [\"\']([^\"\']+)[\"\']$",
            migration.read_text(),
            flags=re.MULTILINE,
        )
        assert match is not None, migration
        assert len(match.group(1)) <= 32, migration


def test_schema_check_rejects_empty_and_outdated_databases(tmp_path) -> None:
    database_url = f"sqlite:///{tmp_path / 'startup.db'}"
    config = alembic_config(database_url)
    engine = create_engine(database_url)
    try:
        with pytest.raises(RuntimeError, match="no Alembic revision"):
            assert_schema_current(engine)

        command.upgrade(config, "0001_initial_schema")
        with pytest.raises(RuntimeError, match="schema is at 0001_initial_schema"):
            assert_schema_current(engine)

        command.upgrade(config, "head")
        assert_schema_current(engine)
        assert current_revision(engine) == head_revision()
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "backend", ["sqlite", pytest.param("postgres", marks=pytest.mark.postgres)]
)
def test_upgrade_restores_reconciliation_for_misclassified_publications(
    backend, request, tmp_path
) -> None:
    if backend == "postgres":
        dsn = request.getfixturevalue("postgresql").dsn()
        url = URL.create(
            "postgresql+psycopg",
            username=dsn["user"],
            host=dsn["host"],
            port=dsn["port"],
            database=dsn["database"],
        )
    else:
        url = URL.create("sqlite", database=str(tmp_path / "publication.db"))

    engine = create_engine(url)
    config = alembic_config(url.render_as_string(hide_password=False))
    before = "0033_diag_matrix_plan"
    command.upgrade(config, before)
    target = postgres_table("public", "historical_transfer")
    finished_at = utcnow()
    verification = {
        "data_impact": "rolled_back",
        "reconciliation_required": False,
        "loaded_rows": 2,
        "report_protocol": {"sqlstate": "08006"},
    }
    guardrail = {
        "outcome": "failed",
        "destination_outcome": "rolled_back",
        "execution_outcome": "completed",
    }
    with Session(engine) as db:
        user = User(email="upgrade@example.gov", email_original="upgrade@example.gov")
        db.add(user)
        db.flush()
        for run_id, code, evidence, locator in (
            ("uncertain", "publish_uncertain", json.dumps(verification), target),
            ("rolled-back", "schema_drift", json.dumps(verification), target),
            (
                "invalid-evidence",
                "publish_uncertain",
                "[]",
                postgres_table("public", "malformed_evidence"),
            ),
        ):
            db.add(
                PipelineRun(
                    id=run_id,
                    user_id=user.id,
                    definition_snapshot_json=json.dumps(
                        {"destination_provider": "postgres", "destination": locator.model_dump()}
                    ),
                    destination_connection_identity="test-destination",
                    status="failed",
                    stage="failed",
                    error_code=code,
                    data_impact="rolled_back",
                    guardrail_json=json.dumps(guardrail),
                    verification_json=evidence,
                    finished_at=finished_at,
                )
            )
        db.commit()
        user_id = user.id

    command.upgrade(config, "head")
    with Session(engine) as db:
        run = db.get(PipelineRun, "uncertain")
        user = db.get(User, user_id)
        assert run is not None and user is not None
        assert run.finished_at == finished_at
        view = _run_dto(run)
        assert view["status"] == "failed_needs_reconciliation"
        assert view["stage"] == "reconcile"
        assert view["data_impact"] == "uncertain"
        assert view["reconciliation_required"] is True
        assert view["retryable"] is False
        assert view["verification"] == {
            **verification,
            "failure_code": "publish_uncertain",
            "data_impact": "uncertain",
            "reconciliation_required": True,
        }
        assert view["guardrail"] == {
            **guardrail,
            "outcome": "reconciliation_required",
            "destination_outcome": "reconciliation_required",
        }
        assert reconciliation_review_pending(run)
        genuinely_rolled_back = db.get(PipelineRun, "rolled-back")
        assert genuinely_rolled_back is not None
        assert genuinely_rolled_back.status == "failed"
        assert genuinely_rolled_back.data_impact == "rolled_back"
        assert genuinely_rolled_back.verification_json == json.dumps(verification)
        assert not reconciliation_review_pending(genuinely_rolled_back)
        invalid_evidence = db.get(PipelineRun, "invalid-evidence")
        assert invalid_evidence is not None and reconciliation_review_pending(invalid_evidence)
        assert json.loads(invalid_evidence.verification_json or "{}")["data_impact"] == "uncertain"
        destination = {
            "user_id": user_id,
            "provider": "postgres",
            "destination": target,
            "connection_identity": "test-destination",
        }
        with pytest.raises(ValueError, match="unresolved transfer outcome"):
            require_destination_reconciled(db, **destination)
        record_reconciliation_review(db, user=user, run_id=run.id)
        require_destination_reconciled(db, **destination)
    engine.dispose()


def test_token_expiry_migration_preserves_credentials_and_defaults_to_unknown(tmp_path) -> None:
    database_url = f"sqlite:///{tmp_path / 'token-expiry.db'}"
    config = alembic_config(database_url)
    command.upgrade(config, "0004_user_api_secrets")
    engine = create_engine(database_url)
    with engine.begin() as connection:
        _insert_user(
            connection, user_id="expiry-user", email="expiry@example.gov", include_color_mode=False
        )
        connection.execute(
            text(
                "INSERT INTO user_secrets (id, user_id, provider, ciphertext, nonce, "
                "encrypted_data_key, key_nonce, master_key_id, created_at, updated_at) "
                "VALUES ('expiry-secret', 'expiry-user', 'mss', 'encrypted-value', 'nonce', "
                "'encrypted-key', 'key-nonce', 'key-id', '2026-10-22', '2026-10-22')"
            )
        )
    command.upgrade(config, "head")
    with engine.connect() as connection:
        row = connection.execute(
            text("SELECT ciphertext, token_expires_at, token_expiry_source FROM user_secrets")
        ).one()
        assert tuple(row) == ("encrypted-value", None, "unknown")
    command.downgrade(config, "0025_remove_email_bcc")
    assert "token_expiry_source" not in {
        column["name"] for column in inspect(engine).get_columns("user_secrets")
    }
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT ciphertext FROM user_secrets")) == "encrypted-value"
    command.upgrade(config, "head")
    engine.dispose()


def _insert_user(connection, *, user_id: str, email: str, include_color_mode: bool) -> None:
    columns = (
        "id, email, email_original, full_name, organization, job_title, phone, status, "
        "failed_login_attempts, security_version, created_at, updated_at"
    )
    values = (
        ":id, :email, :email, '', '', '', '', 'active', 0, 1, "
        "'2026-08-26 00:00:00', '2026-08-26 00:00:00'"
    )
    parameters = {"id": user_id, "email": email}
    if include_color_mode:
        columns += ", preferred_color_mode"
        values += ", 'light'"
    connection.execute(text(f"INSERT INTO users ({columns}) VALUES ({values})"), parameters)


def test_color_mode_migrations_preserve_existing_user_choice(tmp_path) -> None:
    database_url = f"sqlite:///{tmp_path / 'color-mode.db'}"
    config = alembic_config(database_url)
    command.upgrade(config, "0011_user_color_mode")
    engine = create_engine(database_url)

    with engine.begin() as connection:
        _insert_user(
            connection,
            user_id="existing-user",
            email="existing@example.gov",
            include_color_mode=True,
        )

    command.upgrade(config, "0034_repair_uncertain_publish")
    with engine.begin() as connection:
        _insert_user(
            connection,
            user_id="dark-user",
            email="dark@example.gov",
            include_color_mode=False,
        )
    command.upgrade(config, "head")

    with engine.begin() as connection:
        _insert_user(
            connection,
            user_id="new-user",
            email="new@example.gov",
            include_color_mode=False,
        )
        rows = cast(
            Iterable[tuple[str, str | None]],
            connection.execute(
                text("SELECT id, preferred_color_mode FROM users ORDER BY id")
            ).all(),
        )
        choices = {row[0]: row[1] for row in rows}

    color_column = next(
        column
        for column in inspect(engine).get_columns("users")
        if column["name"] == "preferred_color_mode"
    )
    assert choices == {"dark-user": "dark", "existing-user": "light", "new-user": "system"}
    assert str(color_column["default"]).strip("()'\"") == "system"

    command.downgrade(config, "0034_repair_uncertain_publish")
    with engine.connect() as connection:
        assert (
            connection.scalar(text("SELECT preferred_color_mode FROM users WHERE id = 'new-user'"))
            == "dark"
        )
    engine.dispose()


def test_email_bcc_migration_removes_unused_column(tmp_path) -> None:
    database_url = f"sqlite:///{tmp_path / 'email-bcc.db'}"
    config = alembic_config(database_url)
    command.upgrade(config, "0024_email_bcc")
    engine = create_engine(database_url)

    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO email_outbox "
                "(id, recipient, subject, body_text, bcc_recipient, created_at, attempts, last_error) "
                "VALUES ('message-1', 'invitee@example.gov', 'Invite', 'Body', "
                "'inviter@example.gov', '2026-10-21 00:00:00', 0, '')"
            )
        )

    command.upgrade(config, "head")
    columns = {column["name"] for column in inspect(engine).get_columns("email_outbox")}
    assert "bcc_recipient" not in columns
    command.downgrade(config, "0024_email_bcc")
    assert "bcc_recipient" in {
        column["name"] for column in inspect(engine).get_columns("email_outbox")
    }
    engine.dispose()


def test_event_sequence_migration_backfills_existing_runs(tmp_path) -> None:
    database_url = f"sqlite:///{tmp_path / 'pipeline-events.db'}"
    config = alembic_config(database_url)
    command.upgrade(config, "0012_dark_color_mode_default")
    engine = create_engine(database_url)

    with engine.begin() as connection:
        _insert_user(
            connection,
            user_id="pipeline-user",
            email="pipeline@example.gov",
            include_color_mode=False,
        )
        connection.execute(
            text(
                """
                INSERT INTO pipeline_runs (
                    id, user_id, definition_snapshot_json, status, stage, attempt, queued_at,
                    source_rows, source_bytes, loaded_rows, loaded_bytes, retryable, created_at,
                    updated_at
                ) VALUES (
                    'run-1', 'pipeline-user', '{}', 'failed', 'failed', 1,
                    '2026-08-26 00:00:00', 0, 0, 0, 0, 0,
                    '2026-08-26 00:00:00', '2026-08-26 00:00:00'
                )
                """
            )
        )
        connection.execute(
            text(
                """
                INSERT INTO pipeline_run_events (
                    id, run_id, sequence, occurred_at, level, stage, message, detail_json
                ) VALUES (
                    'event-1', 'run-1', 7, '2026-08-26 00:00:00', 'info', 'failed', 'old', ''
                )
                """
            )
        )

    command.upgrade(config, "head")

    with engine.begin() as connection:
        next_sequence = connection.scalar(
            text("SELECT next_event_sequence FROM pipeline_runs WHERE id = 'run-1'")
        )
    engine.dispose()

    assert next_sequence == 7


def test_reconciliation_migration_backfills_legacy_verification_facts(tmp_path) -> None:
    database_url = f"sqlite:///{tmp_path / 'pipeline-reconciliation.db'}"
    config = alembic_config(database_url)
    command.upgrade(config, "0017_connection_feedback")
    engine = create_engine(database_url)

    with engine.begin() as connection:
        _insert_user(
            connection,
            user_id="reconciliation-user",
            email="reconciliation@example.gov",
            include_color_mode=False,
        )
        connection.execute(
            text(
                """
                INSERT INTO pipeline_runs (
                    id, user_id, definition_snapshot_json, status, stage, attempt, queued_at,
                    source_rows, source_bytes, loaded_rows, loaded_bytes, error_code,
                    verification_json, retryable, created_at, updated_at
                ) VALUES (
                    :uncertain_id, 'reconciliation-user', '{}', 'failed', 'failed', 1,
                    '2026-08-26 00:00:00', 0, 0, 0, 0, 'publish_uncertain',
                    :uncertain_facts, 0, '2026-08-26 00:00:00', '2026-08-26 00:00:00'
                ), (
                    :safe_id, 'reconciliation-user', '{}', 'failed', 'failed', 1,
                    '2026-08-26 00:00:00', 0, 0, 0, 0, 'schema_drift',
                    :safe_facts, 0, '2026-08-26 00:00:00', '2026-08-26 00:00:00'
                ), (
                    :malformed_id, 'reconciliation-user', '{}', 'failed', 'loading', 1,
                    '2026-08-26 00:00:00', 0, 0, 0, 0, 'internal_error',
                    :malformed_facts, 0, '2026-08-26 00:00:00', '2026-08-26 00:00:00'
                )
                """
            ),
            {
                "uncertain_id": "legacy-uncertain",
                "safe_id": "legacy-safe",
                "safe_facts": '{"data_impact":"unchanged","last_safe_stage":"inspect"}',
                "malformed_id": "legacy-malformed",
                "malformed_facts": "{not-json",
                "uncertain_facts": (
                    '{"data_impact":"uncertain",'
                    '"reconciliation_required":true,"last_safe_stage":"transfer"}'
                ),
            },
        )

    command.upgrade(config, "head")

    with engine.begin() as connection:
        rows = {
            row[0]: row[1:]
            for row in connection.execute(
                text(
                    "SELECT id, last_safe_stage, data_impact, reconciliation_required "
                    "FROM pipeline_runs ORDER BY id"
                )
            ).all()
        }
    engine.dispose()

    assert rows["legacy-uncertain"] == ("transfer", "uncertain", True)
    assert rows["legacy-safe"] == ("inspect", "unchanged", False)
    assert rows["legacy-malformed"] == ("unknown", "uncertain", True)


def test_pipeline_locator_fields_support_flexible_values(tmp_path) -> None:
    database_url = f"sqlite:///{tmp_path / 'pipeline-locators.db'}"
    config = alembic_config(database_url)
    command.upgrade(config, "0014_foundry_datasets")
    command.upgrade(config, "head")
    engine = create_engine(database_url)

    columns = {
        column["name"]: column for column in inspect(engine).get_columns("pipeline_definitions")
    }
    engine.dispose()

    for name in (
        "source_dataset",
        "source_schema",
        "source_table",
        "destination_schema",
        "destination_table",
    ):
        assert str(columns[name]["type"]).upper() == "TEXT"


def test_adopt_existing_schema_rejects_unmanaged_incomplete_and_managed_databases(tmp_path) -> None:
    from app.schema import adopt_existing_schema

    url = f"sqlite:///{tmp_path / 'adopt.db'}"
    engine = create_engine(url)
    try:
        with pytest.raises(RuntimeError, match="missing tables"):
            adopt_existing_schema(engine)
        with engine.begin() as db:
            db.execute(text("CREATE TABLE roles (id TEXT PRIMARY KEY)"))
        with pytest.raises(RuntimeError, match="missing tables"):
            adopt_existing_schema(engine)
        assert "alembic_version" not in inspect(engine).get_table_names()
    finally:
        engine.dispose()
    managed_url = f"sqlite:///{tmp_path / 'managed.db'}"
    managed = create_engine(managed_url)
    try:
        command.upgrade(alembic_config(managed_url), "head")
        with pytest.raises(RuntimeError, match="already managed"):
            adopt_existing_schema(managed)
        assert current_revision(managed) == head_revision()
    finally:
        managed.dispose()


@pytest.mark.parametrize(
    ("extra_tables", "message"),
    [
        (["rate_limit_buckets"], "preceding self-registration"),
        (["user_secrets"], "preceding shared rate-limit"),
        (["refresh_token_history"], "only part"),
        (["refresh_token_history", "email_delivery_state"], "without user API secrets"),
        (["api_token_key_usage"], "preceding atomic"),
        (["pipeline_definitions"], "preceding API-token key accounting"),
        (["pipeline_uploads"], "without saved pipelines"),
        (["pipeline_runs"], "without CSV uploads"),
        (["foundry_datasets"], "without pipeline runs"),
        ([], "does not match the baseline schema"),
    ],
)
def test_adopt_existing_schema_refuses_partial_legacy_shapes(
    tmp_path, extra_tables, message
) -> None:
    from app.schema import CORE_TABLES, adopt_existing_schema

    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    try:
        with engine.begin() as db:
            for table in sorted(CORE_TABLES | set(extra_tables)):
                # Synthetic table names only, never a deployment database.
                db.execute(text(f'CREATE TABLE "{table}" (id TEXT PRIMARY KEY)'))
        before = set(inspect(engine).get_table_names())
        with pytest.raises(RuntimeError, match=message):
            adopt_existing_schema(engine)
        assert set(inspect(engine).get_table_names()) == before
        assert current_revision(engine) is None
    finally:
        engine.dispose()


def test_diagnostic_pipeline_origin_backfills_existing_links(access_app):
    from sqlalchemy import select

    from app.config import get_settings
    from app.database import SessionLocal
    from app.models import LiveDiagnosticRun, PipelineDefinition, PipelineRun, User
    from tests.helpers import ADMIN_EMAIL

    with SessionLocal() as db:
        owner = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert owner is not None
        suite = LiveDiagnosticRun(user_id=owner.id, status="succeeded")
        db.add(suite)
        db.flush()
        definition = PipelineDefinition(
            user_id=owner.id,
            name="Historical diagnostic",
            source_provider="csv",
            source_dataset="",
            destination_provider="postgres",
            write_mode="replace",
            diagnostic_suite_id=suite.id,
            diagnostic_check_key="diagnostic.transfer.synthetic",
        )
        db.add(definition)
        db.flush()
        old_child = PipelineRun(
            user_id=owner.id,
            pipeline_definition_id=definition.id,
            definition_snapshot_json="{}",
            status="succeeded",
        )
        ordinary = PipelineRun(user_id=owner.id, definition_snapshot_json="{}", status="succeeded")
        db.add_all([old_child, ordinary])
        db.commit()
        child_id, ordinary_id = old_child.id, ordinary.id
    config = alembic_config(get_settings().database_url)
    command.downgrade(config, "0031_diag_scratch")
    command.upgrade(config, "head")
    with SessionLocal() as db:
        child = db.get(PipelineRun, child_id)
        ordinary = db.get(PipelineRun, ordinary_id)
        assert child is not None and child.is_diagnostic
        assert ordinary is not None and not ordinary.is_diagnostic
