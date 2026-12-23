"""Deployment operator recovery for PostgreSQL and Foundry transfer holds."""

import json
import os
import pwd
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from sqlalchemy import select

from app import cli
from app.connectors.locators import FoundryUploadLocator, postgres_table
from app.database import SessionLocal
from app.models import (
    AuditEvent,
    LiveDiagnosticChild,
    LiveDiagnosticResource,
    LiveDiagnosticRun,
    PipelineDefinition,
    PipelineRun,
    PipelineRunEvent,
    User,
    UserStatus,
    utcnow,
)
from app.services.destination_identity import destination_connection_identity
from app.services.live_diagnostics import (
    confirm_diagnostic_cleanup_as_operator,
    diagnostic_resource_identity_for,
    diagnostic_target_identity_for,
    require_diagnostic_target_available,
    resolve_diagnostic_resource,
)
from app.services.operator_reconciliation import (
    list_operator_reconciliations,
    record_operator_reconciliation,
)
from app.services.pipeline_runs import (
    mark_reconciliation_reviewed,
    record_reconciliation_review,
    require_destination_reconciled,
)
from app.services.pipelines import save_pipeline
from tests.helpers import ADMIN_EMAIL, csrf_headers, web_login

_AUDIT_EVENT = "pipeline.run.reconciliation_reviewed"
_CLEANUP_AUDIT_EVENT = "diagnostic.resource.cleanup_confirmed"


def _run_cli(monkeypatch, *args: str) -> None:
    monkeypatch.setattr(sys, "argv", ["access-registry", *args])
    cli.main()


