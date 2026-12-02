"""LD-4 safe report projection and owner-scoped output regressions."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta
from html.parser import HTMLParser

import pytest
from sqlalchemy import select

from app import APP_VERSION
from app.database import SessionLocal
from app.domain.locators import (
    CsvUploadLocator,
    DefinitionSnapshot,
    PostgresReplacePolicy,
    postgres_table,
)
from app.models import (
    LiveDiagnosticChild,
    LiveDiagnosticPreview,
    LiveDiagnosticResource,
    LiveDiagnosticRun,
    PipelineDefinition,
    PipelineRun,
    User,
    utcnow,
)
from app.schema import head_revision
from app.services.diagnostic_reports import safe_http_status, safe_sqlstate
from app.services.live_diagnostics import format_readiness_report
from tests.helpers import ADMIN_EMAIL, ADMIN_PASSWORD, USER_PASSWORD, web_login


class _PreviewText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.inside = False
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "textarea" and dict(attrs).get("id") == "diagnostic-report-fallback":
            self.inside = True

    def handle_endtag(self, tag):
        if tag == "textarea":
            self.inside = False

    def handle_data(self, data):
        if self.inside:
            self.parts.append(data)


def preview_text(markup: str) -> str:
    parser = _PreviewText()
    parser.feed(markup)
    return "".join(parser.parts)


def _run(checks, **updates):
    fields = {
        "id": str(uuid.uuid4()),
        "user_id": str(uuid.uuid4()),
        "app_version": APP_VERSION,
        "mode": "demo",
        "suite_version": "readiness-v1",
        "status": "completed_with_gaps",
        "started_at": datetime(2026, 12, 1, 12),
        "finished_at": datetime(2026, 12, 1, 12, 0, 2),
        "checks_json": json.dumps(checks),
    }
    fields.update(updates)
    return LiveDiagnosticRun(**fields)


def test_versioned_report_distinguishes_outcomes_and_is_deterministic():
    fixtures = [
        ("deployment.database", "passed", "database_accessible"),
        ("deployment.schema", "failed", "schema_not_current"),
        ("deployment.spool", "skipped", "spool_not_configured"),
        ("mss.connection", "missing", "credentials_not_configured"),
        ("mss.catalog", "blocked", "connection_check_required"),
        ("mcscop.connection", "skipped", "diagnostic_cancelled"),
        ("mcscop.catalog", "skipped", "diagnostic_interrupted"),
        ("postgres.connection", "failed", "connection_unsupported"),
        ("postgres.catalog", "blocked", "connection_check_failed"),
        ("databricks.connection", "disabled", "provider_disabled"),
        ("databricks.compute", "skipped", "provider_disabled"),
        ("diagnostic.transfer.synthetic", "failed", "transfer_reconciliation_required"),
    ]
    run = _run(
        [
            {
                "key": key,
                "status": status,
                "code": code,
                "started_at": "2026-12-01T07:00:00-05:00",
                "completed_at": "2026-12-01T12:00:01+00:00",
                "details": {
                    "current_revision": head_revision(),
                    "expected_revision": head_revision(),
                },
            }
            for key, status, code in fixtures
        ]
    )
    text = format_readiness_report(run)
    assert text == format_readiness_report(run)
    assert text.endswith("\n")
    assert f"Application version: {APP_VERSION}" in text
    assert "Report format: report-v1" in text
    assert "Suite version: readiness-v1" in text
    assert f"Run reference: {run.id}" in text
    assert "Mode: demo" in text
    assert "Run status: completed_with_gaps" in text
    assert "Duration: 2000 ms" in text
    assert (
        "Started: 2026-12-01T12:00:00+00:00; finished: 2026-12-01T12:00:01+00:00; duration: 1000 ms"
        in text
    )
    assert f"Database revision: {head_revision()}; expected: {head_revision()}" in text
    assert "1 passed" in text and "1 failed" in text and "2 blocked" in text
    assert "1 cancelled" in text and "1 interrupted" in text and "1 unsupported" in text
    assert "1 needs_reconciliation" in text
    assert "Fixture: unavailable" in text
    assert "Linked transfer evidence unavailable" in text
    assert "Unreviewed child reconciliations: unavailable" in text


def test_unknown_malformed_and_sensitive_values_never_become_report_text():
    canary = "synthetic-report-canary"
    unrelated_reference = str(uuid.uuid4())
    checks = [
        {
            "key": "deployment.schema",
            "label": canary,
            "status": {"unknown": canary},
            "code": [canary],
            "started_at": canary,
            "details": {"current_revision": canary, "expected_revision": "0031_unknown_name"},
            "report_protocol": {"http_status": True, "sqlstate": canary},
        },
        {
            "key": "databricks.compute",
            "status": "passed",
            "code": "compute_ready",
            "details": {
                "compute_kind": [canary],
                "initial_compute_state": {"secret": canary},
                "last_compute_state": canary,
                "startup_outcome": canary,
                "pipeline_run_id": unrelated_reference,
                "pipeline_status": "succeeded",
                "verification": "verified",
                "credentials": canary,
                "provider_location": canary,
                "headers": canary,
                "sql": canary,
                "rows": [canary],
                "error": canary,
            },
        },
        {
            "key": "deployment.database",
            "status": "passed",
            "code": "database_accessible",
            "report_gates": {
                "databricks_enabled": True,
                "mss_writer_enabled": canary,
                canary: True,
            },
        },
        {
            "key": "diagnostic.transfer." + canary,
            "status": "succeeded",
            "details": {"pipeline_run_id": unrelated_reference},
        },
        {"key": "deployment.database", "label": canary, "status": "failed"},
        [canary],
        {"key": [canary], "status": canary},
    ]
    run = _run(
        checks,
        id=canary,
        app_version=canary,
        mode=canary,
        suite_version=canary,
        status="completed_with_failures",
    )
    report = format_readiness_report(run)
    for forbidden in (canary, unrelated_reference, "0031_unknown_name"):
        assert forbidden not in report
    assert "Run reference: unavailable" in report
    assert "Application version: unavailable" in report
    assert "Mode: unknown" in report
    assert "Database revision: unavailable; expected: unavailable" in report
    assert "databricks_enabled=true" in report
    assert "mss_writer_enabled=unavailable" in report
    assert "Unrecognized or omitted check records: 4" in report
    assert "Child run reference:" not in report
    assert "HTTP status:" not in report and "SQLSTATE:" not in report
    run.checks_json = "{not a valid result"
    assert "no checks recorded" in format_readiness_report(run)


@pytest.mark.parametrize(
    ("value", "expected"),
    [(200, 200), (599, 599), (600, None), (99, None), (True, None), ("503", None)],
)
def test_report_http_status_requires_bounded_integer(value, expected):
    assert safe_http_status(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("42501", "42501"),
        ("08001", "08001"),
        ("HY000", "HY000"),
        ("ZZZZZ", None),
        ([], None),
        ("permission", None),
    ],
)
def test_report_sqlstate_requires_recognized_code(value, expected):
    assert safe_sqlstate(value) == expected


def _seed_linked_evidence():
    """Create only local persistence evidence; no connector or pipeline dispatch."""
    canary = "synthetic-private-resource-canary"
    with SessionLocal() as db:
        owner = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert owner is not None
        run = _run(
            [],
            user_id=owner.id,
            submission_key=str(uuid.uuid4()),
            status="completed_with_failures",
            approval_digest="a" * 64,
        )
        db.add(run)
        db.flush()
        preview = LiveDiagnosticPreview(
            user_id=owner.id,
            approval_id=canary,
            approval_digest=run.approval_digest,
            scenario_id="csv-smoke-v1",
            submission_key=str(uuid.uuid4()),
            request_digest="b" * 64,
            provider="postgres",
            bindings_json=json.dumps(
                {
                    "source_provider": "csv",
                    "source_locator": {"fixture_id": "ld3-synthetic-v1", "version": "1"},
                    "cleanup": "automatic",
                    "private_credential": canary,
                }
            ),
            target_locator_json=json.dumps({"schema": canary}),
            resource_identity="c" * 64,
            preview_digest="d" * 64,
            status="accepted",
            accepted_suite_id=run.id,
            expires_at=utcnow() + timedelta(minutes=15),
        )
        db.add(preview)
        definition = PipelineDefinition(
            user_id=owner.id,
            name=canary,
            source_provider="csv",
            source_dataset="",
            destination_provider="postgres",
            write_mode="replace",
            diagnostic_suite_id=run.id,
            diagnostic_check_key="diagnostic.transfer.synthetic",
        )
        db.add(definition)
        db.flush()
        token = str(uuid.uuid4())
        child_run = PipelineRun(
            user_id=owner.id,
            idempotency_token=token,
            pipeline_definition_id=definition.id,
            definition_snapshot_json=DefinitionSnapshot(
                name="Synthetic report fixture",
                source_provider="csv",
                destination_provider="postgres",
                source=CsvUploadLocator(upload_id=str(uuid.uuid4()), checksum_sha256="a" * 64),
                destination=postgres_table("scratch", "synthetic"),
                write_policy=PostgresReplacePolicy(),
            ).model_dump_json(),
            status="failed_needs_reconciliation",
            stage="verifying",
            error_code="destination_permission_denied",
            last_safe_stage="verify",
            retryable=False,
            data_impact="uncertain",
            source_rows=6,
            source_rows_measured=True,
            loaded_rows=0,
            loaded_rows_measured=False,
            reconciliation_required=True,
            verification_json=json.dumps(
                {
                    "expected_rows": 6,
                    "destination_rows_after": 5,
                    "source_bytes": 64,
                    "loaded_bytes": 32,
                    "raw_rows": [canary],
                    "report_protocol": {"http_status": 403, "sqlstate": "42501"},
                }
            ),
        )
        db.add(child_run)
        db.flush()
        child = LiveDiagnosticChild(
            run_id=run.id,
            user_id=owner.id,
            check_key=definition.diagnostic_check_key,
            pipeline_definition_id=definition.id,
            pipeline_run_id=child_run.id,
            preview_id=preview.id,
            idempotency_token=token,
            dispatch_state="uncertain",
        )
        db.add(child)
        db.add(
            LiveDiagnosticResource(
                run_id=run.id,
                check_key=child.check_key,
                provider="postgres",
                resource_kind="table",
                resource_intent=json.dumps({"private": canary}),
                resource_identity=canary,
                remote_identity=canary,
                approval_digest=run.approval_digest,
                preview_id=preview.id,
                state="reconciliation_required",
                cleanup_status="needs_reconciliation",
            )
        )
        unrelated = PipelineDefinition(
            user_id=owner.id,
            name="Ordinary private pipeline",
            source_provider="mss",
            source_dataset="",
            destination_provider="postgres",
            write_mode="append",
        )
        db.add(unrelated)
        db.flush()
        unrelated_run = PipelineRun(
            user_id=owner.id,
            pipeline_definition_id=unrelated.id,
            definition_snapshot_json="{}",
            status="succeeded",
        )
        db.add(unrelated_run)
        db.flush()
        run.checks_json = json.dumps(
            [
                {
                    "key": "diagnostic.transfer.synthetic",
                    "status": "failed",
                    "code": "transfer_reconciliation_required",
                    "details": {
                        "pipeline_run_id": child_run.id,
                        "verification": "unverified",
                        "private": canary,
                    },
                },
                {
                    "key": "postgres.connection",
                    "status": "passed",
                    "code": "connection_available",
                    "details": {
                        "pipeline_run_id": unrelated_run.id,
                        "verification": "verified",
                        "private": canary,
                    },
                },
            ]
        )
        db.commit()
        return run.id, child_run.id, unrelated_run.id, canary


def test_owned_report_preview_and_download_project_linked_evidence(client, monkeypatch, make_user):
    suite_id, child_id, unrelated_id, canary = _seed_linked_evidence()
    from app.connectors import registry
    from app.services import secrets

    def forbidden(*args, **kwargs):
        pytest.fail("Opening a report must not resolve a connector or decrypt credentials")

    monkeypatch.setattr(secrets, "decrypt_user_credentials_for_run_with_revision", forbidden)
    monkeypatch.setattr(registry, "connection_tester_for", forbidden)
    monkeypatch.setattr(
        "app.ui.routes.diagnostics.decrypt_user_credentials_for_run_with_revision", forbidden
    )
    monkeypatch.setattr(
        "app.services.live_diagnostics.decrypt_user_credentials_for_run_with_revision", forbidden
    )
    web_login(client)
    page = client.get(f"/admin/diagnostics?run_id={suite_id}")
    assert page.status_code == 200
    report = client.get(f"/admin/diagnostics/runs/{suite_id}/report")
    assert report.status_code == 200
    assert report.headers["cache-control"] == "no-store"
    assert report.headers["x-content-type-options"] == "nosniff"
    assert report.headers["content-type"].startswith("text/plain")
    assert report.content == preview_text(page.text).encode("utf-8")
    assert f"Child run reference: {child_id}" in report.text
    assert "verification: unverified" in report.text
    assert "destination impact: uncertain" in report.text
    assert "expected rows: 6; observed destination rows: 5" in report.text
    assert "loaded rows: unavailable" in report.text
    assert "Route: csv -> postgres; write mode: replace; stage: verifying" in report.text
    assert (
        "Failure code: destination_permission_denied; last safe stage: verify; retryable: false"
        in report.text
    )
    assert "HTTP status: 403" in report.text
    assert "SQLSTATE: 42501" in report.text
    assert "Fixture: ld3-synthetic-v1 (version 1)" in report.text
    assert "Scenario: csv-smoke-v1" in report.text
    assert "Unreviewed child reconciliations: 1" in report.text
    assert (
        "unresolved holds: 1" in report.text
        and "cleanup: needs_reconciliation; policy: automatic" in report.text
    )
    assert f"/pipeline?run_id={child_id}" in page.text
    assert unrelated_id not in report.text and unrelated_id not in page.text
    assert canary not in report.text
    assert f"/pipeline?run_id={child_id}" not in report.text
    assert client.get(f"/pipeline?run_id={child_id}").status_code == 200

    # A later ledger update changes both surfaces, not previous exported bytes.
    with SessionLocal() as db:
        resource = db.scalar(
            select(LiveDiagnosticResource).where(LiveDiagnosticResource.run_id == suite_id)
        )
        assert resource is not None
        resource.state = "removed"
        resource.cleanup_status = "removed"
        db.commit()
    refreshed = client.get(f"/admin/diagnostics?run_id={suite_id}")
    downloaded = client.get(f"/admin/diagnostics/runs/{suite_id}/report")
    assert downloaded.content == preview_text(refreshed.text).encode()
    assert "unresolved holds: 0" in downloaded.text
    assert "cleanup: removed" in downloaded.text

    for roles, email in [
        (("administrator",), "report-other@example.gov"),
        (("user",), "report-user@example.gov"),
    ]:
        other = make_user(email, roles=roles)
        client.cookies.clear()
        web_login(client, other.email, USER_PASSWORD)
        denied = client.get(f"/admin/diagnostics/runs/{suite_id}/report")
        assert denied.status_code in {403, 404}
        assert child_id not in denied.text and suite_id not in denied.text
        assert client.get(f"/pipeline?run_id={child_id}").status_code == 404
    client.cookies.clear()
    denied = client.get(f"/admin/diagnostics/runs/{suite_id}/report")
    assert denied.status_code in {303, 401, 403}
    assert child_id not in denied.text


def test_report_child_link_is_revoked_with_administrator_role(client):
    from app.models import Role

    suite_id, child_id, _, _ = _seed_linked_evidence()
    web_login(client)
    with SessionLocal() as db:
        owner = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        regular = db.scalar(select(Role).where(Role.name == "user"))
        assert owner is not None and regular is not None
        owner.roles = [regular]
        db.commit()
    client.cookies.clear()
    web_login(client)
    assert client.get(f"/pipeline?run_id={child_id}").status_code == 404
    assert client.get(f"/admin/diagnostics/runs/{suite_id}/report").status_code == 403


def test_report_preview_and_child_link_keep_connect_mount(access_app):
    from fastapi.testclient import TestClient

    from tests.helpers import login_csrf_from

    suite_id, child_id, _, _ = _seed_linked_evidence()
    mount = "/content/data-mover"
    mounted = TestClient(
        access_app, root_path=mount, follow_redirects=False, client=("127.0.0.1", 50000)
    )
    try:
        login_page = mounted.get(f"{mount}/login")
        login = mounted.post(
            f"{mount}/login",
            data={
                "email": ADMIN_EMAIL,
                "password": ADMIN_PASSWORD,
                "next": "/profile",
                "preauth_csrf_token": login_csrf_from(login_page.text),
            },
        )
        assert login.status_code == 303
        page = mounted.get(f"{mount}/admin/diagnostics?run_id={suite_id}")
        assert page.status_code == 200
        assert f'href="{mount}/pipeline?run_id={child_id}"' in page.text
        assert f'href="{mount}/admin/diagnostics/runs/{suite_id}/report"' in page.text
        report = mounted.get(f"{mount}/admin/diagnostics/runs/{suite_id}/report")
        assert report.status_code == 200 and report.text == preview_text(page.text)
        assert mount not in report.text
    finally:
        mounted.close()


def test_report_rejects_unrelated_child_and_malformed_historical_records(client, make_user):
    suite_id, child_id, unrelated_id, canary = _seed_linked_evidence()
    other = make_user("unlinked-diagnostic-owner@example.gov", roles=("administrator",))
    with SessionLocal() as db:
        suite = db.get(LiveDiagnosticRun, suite_id)
        linked = db.scalar(
            select(LiveDiagnosticChild).where(LiveDiagnosticChild.run_id == suite_id)
        )
        assert suite is not None and linked is not None
        # Records that no longer agree with the owning suite are unavailable, not links.
        linked.user_id = other.id
        suite.checks_json = json.dumps(
            [
                {
                    "key": "deployment.schema",
                    "status": [],
                    "code": {},
                    "label": canary,
                    "details": {"current_revision": canary, "expected_revision": canary},
                },
                {
                    "key": "diagnostic.transfer.synthetic",
                    "status": "succeeded",
                    "code": "transfer_completed_unverified",
                    "details": {"pipeline_run_id": child_id, "verification": "verified"},
                },
                {"key": [canary], "status": {}},
            ]
        )
        db.commit()
    web_login(client)
    page = client.get(f"/admin/diagnostics?run_id={suite_id}")
    response = client.get(f"/admin/diagnostics/runs/{suite_id}/report")
    assert page.status_code == 200 and response.status_code == 200
    assert preview_text(page.text) == response.text
    for untrusted in (child_id, unrelated_id, canary):
        assert untrusted not in response.text
    assert f"/pipeline?run_id={child_id}" not in page.text
    assert "Linked transfer evidence unavailable or incomplete." in response.text
    assert "Unreviewed child reconciliations: unknown" in response.text
    assert "Fixture: unavailable" in response.text
    assert "Database revision: unavailable; expected: unavailable" in response.text


@pytest.mark.parametrize("record_state", ["unlinked", "unavailable", "missing", "readiness_only"])
def test_missing_child_and_cleanup_evidence_are_distinct_from_readiness(client, record_state):
    suite_id, _, _, _ = _seed_linked_evidence()
    with SessionLocal() as db:
        suite = db.get(LiveDiagnosticRun, suite_id)
        child = db.scalar(select(LiveDiagnosticChild).where(LiveDiagnosticChild.run_id == suite_id))
        resource = db.scalar(
            select(LiveDiagnosticResource).where(LiveDiagnosticResource.run_id == suite_id)
        )
        assert suite is not None and child is not None and resource is not None
        db.delete(resource)
        if record_state == "unlinked":
            child.pipeline_run_id = None
        elif record_state == "unavailable":
            child.pipeline_definition_id = None
        else:
            db.delete(child)
        if record_state == "readiness_only":
            suite.checks_json = json.dumps(
                [{"key": "deployment.database", "status": "passed", "code": "database_accessible"}]
            )
        db.commit()
        report = format_readiness_report(suite, db=db)
    if record_state == "readiness_only":
        assert "Fixture: not applicable (no linked transfer)" in report
        assert "No verified linked diagnostic transfers." in report
        assert "Unreviewed child reconciliations: 0" in report
        assert "Cleanup evidence: no tracked resources (not applicable)" in report
    else:
        assert "Fixture: unavailable" in report
        assert "Linked transfer evidence unavailable or incomplete." in report
        assert "Unreviewed child reconciliations: unknown" in report
        assert "Cleanup evidence: unavailable (no tracked resource records)" in report
        assert "Child run reference:" not in report


def test_report_excludes_inconsistent_child_dispatch_identity(client):
    suite_id, child_id, _, _ = _seed_linked_evidence()
    with SessionLocal() as db:
        suite = db.get(LiveDiagnosticRun, suite_id)
        child = db.scalar(select(LiveDiagnosticChild).where(LiveDiagnosticChild.run_id == suite_id))
        assert suite is not None and child is not None
        # A legacy inconsistency must not be mistaken for verified evidence.
        child.idempotency_token = str(uuid.uuid4())
        db.commit()
        report = format_readiness_report(suite, db=db)
        assert "Linked transfer evidence unavailable or incomplete." in report
        assert child_id not in report
        assert "Unreviewed child reconciliations: unknown" in report


def test_cleanup_summary_totals_cover_omitted_entries(client, monkeypatch):
    from app.services import diagnostic_reports

    suite_id, _, _, _ = _seed_linked_evidence()
    with SessionLocal() as db:
        suite = db.get(LiveDiagnosticRun, suite_id)
        resource = db.scalar(
            select(LiveDiagnosticResource).where(LiveDiagnosticResource.run_id == suite_id)
        )
        assert suite is not None and resource is not None
        resource.state = "removed"
        resource.cleanup_status = "removed"
        db.add(
            LiveDiagnosticResource(
                run_id=suite_id,
                check_key="diagnostic.transfer.synthetic",
                provider="postgres",
                resource_kind="table",
                resource_intent="{}",
                state="uncertain",
                cleanup_status="needs_reconciliation",
                created_at=utcnow() + timedelta(seconds=5),
            )
        )
        db.commit()
        monkeypatch.setattr(diagnostic_reports, "MAX_CHECKS", 1)
        text = format_readiness_report(suite, db=db)
        assert "Cleanup resources: 2; unresolved holds: 1" in text
        assert "Additional cleanup evidence omitted" in text
        assert "resource state: uncertain" not in text


def test_child_progress_projection_updates_for_active_runs(client):
    from app.services.diagnostic_reports import child_display_facts, verified_child_runs

    suite_id, child_id, _, _ = _seed_linked_evidence()
    with SessionLocal() as db:
        suite = db.get(LiveDiagnosticRun, suite_id)
        pipeline = db.get(PipelineRun, child_id)
        assert suite is not None and pipeline is not None
        pipeline.status = "loading"
        pipeline.stage = "transfer"
        pipeline.data_impact = "uncertain"
        db.flush()
        (child,) = verified_child_runs(db, suite)
        facts = child_display_facts(child, {})
        assert (facts.status, facts.stage, facts.impact, facts.verification) == (
            "loading",
            "transfer",
            "uncertain",
            "pending",
        )
        pipeline.status = "verifying"
        pipeline.stage = "verify"
        db.flush()
        facts = child_display_facts(child, {})
        assert (facts.status, facts.stage, facts.verification) == ("verifying", "verify", "pending")


@pytest.mark.parametrize(
    ("state", "code", "startup"),
    [
        ("RUNNING", "compute_ready", "already_running"),
        ("STOPPED", "compute_start_not_authorized", "not_requested"),
        ("STOPPED", "sql_operations_disabled", "not_requested"),
    ],
)
def test_historical_compute_report_uses_recorded_management_observation(state, code, startup):
    suite = _run(
        [
            {
                "key": "databricks.connection",
                "status": "passed",
                "code": "management_api_available",
                "details": {"compute_state": state, "compute_kind": "warehouse"},
            },
            {
                "key": "databricks.compute",
                "status": "passed" if code == "compute_ready" else "blocked",
                "code": code,
            },
        ]
    )
    text = format_readiness_report(suite)
    assert (
        f"Compute kind: warehouse; initial state: {state}; last observed state: {state}; startup: {startup}"
        in text
    )


def test_pipeline_failure_records_validated_report_protocol_facts(client):
    from app.connectors.errors import TransferErrorCode
    from app.services.pipeline_runs import fail_run

    suite_id, child_id, _, canary = _seed_linked_evidence()
    with SessionLocal() as db:
        suite = db.get(LiveDiagnosticRun, suite_id)
        pipeline = db.get(PipelineRun, child_id)
        assert suite is not None and pipeline is not None
        pipeline.status = "verifying"
        pipeline.stage = "verify"
        db.commit()
        fail_run(
            db,
            pipeline,
            code=TransferErrorCode.PROVIDER_UNAVAILABLE,
            summary=canary,
            http_status=503,
            sqlstate="08001",
            provider_correlation_id=canary,
            retryable=True,
            verification_facts={"report_protocol": {"http_status": 400, "sqlstate": "HY000"}},
        )
        report = format_readiness_report(suite, db=db)
        assert "Failure code: provider_unavailable; last safe stage: verify" in report
        assert "HTTP status: 503" in report and "SQLSTATE: 08001" in report
        assert "HTTP status: 400" not in report and "SQLSTATE: HY000" not in report
        assert canary not in report


def test_active_child_progress_appears_on_page_and_polling_fragment(client):
    suite_id, child_id, unrelated_id, _ = _seed_linked_evidence()
    with SessionLocal() as db:
        suite = db.get(LiveDiagnosticRun, suite_id)
        linked = db.scalar(
            select(LiveDiagnosticChild).where(LiveDiagnosticChild.run_id == suite_id)
        )
        pipeline = db.get(PipelineRun, child_id)
        assert suite is not None and linked is not None and pipeline is not None
        suite.status = "waiting_child"
        suite.finished_at = None
        suite.deadline_at = utcnow() + timedelta(minutes=10)
        linked.dispatch_state = "linked"
        pipeline.status = "loading"
        pipeline.stage = "transfer"
        pipeline.started_at = utcnow()
        pipeline.lease_token = str(uuid.uuid4())
        pipeline.lease_expires_at = utcnow() + timedelta(minutes=5)
        db.commit()
    web_login(client)
    page = client.get(f"/admin/diagnostics?run_id={suite_id}")
    assert page.status_code == 200
    assert f"Pipeline run {child_id} · loading · stage: transfer" in page.text
    assert "verification: pending" in page.text
    assert unrelated_id not in page.text
    assert 'id="diagnostic-report-fallback"' not in page.text

    with SessionLocal() as db:
        pipeline = db.get(PipelineRun, child_id)
        assert pipeline is not None
        pipeline.status = "verifying"
        pipeline.stage = "verify"
        db.commit()
    fragment = client.get(
        f"/admin/diagnostics/runs/{suite_id}",
        headers={"HX-Request": "true", "HX-Target": "#diagnostic-run"},
    )
    assert fragment.status_code == 200
    assert f"Pipeline run {child_id} · verifying · stage: verify" in fragment.text
    assert "verification: pending" in fragment.text
