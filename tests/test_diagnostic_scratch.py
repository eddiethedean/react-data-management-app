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
    _application_database_fingerprint,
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
    require_preview_matches_pipeline(
        _preview("postgres", target, source),
        approval=_approval("postgres", {"schema": "scratch"}),
        user_id="admin",
        source_provider="csv",
        source_locator=source,
        destination_provider="postgres",
        destination_locator=PostgresTableLocator.model_validate(target),
        write_mode="replace",
        destination_create=True,
    )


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
    require_preview_matches_pipeline(
        _preview("databricks", target, source),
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
        destination_locator=locator,
        write_mode="create",
        destination_create=True,
    )


def test_application_postgres_endpoint_is_excluded() -> None:
    settings = Settings(  # pyright: ignore[reportCallIssue]
        _env_file=None,  # pyright: ignore[reportCallIssue]
        database_url="postgresql+psycopg://app:secret@db.example.gov:5432/data_mover",
    )
    assert _application_database_fingerprint(settings) is not None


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