@pytest.mark.parametrize(
    ("access_app", "provider"),
    [
        ("sqlite", "postgres"),
        ("sqlite", "mss"),
        ("sqlite", "mcscop"),
        pytest.param("postgres", "postgres", marks=pytest.mark.postgres),
    ],
    indirect=["access_app"],
)
def test_operator_can_find_and_reconcile_an_unavailable_owners_runs(
    access_app, provider, make_user, monkeypatch, capsys
) -> None:
    owner = make_user("unavailable@example.gov", status=UserStatus.DISABLED.value)
    other_user = make_user("other-operator-test@example.gov", roles=("administrator",))
    locator = (
        postgres_table("public", "blocking_target")
        if provider == "postgres"
        else FoundryUploadLocator(
            dataset_rid="ri.foundry.main.dataset.reconciliation-test",
            branch="main",
            file_name="output.parquet",
        )
    )
    snapshot = {
        "destination_provider": provider,
        "destination": locator.model_dump(mode="json", by_alias=True),
        "source": {"extra": "source-details-must-stay-out-of-list"},
    }
    identity = "test-endpoint-hash" if provider == "postgres" else None
    with SessionLocal() as db:
        runs = [
            PipelineRun(
                user_id=owner.id,
                definition_snapshot_json=json.dumps(snapshot),
                destination_connection_identity=identity,
                status="failed_needs_reconciliation",
                stage="reconcile",
                data_impact="uncertain",
                error_code="publish_uncertain",
                finished_at=utcnow(),
                reconciliation_required=True,
            )
            for _ in range(2)
        ]
        db.add_all(runs)
        db.commit()
        first_id, second_id = (run.id for run in runs)
        with pytest.raises(LookupError):
            record_reconciliation_review(db, user=other_user, run_id=first_id)

        with pytest.raises(ValueError, match="unresolved transfer outcome") as blocked:
            require_destination_reconciled(
                db,
                user_id=owner.id,
                provider=provider,
                destination=locator,
                connection_identity=identity,
            )
        assert first_id in str(blocked.value) or second_id in str(blocked.value)
        if provider == "postgres":
            with pytest.raises(ValueError, match="deployment operator") as cross_owner:
                require_destination_reconciled(
                    db,
                    user_id=other_user.id,
                    provider=provider,
                    destination=locator,
                    connection_identity=identity,
                )
            assert first_id not in str(cross_owner.value)
            assert second_id not in str(cross_owner.value)

    capsys.readouterr()
    _run_cli(monkeypatch, "list-reconciliation-runs", "--provider", provider)
    output = capsys.readouterr().out
    assert "source-details-must-stay-out-of-list" not in output
    outstanding = json.loads(output)
    assert {entry["run_id"] for entry in outstanding} == {first_id, second_id}
    for entry in outstanding:
        assert entry["pipeline_id"] is None
        assert entry["owner_id"] == owner.id
        assert entry["provider"] == provider
        assert entry["destination"] == snapshot["destination"]
        assert entry["destination_connection_identity"] == identity

    with pytest.raises(SystemExit) as missing_confirmation:
        _run_cli(monkeypatch, "record-reconciliation", "--run-id", first_id)
    assert missing_confirmation.value.code == 2
    assert "--destination-checked" in capsys.readouterr().err

    _run_cli(monkeypatch, "record-reconciliation", "--run-id", first_id, "--destination-checked")
    assert f"review recorded for run {first_id}" in capsys.readouterr().out
    _run_cli(monkeypatch, "record-reconciliation", "--run-id", first_id, "--destination-checked")
    assert "No reconciliation review is pending" in capsys.readouterr().out
    _run_cli(monkeypatch, "list-reconciliation-runs", "--run-id", first_id)
    assert json.loads(capsys.readouterr().out) == []

    with SessionLocal() as db:
        reviewed = db.get(PipelineRun, first_id)
        assert reviewed is not None
        assert reviewed.reconciliation_reviewed_at is not None
        assert reviewed.status == "failed_needs_reconciliation"
        assert reviewed.data_impact == "uncertain"
        assert reviewed.retryable is False
        audit = db.scalars(select(AuditEvent).where(AuditEvent.event_type == _AUDIT_EVENT)).one()
        assert audit.actor_user_id is None
        assert audit.target_user_id == owner.id
        detail = json.loads(audit.detail)
        assert (detail["run_id"], detail["provider"]) == (first_id, provider)
        assert detail["source"] == "operator_command"
        assert detail["destination_checked"] is True
        assert detail["operator_uid"] == os.geteuid()
        assert "operator_account" in detail
        event = db.scalars(
            select(PipelineRunEvent).where(PipelineRunEvent.run_id == first_id)
        ).one()
        assert event.stage == "reconcile"

        with pytest.raises(ValueError, match=second_id):
            require_destination_reconciled(
                db,
                user_id=owner.id,
                provider=provider,
                destination=locator,
                connection_identity=identity,
            )
    _run_cli(monkeypatch, "record-reconciliation", "--run-id", second_id, "--destination-checked")
    with SessionLocal() as db:
        require_destination_reconciled(
            db,
            user_id=owner.id,
            provider=provider,
            destination=locator,
            connection_identity=identity,
        )
        if provider == "postgres":
            require_destination_reconciled(
                db,
                user_id=other_user.id,
                provider=provider,
                destination=locator,
                connection_identity=identity,
            )


def test_operator_command_keeps_active_runs_out_of_reconciliation(access_app, make_user) -> None:
    user = make_user("scope@example.gov")
    snapshot = json.dumps(
        {
            "destination_provider": "postgres",
            "destination": postgres_table("public", "scratch").model_dump(mode="json"),
        }
    )
    with SessionLocal() as db:
        active = PipelineRun(user_id=user.id, definition_snapshot_json=snapshot, status="loading")
        db.add(active)
        db.commit()
        with pytest.raises(ValueError, match="Only a failed or cancelled run"):
            record_operator_reconciliation(
                db, run_id=active.id, operator_uid=123, operator_account="test"
            )
        assert db.scalar(select(AuditEvent).where(AuditEvent.event_type == _AUDIT_EVENT)) is None
        assert list_operator_reconciliations(db) == []


