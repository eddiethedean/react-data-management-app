from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest

from app.config import Settings
from app.database import SessionLocal
from app.domain.locators import DatabricksTableLocator, FoundryUploadLocator, PostgresTableLocator
from app.models import LiveDiagnosticPreview, LiveDiagnosticRun, UserSecret, utcnow
from app.services import diagnostic_scratch as scratch
from app.services.diagnostic_scratch import (
    ScratchApproval,
    _preflight_ready,
    allocate_destination,
    approval_for_endpoint,
    create_resource_intent,
    create_scratch_preview,
    endpoint_fingerprint,
    require_current_preview,
    require_preview_matches_pipeline,
    scratch_approvals,
    transition_resource,
    validate_approved_locator,
    validate_preview_credentials,
)


def _approval(provider: str, namespace: dict[str, str]) -> ScratchApproval:
    return ScratchApproval.model_validate(
        {
            "approval_id": "scratch",
            "provider": provider,
            "endpoint_fingerprint": "a" * 64,
            "namespace": namespace,
            "source_selectors": [],
            "write_modes": ["create"],
            "cleanup": "manual" if provider == "databricks" else "automatic",
        }
    )


def _preview(
    provider: str, target: dict[str, str], source: dict[str, str]
) -> LiveDiagnosticPreview:
    bindings = {
        "source_provider": "csv",
        "source_locator": source,
    }
    return LiveDiagnosticPreview(
        id="preview",
        user_id="admin",
        approval_id="scratch",
        approval_digest="b" * 64,
        scenario_id="csv-smoke-v1",
        submission_key="c" * 36,
        request_digest="d" * 64,
        provider=provider,
        bindings_json=json.dumps(bindings),
        target_locator_json=json.dumps(target),
        resource_identity="e" * 64,
        preflight_json="{}",
        preview_digest="f" * 64,
        status="accepted",
        expires_at=utcnow(),
    )


def test_postgres_new_scratch_target_uses_replace_pipeline_mode() -> None:
    target = {"kind": "postgres_table", "schema": "scratch", "table": "dm_diag_abcd"}
    source = {"fixture_id": "ld3-synthetic-v1", "version": "1"}
    preview = _preview("postgres", target, source)
    locator = PostgresTableLocator.model_validate(target)

    def check(destination, mode="replace"):
        require_preview_matches_pipeline(
            preview,
            approval=_approval("postgres", {"schema": "scratch"}),
            user_id="admin",
            source_provider="csv",
            source_locator=source,
            destination_provider="postgres",
            destination_locator=destination,
            write_mode=mode,
            destination_create=True,
        )

    check(locator)
    with pytest.raises(ValueError, match="write mode"):
        check(locator, "append")
    with pytest.raises(ValueError, match="destination differs"):
        check(locator.model_copy(update={"table": "dm_diag_other"}))


def test_databricks_target_comparison_ignores_review_metadata() -> None:
    workspace_id = "1" * 64
    target = {
        "kind": "databricks_table",
        "workspace_id": workspace_id,
        "catalog": "scratch",
        "schema": "diagnostics",
        "table": "dm_diag_abcd",
    }
    source = {"fixture_id": "ld3-synthetic-v1", "version": "1"}
    locator = DatabricksTableLocator.model_validate(
        {
            **target,
            "connection_generation": "generation-2",
            "schema_fingerprint": "2" * 64,
        }
    )
    preview = _preview("databricks", target, source)

    def check(destination, mode="create"):
        require_preview_matches_pipeline(
            preview,
            approval=_approval(
                "databricks",
                {
                    "workspace_id": workspace_id,
                    "catalog": "scratch",
                    "schema": "diagnostics",
                    "compute_kind": "warehouse",
                    "compute_id": "warehouse-1",
                },
            ),
            user_id="admin",
            source_provider="csv",
            source_locator=source,
            destination_provider="databricks",
            destination_locator=destination,
            write_mode=mode,
            destination_create=True,
        )

    check(locator)
    with pytest.raises(ValueError, match="write mode"):
        check(locator, "append")
    with pytest.raises(ValueError, match="destination differs"):
        check(locator.model_copy(update={"table": "dm_diag_other"}))


def test_application_postgres_endpoint_is_excluded(access_app, make_user) -> None:
    user = make_user("scratch@example.gov", roles=("administrator",))
    credentials = _postgres_credentials()
    approval = _postgres_approval(credentials)
    settings = _settings_for_approval(
        approval, database_url="postgresql+psycopg://app@SCRATCH-db.example.gov:5432/diagnostics"
    )
    with SessionLocal() as db, pytest.raises(ValueError, match="application database"):
        create_scratch_preview(
            db,
            user_id=user.id,
            settings=settings,
            approval_id=approval.approval_id,
            submission_key=str(uuid.uuid4()),
            scenario_id="csv-smoke-v1",
            destination_credentials=credentials,
            destination_secret_id="secret",
            destination_revision="revision",
            source_provider="csv",
            source_locator={"fixture_id": "ld3-synthetic-v1", "version": "1"},
        )


