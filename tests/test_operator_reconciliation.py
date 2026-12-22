"""Deployment operator recovery for PostgreSQL and Foundry transfer holds."""

import json
import os
import sys

import pytest
from sqlalchemy import select

from app import cli
from app.connectors.locators import FoundryUploadLocator, postgres_table
from app.database import SessionLocal
from app.models import AuditEvent, PipelineRun, PipelineRunEvent, User, UserStatus, utcnow
from app.services.destination_identity import destination_connection_identity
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


def test_operator_command_keeps_active_and_diagnostic_runs_out_of_reconciliation(
    access_app, make_user
) -> None:
    user = make_user("scope@example.gov")
    snapshot = json.dumps(
        {
            "destination_provider": "postgres",
            "destination": postgres_table("public", "scratch").model_dump(mode="json"),
        }
    )
    with SessionLocal() as db:
        active = PipelineRun(user_id=user.id, definition_snapshot_json=snapshot, status="loading")
        diagnostic = PipelineRun(
            user_id=user.id,
            definition_snapshot_json=snapshot,
            is_diagnostic=True,
            status="failed_needs_reconciliation",
        )
        db.add_all([active, diagnostic])
        db.commit()
        with pytest.raises(ValueError, match="Only a failed or cancelled run"):
            record_operator_reconciliation(
                db, run_id=active.id, operator_uid=123, operator_account="test"
            )
        with pytest.raises(LookupError, match="No ordinary PostgreSQL or Foundry run"):
            record_operator_reconciliation(
                db, run_id=diagnostic.id, operator_uid=123, operator_account="test"
            )
        assert db.scalar(select(AuditEvent).where(AuditEvent.event_type == _AUDIT_EVENT)) is None
        assert list_operator_reconciliations(db) == []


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