@pytest.mark.parametrize(
    ("access_app", "provider"),
    [
        ("sqlite", "postgres"),
        ("sqlite", "mss"),
        pytest.param("postgres", "postgres", marks=pytest.mark.postgres),
    ],
    indirect=["access_app"],
)
def test_operator_diagnostic_review_keeps_cleanup_hold_until_separately_resolved(
    access_app, provider, make_user, monkeypatch, capsys
) -> None:
    owner = make_user("unavailable-diagnostic@example.gov", status=UserStatus.DISABLED.value)
    other = make_user("diagnostic-other@example.gov", roles=("administrator",))
    target = (
        postgres_table("staging", "operator_reconciliation")
        if provider == "postgres"
        else FoundryUploadLocator(
            dataset_rid="ri.foundry.main.dataset.operator-review",
            branch="main",
            file_name="diagnostic.parquet",
        )
    )
    identity = "shared-postgres-endpoint" if provider == "postgres" else None
    resource_identity = diagnostic_resource_identity_for(provider, target, identity)
    legacy_identity = diagnostic_target_identity_for(provider, target)
    run_guard = {
        "user_id": other.id if provider == "postgres" else owner.id,
        "provider": provider,
        "destination": target,
        "connection_identity": identity,
    }
    resource_guard = {
        "user_id": run_guard["user_id"],
        "provider": provider,
        "resource_identity": resource_identity,
        "legacy_resource_identity": legacy_identity,
        "destination_locator": target,
    }
    with SessionLocal() as db:
        suite = LiveDiagnosticRun(
            user_id=owner.id, status="waiting_child", active_slot="deployment"
        )
        run = PipelineRun(
            user_id=owner.id,
            # The linked child also identifies diagnostic runs with an old or absent origin flag.
            definition_snapshot_json=json.dumps(
                {"destination_provider": provider, "destination": target.model_dump(by_alias=True)}
            ),
            destination_connection_identity=identity,
            status="failed_needs_reconciliation",
            error_code="publish_uncertain",
            data_impact="uncertain",
            reconciliation_required=True,
        )
        db.add_all([suite, run])
        db.flush()
        child = LiveDiagnosticChild(
            run_id=suite.id,
            user_id=owner.id,
            check_key="matrix.operator-review.seed",
            pipeline_run_id=run.id,
            idempotency_token="operator-review",
            dispatch_state="uncertain",
        )
        resource = LiveDiagnosticResource(
            run_id=suite.id,
            check_key="matrix.operator-review",
            provider=provider,
            resource_kind="pipeline_destination",
            resource_intent="diagnostic destination write",
            resource_identity=resource_identity,
            state="reconciliation_required",
            cleanup_status="needs_reconciliation",
        )
        sibling = LiveDiagnosticResource(
            run_id=suite.id,
            check_key="matrix.other-diagnostic",
            provider=provider,
            resource_kind="pipeline_destination",
            resource_intent="unrelated diagnostic destination",
            resource_identity="other-target-identity",
            state="reconciliation_required",
            cleanup_status="needs_reconciliation",
        )
        db.add_all([child, resource, sibling])
        db.commit()
        suite_id, run_id, child_id = suite.id, run.id, child.id
        resource_id, sibling_id = resource.id, sibling.id
        with pytest.raises(ValueError, match="unresolved transfer outcome"):
            require_destination_reconciled(db, **run_guard)

    capsys.readouterr()
    cleanup = ("confirm-diagnostic-cleanup", "--resource-id", resource_id)
    with pytest.raises(SystemExit) as missing_attestation:
        _run_cli(monkeypatch, *cleanup)
    assert missing_attestation.value.code == 2
    assert "--cleanup-confirmed" in capsys.readouterr().err
    with pytest.raises(SystemExit, match="Wait until the diagnostic suite finishes"):
        _run_cli(monkeypatch, *cleanup, "--cleanup-confirmed")
    with pytest.raises(SystemExit, match="Wait until the diagnostic suite finishes"):
        _run_cli(monkeypatch, "record-reconciliation", "--run-id", run_id, "--destination-checked")
    with SessionLocal() as db:
        run = db.get(PipelineRun, run_id)
        suite = db.get(LiveDiagnosticRun, suite_id)
        assert run is not None and run.reconciliation_reviewed_at is None and suite is not None
        assert db.scalar(select(AuditEvent).where(AuditEvent.event_type == _AUDIT_EVENT)) is None
        suite.status = "completed_with_failures"
        suite.active_slot = None
        db.commit()
        with pytest.raises(ValueError, match="Review the linked pipeline run"):
            resolve_diagnostic_resource(db, resource_id=resource_id, user_id=owner.id)
        db.rollback()

    with pytest.raises(SystemExit, match="Review the linked pipeline run"):
        _run_cli(monkeypatch, *cleanup, "--cleanup-confirmed")
    with SessionLocal() as db:
        resource = db.get(LiveDiagnosticResource, resource_id)
        assert resource is not None and resource.state == "reconciliation_required"
        assert (
            db.scalar(select(AuditEvent).where(AuditEvent.event_type == _CLEANUP_AUDIT_EVENT))
            is None
        )

    _run_cli(monkeypatch, "list-reconciliation-runs", "--provider", provider)
    listed = json.loads(capsys.readouterr().out)
    assert len(listed) == 1
    assert listed[0]["run_id"] == run_id
    assert listed[0]["review_pending"] is True
    assert listed[0]["diagnostic"] == {
        "suite_id": suite_id,
        "suite_status": "completed_with_failures",
        "check_key": "matrix.operator-review.seed",
        "cleanup_holds": [
            {
                "id": resource_id,
                "check_key": "matrix.operator-review",
                "state": "reconciliation_required",
                "cleanup_status": "needs_reconciliation",
            }
        ],
    }
    _run_cli(monkeypatch, "record-reconciliation", "--run-id", run_id, "--destination-checked")
    assert "review recorded" in capsys.readouterr().out

    _run_cli(monkeypatch, "list-reconciliation-runs", "--run-id", run_id)
    after_review = json.loads(capsys.readouterr().out)
    assert after_review[0]["review_pending"] is False
    assert after_review[0]["diagnostic"] == listed[0]["diagnostic"]

    with SessionLocal() as db:
        require_destination_reconciled(db, **run_guard)
        with pytest.raises(ValueError, match="held for reconciliation"):
            require_diagnostic_target_available(db, **resource_guard)
        run = db.get(PipelineRun, run_id)
        assert run is not None and run.status == "failed_needs_reconciliation"
        assert run.data_impact == "uncertain"
        resource = db.get(LiveDiagnosticResource, resource_id)
        child = db.get(LiveDiagnosticChild, child_id)
        assert resource is not None and resource.state == "reconciliation_required"
        assert resource.cleanup_status == "needs_reconciliation"
        assert child is not None and child.dispatch_state == "uncertain"
        audits = db.scalars(select(AuditEvent).where(AuditEvent.event_type == _AUDIT_EVENT)).all()
        assert len(audits) == 1
        details = json.loads(audits[0].detail)
        assert details["diagnostic_run"] is True
        assert details["diagnostic_suite_id"] == suite_id
        assert details["diagnostic_check_key"] == "matrix.operator-review.seed"
        # The browser path still requires the diagnostic owner.
        with pytest.raises(LookupError, match="Diagnostic resource not found"):
            resolve_diagnostic_resource(db, resource_id=resource_id, user_id=other.id)

    _run_cli(monkeypatch, *cleanup, "--cleanup-confirmed")
    assert "Hold released" in capsys.readouterr().out
    _run_cli(monkeypatch, *cleanup, "--cleanup-confirmed")
    assert "No cleanup hold is pending" in capsys.readouterr().out
    with SessionLocal() as db:
        resource = db.get(LiveDiagnosticResource, resource_id)
        sibling = db.get(LiveDiagnosticResource, sibling_id)
        child = db.get(LiveDiagnosticChild, child_id)
        assert resource is not None and resource.state == "resolved"
        assert resource.cleanup_status == "removed"
        assert child is not None and child.dispatch_state == "resolved"
        assert sibling is not None and sibling.state == "reconciliation_required"
        require_diagnostic_target_available(db, **resource_guard)
        audit = db.scalars(
            select(AuditEvent).where(AuditEvent.event_type == _CLEANUP_AUDIT_EVENT)
        ).one()
        assert audit.actor_user_id is None and audit.target_user_id == owner.id
        try:
            operator_account = pwd.getpwuid(os.geteuid()).pw_name
        except KeyError:
            operator_account = None
        assert json.loads(audit.detail) == {
            "run_id": suite_id,
            "resource_id": resource_id,
            "check_key": "matrix.operator-review",
            "provider": provider,
            "previous_state": "reconciliation_required",
            "source": "operator_command",
            "cleanup_confirmed": True,
            "operator_uid": os.geteuid(),
            "operator_account": operator_account,
            "user_id": owner.id,
        }
    _run_cli(monkeypatch, "list-reconciliation-runs", "--run-id", run_id)
    assert json.loads(capsys.readouterr().out) == []