def test_preflight_requires_provider_specific_positive_evidence() -> None:
    postgres: dict[str, object] = {
        "connection": {"status": "passed"},
        "namespace": {"status": "passed"},
        "target": {"status": "available"},
        "staging": {"status": "not_applicable"},
        "write_permission": {"status": "passed"},
        "compute": {"status": "not_applicable"},
    }
    assert _preflight_ready(postgres, provider="postgres")
    postgres["write_permission"] = {"status": "not_tested"}
    assert not _preflight_ready(postgres, provider="postgres")

    databricks = {
        **postgres,
        "write_permission": {"status": "not_tested"},
        "staging": {"status": "passed"},
        "compute": {"status": "running"},
    }
    assert _preflight_ready(databricks, provider="databricks")
    databricks["staging"] = {"status": "not_applicable"}
    assert not _preflight_ready(databricks, provider="databricks")


def test_scratch_approval_rejects_automatic_non_postgres_cleanup() -> None:
    with pytest.raises(ValueError, match="Automatic cleanup"):
        ScratchApproval.model_validate(
            {
                "approval_id": "scratch",
                "provider": "databricks",
                "endpoint_fingerprint": "a" * 64,
                "namespace": {
                    "workspace_id": "1" * 64,
                    "catalog": "scratch",
                    "schema": "diagnostics",
                    "compute_kind": "warehouse",
                    "compute_id": "warehouse-1",
                },
                "cleanup": "automatic",
            }
        )


@pytest.mark.parametrize("write_modes", [[], ["create", "create"], ["truncate"]])
def test_scratch_approval_rejects_empty_duplicate_and_unsupported_write_modes(
    write_modes: list[str],
) -> None:
    manifest = _postgres_approval(_postgres_credentials()).model_dump(mode="json")
    manifest["write_modes"] = write_modes
    with pytest.raises(ValueError, match="unsupported or duplicate write mode"):
        ScratchApproval.model_validate(manifest)


def _postgres_credentials() -> dict[str, str]:
    return {
        "host": "scratch-db.example.gov",
        "port": "5432",
        "database": "diagnostics",
        "username": "diagnostic_user",
        "password": "never-in-the-fingerprint",
    }


def _postgres_approval(credentials: dict[str, str]) -> ScratchApproval:
    return ScratchApproval.model_validate(
        {
            "approval_id": "pg-scratch",
            "provider": "postgres",
            "endpoint_fingerprint": endpoint_fingerprint("postgres", credentials),
            "namespace": {"schema": "scratch"},
            "source_selectors": [],
            "write_modes": ["create", "replace"],
            "cleanup": "automatic",
        }
    )