def test_operator_cleanup_waits_for_a_transfer_even_if_child_link_was_not_recorded(
    access_app, make_user
) -> None:
    user = make_user("unlinked-cleanup@example.gov")
    with SessionLocal() as db:
        suite = LiveDiagnosticRun(user_id=user.id, status="completed_with_failures")
        db.add(suite)
        db.flush()
        child = LiveDiagnosticChild(
            user_id=user.id,
            run_id=suite.id,
            check_key="matrix.interrupted.seed",
            idempotency_token="cleanup-unlinked",
            dispatch_state="uncertain",
        )
        run = PipelineRun(
            user_id=user.id,
            idempotency_token=child.idempotency_token,
            definition_snapshot_json="{}",
            status="loading",
        )
        resource = LiveDiagnosticResource(
            run_id=suite.id,
            provider="postgres",
            check_key="matrix.interrupted",
            resource_kind="pipeline_destination",
            resource_intent="diagnostic destination write",
            state="reconciliation_required",
        )
        db.add_all([child, run, resource])
        db.commit()
        with pytest.raises(ValueError, match="Wait until the linked pipeline run finishes"):
            confirm_diagnostic_cleanup_as_operator(
                db, resource_id=resource.id, operator_uid=123, operator_account="operator"
            )
        assert resource.state == "reconciliation_required"
        assert child.dispatch_state == "uncertain"


def test_concurrent_operator_cleanup_records_one_audit_entry(access_app, make_user) -> None:
    owner = make_user("concurrent-cleanup@example.gov")
    with SessionLocal() as db:
        suite = LiveDiagnosticRun(user_id=owner.id, status="completed_with_failures")
        db.add(suite)
        db.flush()
        resource = LiveDiagnosticResource(
            run_id=suite.id,
            provider="postgres",
            check_key="matrix.concurrent-cleanup",
            resource_kind="pipeline_destination",
            resource_intent="diagnostic destination write",
            state="manual_cleanup",
        )
        db.add(resource)
        db.commit()
        resource_id = resource.id

    ready = Barrier(2)

    def confirm(uid: int) -> bool:
        with SessionLocal() as db:
            ready.wait()
            return confirm_diagnostic_cleanup_as_operator(
                db, resource_id=resource_id, operator_uid=uid, operator_account=None
            )

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(confirm, (123, 456))) == [False, True]
    with SessionLocal() as db:
        audit = db.scalars(
            select(AuditEvent).where(AuditEvent.event_type == _CLEANUP_AUDIT_EVENT)
        ).one()
        assert audit.target_user_id == owner.id
        assert json.loads(audit.detail)["operator_uid"] in {123, 456}


def test_operator_can_review_a_diagnostic_run_after_its_suite_was_pruned(
    access_app, make_user
) -> None:
    user = make_user("pruned-suite@example.gov")
    locator = postgres_table("staging", "retired_diagnostic")
    with SessionLocal() as db:
        run = PipelineRun(
            user_id=user.id,
            definition_snapshot_json=json.dumps(
                {"destination_provider": "postgres", "destination": locator.model_dump()}
            ),
            is_diagnostic=True,
            status="failed_needs_reconciliation",
        )
        db.add(run)
        db.commit()
        assert list_operator_reconciliations(db)[0]["diagnostic"]["suite_id"] is None
        assert record_operator_reconciliation(
            db, run_id=run.id, operator_uid=123, operator_account="operator"
        )
        assert run.reconciliation_reviewed_at is not None