def _settings_for_approval(approval: ScratchApproval, **overrides) -> Settings:
    values = {
        "_env_file": None,
        "database_url": "sqlite:///application.db",
        "diagnostic_scratch_approvals": json.dumps([approval.model_dump(mode="json")]),
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def _ready_postgres_preflight() -> dict[str, object]:
    return {
        "connection": {"status": "passed"},
        "namespace": {"status": "passed"},
        "target": {"status": "available"},
        "staging": {"status": "not_applicable"},
        "write_permission": {"status": "passed"},
        "compute": {"status": "not_applicable"},
    }


def test_read_only_postgres_preflight_reports_target_and_write_evidence(monkeypatch) -> None:
    from app.connectors import registry
    from app.connectors.base import ConnectionHealth

    credentials = _postgres_credentials()
    approval = _postgres_approval(credentials)
    settings = _settings_for_approval(approval)
    target = {"kind": "postgres_table", "schema": "scratch", "table": "dm_diag_target"}
    health = ConnectionHealth(status="connected", message="ok", latency_ms=1)
    observation = {"namespace_visible": True, "target_exists": False, "can_create": True}
    monkeypatch.setattr(
        registry,
        "connection_tester_for",
        lambda _provider: SimpleNamespace(test_connection=lambda _credentials: health),
    )
    monkeypatch.setattr(
        registry,
        "destination_writer_for",
        lambda _provider: SimpleNamespace(
            preflight_diagnostic_target=lambda _credentials, _locator: observation
        ),
    )

    result = scratch._read_only_target_preflight(
        approval=approval, target=target, credentials=credentials, settings=settings
    )
    assert result == _ready_postgres_preflight()

    observation.update(namespace_visible=False, target_exists=True, can_create=False)
    result = scratch._read_only_target_preflight(
        approval=approval, target=target, credentials=credentials, settings=settings
    )
    assert result["namespace"] == {"status": "failed", "code": "approved_namespace_not_visible"}
    assert result["target"] == {"status": "failed", "code": "target_already_exists"}
    assert result["write_permission"] == {
        "status": "failed",
        "code": "scratch_schema_create_denied",
    }

    disconnected = ConnectionHealth(status="incomplete", message="no", latency_ms=1)
    monkeypatch.setattr(
        registry,
        "connection_tester_for",
        lambda _provider: SimpleNamespace(test_connection=lambda _credentials: disconnected),
    )
    result = scratch._read_only_target_preflight(
        approval=approval, target=target, credentials=credentials, settings=settings
    )
    assert result["connection"] == {"status": "failed", "code": "connection_incomplete"}


def test_read_only_preflight_sanitizes_provider_and_missing_adapter_failures(monkeypatch) -> None:
    from app.connectors import registry
    from app.connectors.base import ConnectionHealth
    from app.connectors.errors import ConnectorError, TransferErrorCode

    credentials = _postgres_credentials()
    approval = _postgres_approval(credentials)
    settings = _settings_for_approval(approval)
    target = {"kind": "postgres_table", "schema": "scratch", "table": "dm_diag_target"}

    def failing_tester(error):
        def raise_error(_credentials):
            raise error

        return SimpleNamespace(test_connection=raise_error)

    monkeypatch.setattr(
        registry,
        "connection_tester_for",
        lambda _provider: failing_tester(
            ConnectorError(TransferErrorCode.CONNECTION_TIMEOUT, "private provider detail")
        ),
    )
    result = scratch._read_only_target_preflight(
        approval=approval, target=target, credentials=credentials, settings=settings
    )
    assert result["connection"] == {
        "status": "failed",
        "code": str(TransferErrorCode.CONNECTION_TIMEOUT),
    }

    monkeypatch.setattr(
        registry,
        "connection_tester_for",
        lambda _provider: failing_tester(RuntimeError("private provider detail")),
    )
    result = scratch._read_only_target_preflight(
        approval=approval, target=target, credentials=credentials, settings=settings
    )
    assert result["connection"] == {"status": "failed", "code": "provider_unavailable"}

    connected = ConnectionHealth(status="connected", message="ok", latency_ms=1)
    monkeypatch.setattr(
        registry,
        "connection_tester_for",
        lambda _provider: SimpleNamespace(test_connection=lambda _credentials: connected),
    )
    monkeypatch.setattr(registry, "destination_writer_for", lambda _provider: object())
    result = scratch._read_only_target_preflight(
        approval=approval, target=target, credentials=credentials, settings=settings
    )
    assert result["namespace"] == {"status": "failed", "code": "target_preflight_unavailable"}


def test_databricks_preflight_blocks_changed_or_stopped_compute(monkeypatch) -> None:
    from app.connectors import registry
    from app.connectors.base import ConnectionHealth
    from app.domain.locators import databricks_workspace_id

    credentials = {
        "workspace_url": "https://workspace.example.gov",
        "compute_kind": "warehouse",
        "compute_id": "warehouse-1",
    }
    approval = ScratchApproval.model_validate(
        {
            "approval_id": "dbx-scratch",
            "provider": "databricks",
            "endpoint_fingerprint": "a" * 64,
            "namespace": {
                "workspace_id": databricks_workspace_id(credentials["workspace_url"]),
                "catalog": "scratch",
                "schema": "diagnostics",
                "compute_kind": "warehouse",
                "compute_id": "warehouse-1",
            },
            "cleanup": "manual",
        }
    )
    settings = _settings_for_approval(approval)
    target = allocate_destination(approval, suite_id="suite", scenario="dbx-smoke")
    health = ConnectionHealth(
        status="connected", message="ok", latency_ms=1, runtime_status="PENDING"
    )
    monkeypatch.setattr(
        registry,
        "connection_tester_for",
        lambda _provider: SimpleNamespace(test_connection=lambda _credentials: health),
    )

    changed = scratch._read_only_target_preflight(
        approval=approval,
        target=target,
        credentials={**credentials, "compute_id": "different"},
        settings=settings,
    )
    assert changed["compute"] == {"status": "failed", "code": "approved_compute_changed"}

    stopped = scratch._read_only_target_preflight(
        approval=approval, target=target, credentials=credentials, settings=settings
    )
    assert stopped["compute"] == {"status": "pending", "kind": "warehouse"}
    assert stopped["namespace"] == {"status": "not_checked", "code": "compute_not_ready"}


def test_scratch_manifest_and_endpoint_fingerprints_are_strict() -> None:
    credentials = _postgres_credentials()
    approval = _postgres_approval(credentials)
    settings = _settings_for_approval(approval)

    assert scratch_approvals(settings) == [approval]
    assert (
        approval_for_endpoint(
            settings, provider="POSTGRES", credentials={**credentials, "password": "rotated"}
        )
        == approval
    )
    assert endpoint_fingerprint(
        "mss", {"endpoint": "HTTPS://Foundry.Example.gov/api/"}
    ) == endpoint_fingerprint("mss", {"url": "https://foundry.example.gov/api"})
    assert (
        endpoint_fingerprint("postgres", {**credentials, "password": "rotated"})
        == approval.endpoint_fingerprint
    )

    with pytest.raises(ValueError, match="does not expose a verifiable provider endpoint"):
        approval_for_endpoint(settings, provider="postgres", credentials={"host": "other.gov"})
    with pytest.raises(ValueError, match="does not expose"):
        endpoint_fingerprint("databricks", {"workspace_url": "not a workspace"})

    preview = LiveDiagnosticPreview(
        provider="postgres",
        bindings_json=json.dumps(
            {"endpoint_fingerprint": approval.endpoint_fingerprint, "source_provider": "csv"}
        ),
    )
    validate_preview_credentials(
        preview, destination_credentials={**credentials, "password": "rotated"}
    )
    with pytest.raises(ValueError, match="destination connection"):
        validate_preview_credentials(
            preview, destination_credentials={**credentials, "database": "other"}
        )


def test_scratch_approvals_reject_invalid_or_duplicate_manifests() -> None:
    approval = _postgres_approval(_postgres_credentials())
    settings = _settings_for_approval(approval)
    settings.diagnostic_scratch_approvals = "{}"
    assert scratch_approvals(settings) == []
    settings.diagnostic_scratch_approvals = json.dumps(
        [approval.model_dump(mode="json"), approval.model_dump(mode="json")]
    )
    assert scratch_approvals(settings) == []


def test_locator_approval_and_destination_allocation_cover_provider_contracts() -> None:
    credentials = _postgres_credentials()
    pg = _postgres_approval(credentials)
    target = allocate_destination(pg, suite_id="suite-1", scenario="csv-smoke-v1")
    assert target == allocate_destination(pg, suite_id="suite-1", scenario="csv-smoke-v1")
    assert target["schema"] == "scratch"
    assert target["table"].startswith("dm_diag_")
    assert validate_approved_locator(pg, role="destination", locator=target) == (
        PostgresTableLocator.model_validate(target)
    )
    with pytest.raises(ValueError, match="outside its approved schema"):
        validate_approved_locator(
            pg,
            role="destination",
            locator={"kind": "postgres_table", "schema": "public", "table": "events"},
        )
    with pytest.raises(ValueError, match="scenario identifier"):
        allocate_destination(pg, suite_id="suite-1", scenario="bad/target")

    workspace_id = "1" * 64
    databricks = ScratchApproval.model_validate(
        {
            "approval_id": "dbx-scratch",
            "provider": "databricks",
            "endpoint_fingerprint": "a" * 64,
            "namespace": {
                "workspace_id": workspace_id,
                "catalog": "scratch",
                "schema": "diagnostics",
                "compute_kind": "warehouse",
                "compute_id": "wh-1",
            },
            "cleanup": "manual",
        }
    )
    dbx_target = allocate_destination(databricks, suite_id="suite-2", scenario="warehouse-smoke")
    assert validate_approved_locator(
        databricks, role="destination", locator=dbx_target
    ) == DatabricksTableLocator.model_validate(dbx_target)

    foundry = ScratchApproval.model_validate(
        {
            "approval_id": "foundry-scratch",
            "provider": "mss",
            "endpoint_fingerprint": "b" * 64,
            "namespace": {"dataset_rid": "ri.foundry.main.dataset.one", "branch": "master"},
            "cleanup": "manual",
            "source_selectors": [
                {
                    "kind": "foundry_dataset_files",
                    "dataset_rid": "ri.foundry.main.dataset.one",
                    "branch": "master",
                    "file_paths": ["fixtures/smoke.csv"],
                }
            ],
        }
    )
    upload = allocate_destination(foundry, suite_id="suite-3", scenario="foundry-smoke")
    assert upload["file_name"].endswith(".parquet")
    approved_upload = validate_approved_locator(foundry, role="destination", locator=upload)
    assert isinstance(approved_upload, FoundryUploadLocator)
    assert approved_upload.dataset_rid == foundry.namespace["dataset_rid"]
    with pytest.raises(ValueError, match="not an operator-approved"):
        validate_approved_locator(
            foundry,
            role="source",
            locator={
                "kind": "foundry_dataset_files",
                "dataset_rid": "ri.foundry.main.dataset.one",
                "branch": "master",
                "file_paths": ["unapproved.csv"],
            },
        )


def test_postgres_preview_is_idempotent_and_revalidated_before_use(
    access_app, make_user, monkeypatch
) -> None:
    from app.domain.locators import PostgresTableLocator

    user = make_user("scratch-preview@example.gov", roles=("administrator",))
    credentials = _postgres_credentials()
    approval = _postgres_approval(credentials)
    settings = _settings_for_approval(approval)
    secret_id = str(uuid.uuid4())
    revision = utcnow().isoformat()
    with SessionLocal() as db:
        db.add(
            UserSecret(
                id=secret_id,
                user_id=user.id,
                provider="postgres",
                ciphertext="encrypted",
                nonce="nonce",
                encrypted_data_key="key",
                key_nonce="key-nonce",
                master_key_id="test-key",
                updated_at=utcnow(),
            )
        )
        db.commit()
        secret = db.get(UserSecret, secret_id)
        assert secret is not None
        revision = secret.updated_at.isoformat()

    preflight_calls = 0

    def ready_preflight(**_kwargs):
        nonlocal preflight_calls
        preflight_calls += 1
        return _ready_postgres_preflight()

    monkeypatch.setattr(scratch, "_read_only_target_preflight", ready_preflight)
    submission_key = str(uuid.uuid4())
    source = {"fixture_id": "ld3-synthetic-v1", "version": "1"}
    with SessionLocal() as db:
        preview, binding = create_scratch_preview(
            db,
            user_id=user.id,
            settings=settings,
            approval_id=approval.approval_id,
            submission_key=submission_key,
            scenario_id="csv-smoke-v1",
            destination_credentials=credentials,
            destination_secret_id=secret_id,
            destination_revision=revision,
            source_provider="csv",
            source_locator=source,
        )
        duplicate, duplicate_binding = create_scratch_preview(
            db,
            user_id=user.id,
            settings=settings,
            approval_id=approval.approval_id,
            submission_key=submission_key,
            scenario_id="csv-smoke-v1",
            destination_credentials=credentials,
            destination_secret_id=secret_id,
            destination_revision=revision,
            source_provider="csv",
            source_locator=source,
        )
        assert duplicate.id == preview.id
        assert duplicate_binding == binding
        assert preview.status == "previewed"
        assert preflight_calls == 1

        current = require_current_preview(
            db, preview_id=preview.id, user_id=user.id, settings=settings
        )
        assert current.id == preview.id
        validate_preview_credentials(current, destination_credentials=credentials)
        with pytest.raises(ValueError, match="destination connection"):
            validate_preview_credentials(
                current,
                destination_credentials={**credentials, "host": "different.example.gov"},
            )

        current.status = "accepted"
        db.commit()
        require_preview_matches_pipeline(
            current,
            approval=approval,
            user_id=user.id,
            source_provider="csv",
            source_locator=source,
            destination_provider="postgres",
            destination_locator=PostgresTableLocator.model_validate(
                json.loads(current.target_locator_json)
            ),
            write_mode="replace",
            destination_create=True,
        )
        with pytest.raises(ValueError, match="write mode"):
            require_preview_matches_pipeline(
                current,
                approval=approval,
                user_id=user.id,
                source_provider="csv",
                source_locator=source,
                destination_provider="postgres",
                destination_locator=json.loads(current.target_locator_json),
                write_mode="append",
                destination_create=True,
            )


def test_resource_intent_is_idempotent_and_transitions_require_identity(
    access_app, make_user
) -> None:
    user = make_user("scratch-resource@example.gov", roles=("administrator",))
    binding_digest = "a" * 64
    with SessionLocal() as db:
        run = LiveDiagnosticRun(
            user_id=user.id,
            submission_key=str(uuid.uuid4()),
            suite_version="readiness-v1",
            mode="live",
        )
        db.add(run)
        db.commit()
        db.refresh(run)

        intent: dict[str, object] = {
            "target_locator": {"kind": "postgres_table", "schema": "scratch", "table": "probe"}
        }
        resource = create_resource_intent(
            db,
            run_id=run.id,
            check_key="postgres.transfer",
            provider="postgres",
            kind="table",
            intent=intent,
            binding_digest=binding_digest,
            resource_identity="f" * 64,
            preview_id="preview-1",
        )
        assert (
            create_resource_intent(
                db,
                run_id=run.id,
                check_key="postgres.transfer",
                provider="postgres",
                kind="table",
                intent=intent,
                binding_digest=binding_digest,
                resource_identity="f" * 64,
                preview_id="preview-1",
            ).id
            == resource.id
        )
        with pytest.raises(ValueError, match="different approved inputs"):
            create_resource_intent(
                db,
                run_id=run.id,
                check_key="postgres.transfer",
                provider="postgres",
                kind="table",
                intent={"target_locator": "changed"},
                binding_digest=binding_digest,
                resource_identity="f" * 64,
                preview_id="preview-1",
            )
        with pytest.raises(ValueError, match="approved scratch mapping"):
            transition_resource(
                db,
                resource_id=resource.id,
                to_state="creating",
                expected_approval_digest="b" * 64,
            )
        resource = transition_resource(
            db,
            resource_id=resource.id,
            to_state="creating",
            expected_approval_digest=binding_digest,
        )
        with pytest.raises(ValueError, match="required for this transition"):
            transition_resource(
                db,
                resource_id=resource.id,
                to_state="created",
                expected_approval_digest=binding_digest,
            )

        resource = transition_resource(
            db,
            resource_id=resource.id,
            to_state="created",
            remote_identity="postgres-oid:123",
            cleanup_status="pending",
            expected_approval_digest=binding_digest,
        )
        assert resource.remote_identity == "postgres-oid:123"
        with pytest.raises(ValueError, match="cleanup status is invalid"):
            transition_resource(
                db,
                resource_id=resource.id,
                to_state="cleanup_due",
                cleanup_status="unknown",
                expected_approval_digest=binding_digest,
            )
        resource = transition_resource(
            db,
            resource_id=resource.id,
            to_state="cleanup_due",
            cleanup_status="pending",
            expected_approval_digest=binding_digest,
        )
        with pytest.raises(ValueError, match="Invalid scratch resource transition"):
            transition_resource(
                db,
                resource_id=resource.id,
                to_state="planned",
                expected_approval_digest=binding_digest,
            )


@pytest.fixture()
def tls_postgres_credentials(postgresql, postgres_credentials):
    """Enable TLS only on this disposable test server, as the UI requires SSL."""
    import time
    from datetime import UTC, datetime, timedelta
    from pathlib import Path

    import psycopg
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    data = Path(postgresql.base_dir) / "data"
    key_path = data / "server.key"
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    key_path.chmod(0o600)
    (data / "server.crt").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    dsn = postgresql.dsn()
    dsn["dbname"] = dsn.pop("database")
    with psycopg.connect(**dsn, sslmode="disable", autocommit=True) as conn:
        conn.execute("ALTER SYSTEM SET ssl = 'on'")
        conn.execute("SELECT pg_reload_conf()")
    deadline = time.monotonic() + 5
    while True:
        try:
            with psycopg.connect(**dsn, sslmode="require"):
                break
        except psycopg.OperationalError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)
    return {**postgres_credentials, "sslmode": "require", "password": "synthetic-test-only"}