def test_operator_cannot_review_a_diagnostic_before_its_child_link_is_recorded(
    access_app, make_user
) -> None:
    user = make_user("unlinked-child@example.gov")
    locator = postgres_table("staging", "unlinked_diagnostic")
    with SessionLocal() as db:
        suite = LiveDiagnosticRun(user_id=user.id, status="waiting_child", active_slot="deployment")
        db.add(suite)
        db.flush()
        pipeline = PipelineDefinition(
            user_id=user.id,
            name="Diagnostic transfer",
            source_provider="csv",
            source_dataset="fixture",
            destination_provider="postgres",
            write_mode="replace",
            diagnostic_suite_id=suite.id,
            diagnostic_check_key="matrix.unlinked",
        )
        run = PipelineRun(
            user_id=user.id,
            pipeline=pipeline,
            definition_snapshot_json=json.dumps(
                {"destination_provider": "postgres", "destination": locator.model_dump()}
            ),
            status="failed_needs_reconciliation",
        )
        db.add(run)
        db.commit()
        assert list_operator_reconciliations(db)[0]["diagnostic"]["suite_id"] == suite.id
        with pytest.raises(ValueError, match="Wait until the diagnostic suite finishes"):
            record_operator_reconciliation(
                db, run_id=run.id, operator_uid=123, operator_account="operator"
            )


@pytest.mark.parametrize("same_owner", [True, False])
def test_run_submission_discloses_the_blocking_run_id_only_to_its_owner(
    client, demo_connections, make_user, same_owner
) -> None:
    web_login(client)
    other = make_user("private-blocker@example.gov")
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert user is not None
        provider = "postgres"
        pipeline = save_pipeline(
            db,
            user=user,
            name="Blocked transfer",
            source_provider="postgres",
            source_namespace="public",
            source_object="asset_inventory",
            destination_provider=provider,
            destination_namespace="public",
            destination_object="readiness_events",
            write_mode="append",
            available_providers={"postgres"},
        )
        identity = destination_connection_identity(db, user_id=user.id, provider=provider)
        assert identity is not None
        blocker = PipelineRun(
            user_id=user.id if same_owner else other.id,
            definition_snapshot_json=json.dumps(
                {
                    "destination_provider": provider,
                    "destination": json.loads(pipeline.destination_locator_json),
                }
            ),
            destination_connection_identity=identity,
            status="failed_needs_reconciliation",
        )
        db.add(blocker)
        db.commit()
        blocker_id, pipeline_id = blocker.id, pipeline.id

    response = client.post(
        f"/api/ui/v1/pipelines/{pipeline_id}/runs",
        headers=csrf_headers(client),
        json={"idempotency_key": "blocked-run-disclosure"},
    )
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert "unresolved transfer outcome" in detail
    assert (blocker_id in detail) is same_owner
    if not same_owner:
        assert "deployment operator" in detail


def test_a_stale_review_cannot_overwrite_the_first_review(access_app, make_user) -> None:
    user = make_user("concurrent-review@example.gov")
    with SessionLocal() as first, SessionLocal() as second:
        run = PipelineRun(
            user_id=user.id, definition_snapshot_json="{}", status="failed_needs_reconciliation"
        )
        first.add(run)
        first.commit()
        stale = second.get(PipelineRun, run.id)
        assert stale is not None and stale.reconciliation_reviewed_at is None
        assert mark_reconciliation_reviewed(first, run) is True
        first.commit()
        first_review = run.reconciliation_reviewed_at
        assert mark_reconciliation_reviewed(second, stale) is False
        second.commit()
        second.refresh(stale)
        assert stale.reconciliation_reviewed_at == first_review
        assert len(stale.events) == 1