@pytest.mark.parametrize(
    ("run_status", "expected_state", "expected_cleanup"),
    [
        ("running", "creating", "in_progress"),
        ("failed", "failed", "not_started"),
        ("failed_needs_reconciliation", "uncertain", "needs_reconciliation"),
        ("cancelled", "failed", "not_started"),
    ],
)
def test_worker_records_terminal_diagnostic_scratch_evidence(
    access_app, make_user, run_status, expected_state, expected_cleanup
) -> None:
    from app.config import get_settings
    from app.connectors.errors import ConnectorError, TransferErrorCode
    from app.models import LiveDiagnosticChild, LiveDiagnosticResource, PipelineRun
    from app.worker import _finish_diagnostic_scratch_resource, _prepare_diagnostic_scratch

    user = make_user("scratch-worker@example.gov", roles=("administrator",))
    with SessionLocal() as db:
        suite = LiveDiagnosticRun(
            user_id=user.id,
            submission_key=str(uuid.uuid4()),
            suite_version="readiness-v1",
            mode="demo",
        )
        db.add(suite)
        db.commit()
        preview = _preview(
            "postgres",
            {"kind": "postgres_table", "schema": "scratch", "table": "probe"},
            {"fixture_id": "ld3-synthetic-v1", "version": "1"},
        )
        preview.user_id = user.id
        db.add(preview)
        run = PipelineRun(user_id=user.id, definition_snapshot_json="{}", status=run_status)
        db.add(run)
        db.commit()
        child = LiveDiagnosticChild(
            run_id=suite.id,
            user_id=user.id,
            check_key="synthetic",
            pipeline_run_id=run.id,
            preview_id=preview.id,
            idempotency_token=str(uuid.uuid4()),
            dispatch_state="linked",
        )
        db.add(child)
        db.commit()
        resource = create_resource_intent(
            db,
            run_id=suite.id,
            check_key=child.check_key,
            provider="postgres",
            kind="table",
            intent={"preview_id": preview.id},
            binding_digest=preview.approval_digest,
            resource_identity=preview.resource_identity,
            preview_id=preview.id,
        )
        transition_resource(
            db,
            resource_id=resource.id,
            to_state="creating",
            cleanup_status="in_progress",
            expected_approval_digest=preview.approval_digest,
        )
        # This deliberately expired test preview cannot authorize a transfer.
        with pytest.raises(ConnectorError) as denied:
            _prepare_diagnostic_scratch(
                db,
                get_settings(),
                run=run,
                user=user,
                snapshot=None,
                source_credentials={},
                destination_credentials={},
            )
        assert denied.value.code == TransferErrorCode.CREDENTIALS_STALE
        _finish_diagnostic_scratch_resource(
            db, run_id=run.id, settings=get_settings(), destination_credentials={}
        )
        db.expire_all()
        current = db.get(LiveDiagnosticResource, resource.id)
        assert current is not None and current.state == expected_state
        assert current.cleanup_status == expected_cleanup


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("access_app", "scenario"),
    [
        ("sqlite", "removed"),
        ("sqlite", "already_removed"),
        ("sqlite", "identity_changed"),
        ("sqlite", "provider_failure"),
        ("sqlite", "approval_changed"),
        ("sqlite", "credentials_changed"),
        ("sqlite", "interrupted_cleanup"),
        ("postgres", "interrupted_cleanup"),
    ],
    indirect=["access_app"],
)
def test_approved_postgres_scratch_http_lifecycle(
    access_app,
    client,
    make_user,
    tls_postgres_credentials,
    monkeypatch,
    request_settings_override,
    scenario,
    capsys,
) -> None:
    """Real disposable database; preview and accept must never write a target."""
    import psycopg
    from psycopg import sql
    from sqlalchemy import func, select

    from app.config import get_settings
    from app.connectors.postgres import PostgresConnector, connect
    from app.connectors.registry import ConnectorRegistry, load_builtin_connectors
    from app.models import LiveDiagnosticResource, PipelineRun
    from app.services.secrets import store_user_credentials
    from tests.helpers import API, USER_PASSWORD, csrf_headers, web_login

    credentials = tls_postgres_credentials
    if get_settings().database_url.startswith("postgresql"):
        with connect(credentials) as remote:
            remote.autocommit = True
            remote.execute("CREATE DATABASE diagnostic_scratch_test")
        credentials = {**credentials, "database": "diagnostic_scratch_test"}
    approval = _postgres_approval(credentials)
    settings = get_settings().model_copy(
        update={"diagnostic_scratch_approvals": json.dumps([approval.model_dump(mode="json")])}
    )
    request_settings_override(settings)
    connector = PostgresConnector(settings)
    runtime = access_app.state.execution
    registry = ConnectorRegistry()
    load_builtin_connectors(demo=True, registry=registry, settings=settings)
    registry.register(lambda: connector)
    monkeypatch.setattr(runtime, "connectors", registry.snapshot(settings))
    owner = make_user("scratch-owner@example.gov", roles=("administrator",))
    other = make_user("scratch-other@example.gov", roles=("administrator",))
    with SessionLocal() as db:
        stored = store_user_credentials(
            db, settings, user=owner, provider="postgres", credentials=credentials
        )
        secret_id = stored.id
    with connect(credentials, settings) as remote:
        remote.execute("CREATE SCHEMA scratch")
        remote.execute("CREATE TABLE scratch.unrelated (value integer)")
        remote.execute("INSERT INTO scratch.unrelated VALUES (7)")

    client.cookies.clear()
    web_login(client, owner.email, USER_PASSWORD)
    csrf = csrf_headers(client)
    url = f"{API}/admin/diagnostics/scratch/previews"
    form = {"approval_id": approval.approval_id, "submission_key": str(uuid.uuid4())}
    denied = client.post(url, headers=csrf, json={**form, "approval_id": "not-approved"})
    assert denied.status_code == 409
    preview_response = client.post(url, headers=csrf, json=form)
    assert preview_response.status_code == 200, preview_response.text
    preview_id = preview_response.json()["id"]
    assert client.post(url, headers=csrf, json=form).json()["id"] == preview_id
    with SessionLocal() as db:
        preview = db.get(LiveDiagnosticPreview, preview_id)
        assert preview is not None and preview.status == "previewed"
        target = json.loads(preview.target_locator_json)
        locator = PostgresTableLocator.model_validate(target)
        assert db.scalar(select(func.count()).select_from(PipelineRun)) == 0
        assert db.scalar(select(func.count()).select_from(LiveDiagnosticResource)) == 0
        assert connector.identify_diagnostic_target(credentials, locator) is None
    response = client.get(f"{API}/admin/diagnostics", params={"preview_id": preview_id})
    assert response.status_code == 200, response.text
    preview_data = response.json()["preview"]
    assert preview_data["id"] == preview_id and preview_data["can_accept"]
    accept = f"{url}/{preview_id}/accept"
    client.cookies.clear()
    web_login(client, other.email, USER_PASSWORD)
    assert client.post(accept, headers=csrf_headers(client)).status_code == 404
    client.cookies.clear()
    web_login(client, owner.email, USER_PASSWORD)
    csrf = csrf_headers(client)
    assert client.post(accept, headers=csrf).status_code == 200
    assert client.post(accept, headers=csrf).json()["status"] == "accepted"
    assert connector.identify_diagnostic_target(credentials, locator) is None

    # LD-3 accepts previews but does not launch transfers. Simulate a later
    # transfer's recorded resource using a disposable database only.
    table = sql.Identifier(locator.schema_name, locator.table)
    with connect(credentials, settings) as remote:
        remote.execute(sql.SQL("CREATE TABLE {} (value integer)").format(table))
    identity = connector.identify_diagnostic_target(credentials, locator)
    assert identity
    with SessionLocal() as db:
        preview = db.get(LiveDiagnosticPreview, preview_id)
        assert preview is not None and preview.status == "accepted"
        run = LiveDiagnosticRun(
            user_id=owner.id,
            submission_key=str(uuid.uuid4()),
            suite_version="readiness-v1",
            mode="live",
            status="completed",
        )
        db.add(run)
        db.commit()
        resource = create_resource_intent(
            db,
            run_id=run.id,
            check_key="postgres.transfer",
            provider="postgres",
            kind="table",
            intent={"preview_id": preview.id, "target_locator": target},
            binding_digest=preview.approval_digest,
            resource_identity=preview.resource_identity,
            preview_id=preview.id,
        )
        transition_resource(
            db,
            resource_id=resource.id,
            to_state="creating",
            expected_approval_digest=preview.approval_digest,
        )
        transition_resource(
            db,
            resource_id=resource.id,
            to_state="created",
            expected_approval_digest=preview.approval_digest,
            remote_identity=identity,
            cleanup_status="pending",
        )
        resource_id = resource.id

    cleanup = f"{API}/admin/diagnostics/resources/{resource_id}/cleanup"
    client.cookies.clear()
    web_login(client, other.email, USER_PASSWORD)
    other_csrf = csrf_headers(client)
    assert client.post(cleanup, headers=other_csrf).status_code == 404
    client.cookies.clear()
    web_login(client, owner.email, USER_PASSWORD)
    csrf = csrf_headers(client)
    if scenario == "interrupted_cleanup":
        import sys
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        from app import cli
        from app.connectors.registry import registry_context
        from app.models import AuditEvent, User, UserStatus
        from app.services.diagnostic_guards import SmokeSettlementLeaseLost

        started, stop = Event(), Event()

        def interrupt_delete(*args, **kwargs):
            started.set()
            assert stop.wait(timeout=15)
            raise SmokeSettlementLeaseLost("Interrupted after recording the cleanup attempt.")

        def attempt_cleanup():
            with registry_context(runtime.connectors), SessionLocal() as db:
                stored = db.get(UserSecret, secret_id)
                assert stored is not None
                approved = db.get(LiveDiagnosticPreview, preview_id)
                assert approved is not None
                return scratch.cleanup_tracked_resource(
                    db,
                    resource_id=resource_id,
                    user_id=owner.id,
                    settings=settings,
                    destination_credentials=credentials,
                    destination_secret_id=secret_id,
                    destination_revision=stored.updated_at.isoformat(),
                    expected_approval_digest=approved.approval_digest,
                )

        monkeypatch.setattr(connector, "delete_diagnostic_target", interrupt_delete)
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "access-registry",
                "confirm-diagnostic-cleanup",
                "--resource-id",
                resource_id,
                "--cleanup-confirmed",
            ],
        )
        audit_query = select(AuditEvent).where(
            AuditEvent.event_type == "diagnostic.resource.cleanup_confirmed"
        )
        with ThreadPoolExecutor(max_workers=1) as executor:
            attempt = executor.submit(attempt_cleanup)
            try:
                assert started.wait(timeout=10)
                with pytest.raises(SystemExit, match="in progress for this resource"):
                    cli.main()
                response = client.post(
                    f"{API}/admin/diagnostics/resources/{resource_id}/resolve",
                    headers=csrf,
                    json={"confirm_reconciliation": True},
                )
                assert response.status_code == 409, response.text
                assert "in progress for this resource" in response.json()["detail"]
                retry = client.post(cleanup, headers=csrf)
                assert retry.status_code == 409, retry.text
                assert "in progress for this resource" in retry.json()["detail"]
                with SessionLocal() as db:
                    resource = db.get(LiveDiagnosticResource, resource_id)
                    assert resource is not None and resource.state == "cleaning"
                    assert resource.cleanup_status == "in_progress"
                    assert db.scalar(audit_query) is None
            finally:
                stop.set()
            with pytest.raises(SmokeSettlementLeaseLost):
                attempt.result(timeout=10)

        assert connector.identify_diagnostic_target(credentials, locator) == identity
        with connect(credentials, settings) as remote:
            remote.execute(sql.SQL("DROP TABLE {}").format(table))
        with SessionLocal() as db:
            account = db.get(User, owner.id)
            assert account is not None
            account.status = UserStatus.DISABLED
            db.commit()
        cli.main()
        assert "Hold released" in capsys.readouterr().out
        with SessionLocal() as db:
            resource = db.get(LiveDiagnosticResource, resource_id)
            assert resource is not None and resource.state == "resolved"
            assert resource.cleanup_status == "removed"
            audit = db.scalars(audit_query).one()
            detail = json.loads(audit.detail)
            assert detail["resource_id"] == resource_id
            assert detail["previous_state"] == "cleaning"
        return

    expected_state, expected_status = "removed", 200
    if scenario in {"already_removed", "identity_changed"}:
        with connect(credentials, settings) as remote:
            remote.execute(sql.SQL("DROP TABLE {}").format(table))
            if scenario == "identity_changed":
                remote.execute(sql.SQL("CREATE TABLE {} (value integer)").format(table))
        if scenario == "identity_changed":
            assert connector.identify_diagnostic_target(credentials, locator) != identity
            expected_state = "reconciliation_required"
    elif scenario == "provider_failure":

        def unavailable(*args, **kwargs):
            raise psycopg.OperationalError("synthetic provider failure")

        monkeypatch.setattr(connector, "delete_diagnostic_target", unavailable)
        expected_state = "reconciliation_required"
    elif scenario == "approval_changed":
        request_settings_override(
            settings.model_copy(update={"diagnostic_scratch_approvals": "[]"})
        )
        expected_state, expected_status = "created", 409
    elif scenario == "credentials_changed":
        with SessionLocal() as db:
            secret = db.get(UserSecret, secret_id)
            assert secret is not None
            from datetime import timedelta

            secret.updated_at += timedelta(seconds=1)
            db.commit()
        expected_state, expected_status = "created", 409

    response = client.post(cleanup, headers=csrf)
    assert response.status_code == expected_status, response.text
    with SessionLocal() as db:
        resource = db.get(LiveDiagnosticResource, resource_id)
        assert resource is not None and resource.state == expected_state
    assert (connector.identify_diagnostic_target(credentials, locator) is None) == (
        expected_state == "removed"
    )
    with connect(credentials, settings) as remote:
        assert remote.execute("SELECT value FROM scratch.unrelated").fetchone() == (7,)
