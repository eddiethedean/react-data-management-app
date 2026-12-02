from __future__ import annotations

import json
from datetime import timedelta
from html.parser import HTMLParser
from typing import cast
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import APP_VERSION
from app.database import SessionLocal
from app.models import (
    AuditEvent,
    LiveDiagnosticChild,
    LiveDiagnosticResource,
    LiveDiagnosticRun,
    PipelineCatalogCache,
    PipelineDefinition,
    PipelineRun,
    PipelineRunStatus,
    User,
    UserSecret,
    utcnow,
)
from app.schema import head_revision
from app.services.secrets import store_user_credentials
from tests.helpers import ADMIN_EMAIL, ADMIN_PASSWORD, csrf_from, login_csrf_from, web_login


def hidden_input_value(markup: str, name: str) -> str:
    class InputFinder(HTMLParser):
        value = ""

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            attributes = dict(attrs)
            if tag == "input" and attributes.get("name") == name:
                self.value = attributes.get("value") or ""

    parser = InputFinder()
    parser.feed(markup)
    assert parser.value
    return parser.value


def process_queued_diagnostic_run(client: TestClient) -> bool:
    """Drive one queued suite through the same supervisor entrypoint as production."""
    from app.services.pipeline_tasks import process_pending_diagnostic_run_background

    return process_pending_diagnostic_run_background(cast(FastAPI, client.app).state.execution)


def test_slow_provider_check_keeps_diagnostic_lease_alive(
    access_app,
    demo_connections,
    monkeypatch,
) -> None:
    import threading

    from app.config import get_settings
    from app.services import live_diagnostics as diagnostics

    settings = get_settings()
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert user is not None
        user_id = user.id
        run_id = diagnostics.create_diagnostic_run(db, user=user, settings=settings).id

    now = utcnow()
    elapsed = [0]
    renewed = threading.Event()
    original_heartbeat = diagnostics._heartbeat_diagnostic_lease
    original_check = diagnostics._test_diagnostic_connection
    monkeypatch.setattr(diagnostics, "utcnow", lambda: now + timedelta(seconds=elapsed[0]))
    monkeypatch.setattr(diagnostics, "RUN_HEARTBEAT_SECONDS", 0.01)

    def heartbeat(sessions, run_id, worker_token):
        before = elapsed[0]
        result = original_heartbeat(sessions, run_id, worker_token)
        if result and before == 299:
            renewed.set()
        return result

    def slow_check(*args, **kwargs):
        result = original_check(*args, **kwargs)
        if elapsed[0] == 0:
            elapsed[0] = 299
            assert renewed.wait(5), "The diagnostic lease was not renewed during provider I/O"
            elapsed[0] = 301
            with SessionLocal() as db:
                diagnostics.reconcile_stale_diagnostic_runs(db, user_id=user_id)
                run = db.get(LiveDiagnosticRun, run_id)
                assert run is not None and run.status == "running"
        return result

    monkeypatch.setattr(diagnostics, "_heartbeat_diagnostic_lease", heartbeat)
    monkeypatch.setattr(diagnostics, "_test_diagnostic_connection", slow_check)
    diagnostics._execute_diagnostic_checks(run_id, settings)

    with SessionLocal() as db:
        run = db.get(LiveDiagnosticRun, run_id)
        assert run is not None
        assert run.status == "completed_with_gaps"  # No spool directory in the test environment.
        assert all(
            item["status"] not in {"pending", "running"} for item in json.loads(run.checks_json)
        )
    assert not any(t.name == f"diagnostic-lease-{run_id[:8]}" for t in threading.enumerate())


def test_queued_diagnostic_runs_execute_from_the_supervisor_without_a_page_visit(
    access_app,
) -> None:
    from app.config import get_settings
    from app.services.live_diagnostics import create_diagnostic_run
    from app.services.pipeline_tasks import process_pending_diagnostic_run_background

    with SessionLocal() as db:
        admin = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert admin is not None
        run = create_diagnostic_run(
            db,
            user=admin,
            settings=get_settings(),
            submission_key="supervisor-without-page-visit",
        )
        run_id = run.id

    runtime = access_app.state.execution
    assert process_pending_diagnostic_run_background(runtime) is True
    with SessionLocal() as db:
        run = db.get(LiveDiagnosticRun, run_id)
        assert run is not None
        assert run.status == "completed_with_gaps"
        assert run.active_slot is None
        assert run.worker_token is None
    assert process_pending_diagnostic_run_background(runtime) is False


@pytest.mark.parametrize("lost", ["expired", "replaced", "finished"])
def test_diagnostic_heartbeat_cannot_revive_lost_ownership(access_app, lost) -> None:
    from app.config import get_settings
    from app.services import live_diagnostics as diagnostics

    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert user is not None
        run_id = diagnostics.create_diagnostic_run(db, user=user, settings=get_settings()).id
    token = diagnostics._claim_diagnostic_run(run_id)
    assert token is not None
    with SessionLocal() as db:
        run = db.get(LiveDiagnosticRun, run_id)
        assert run is not None
        if lost == "expired":
            run.lease_expires_at = utcnow() - timedelta(seconds=1)
        elif lost == "replaced":
            run.worker_token = "another-worker"
        else:
            run.status = "succeeded"
        db.commit()
        deadline = run.lease_expires_at
    assert not diagnostics._heartbeat_diagnostic_lease(SessionLocal, run_id, token)
    with SessionLocal() as db:
        run = db.get(LiveDiagnosticRun, run_id)
        assert run is not None and run.lease_expires_at == deadline


@pytest.mark.parametrize(
    "access_app", ["sqlite", pytest.param("postgres", marks=pytest.mark.postgres)], indirect=True
)
def test_admin_can_run_and_reopen_owner_scoped_diagnostics(client, make_user) -> None:
    web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    page = client.get("/admin/diagnostics")
    assert page.status_code == 200
    assert "Live connection diagnostics" in page.text
    assert "Run connection checks" in page.text
    assert 'data-diagnostic-run-form="true"' in page.text
    assert 'class="data-mover-visually-hidden"' in page.text
    assert "Manage connections" in page.text

    started = client.post(
        "/admin/diagnostics/run",
        data={"csrf_token": csrf_from(page.text)},
        follow_redirects=False,
    )
    assert started.status_code == 303
    assert process_queued_diagnostic_run(client)
    location = urlparse(started.headers["location"])
    run_id = parse_qs(location.query)["run_id"][0]

    reopened = client.get(started.headers["location"])
    assert reopened.status_code == 200
    assert run_id in reopened.text
    assert "Application database" in reopened.text
    assert "PostgreSQL connection" in reopened.text
    assert "No credentials are saved for this provider." in reopened.text
    assert "Copy report" in reopened.text
    assert 'data-diagnostic-copy="true"' in reopened.text
    assert 'id="diagnostic-report-fallback-container"' in reopened.text
    assert "Download report" in reopened.text
    report = client.get(f"/admin/diagnostics/runs/{run_id}/report")
    assert report.status_code == 200
    assert report.headers["content-type"].startswith("text/plain")
    assert report.headers["cache-control"] == "no-store"
    assert "Data Mover deployment readiness report" in report.text
    assert "Run status: completed_with_gaps" in report.text
    assert "Results:" in report.text
    assert "Database revision:" in report.text

    with SessionLocal() as db:
        run = db.scalar(select(LiveDiagnosticRun).where(LiveDiagnosticRun.id == run_id))
        assert run is not None
        assert run.status == "completed_with_gaps"
        assert run.app_version == APP_VERSION
        checks = json.loads(run.checks_json)
        assert (
            next(check for check in checks if check["key"] == "deployment.database")["status"]
            == "passed"
        )
        assert (
            next(check for check in checks if check["key"] == "postgres.connection")["status"]
            == "missing"
        )
        schema_check = next(check for check in checks if check["key"] == "deployment.schema")
        assert schema_check["details"]["expected_revision"] == head_revision()
        assert schema_check["details"]["current_revision"] == head_revision()
    assert reopened.text.index("Recent diagnostic runs") < reopened.text.index("Deployment")

    make_user(
        "diagnostics-other-admin@example.gov",
        password=ADMIN_PASSWORD,
        roles=("administrator",),
    )
    client.post(
        "/logout",
        data={"csrf_token": csrf_from(page.text)},
        follow_redirects=False,
    )
    web_login(client, "diagnostics-other-admin@example.gov", ADMIN_PASSWORD)
    assert client.get(started.headers["location"]).status_code == 404
    assert client.get(f"/admin/diagnostics/runs/{run_id}").status_code == 404
    assert client.get(f"/admin/diagnostics/runs/{run_id}/report").status_code == 404


def test_legacy_gap_status_is_displayed_separately_from_failures() -> None:
    from app.services.live_diagnostics import (
        diagnostic_check_counts,
        diagnostic_checks_for_display,
        diagnostic_run_status,
        format_readiness_report,
    )

    gap_run = LiveDiagnosticRun(
        id="diagnostic-gap-run",
        user_id="diagnostic-admin",
        app_version=APP_VERSION,
        status="completed_with_failures",
        mode="live",
        checks_json=json.dumps(
            [
                {"key": "postgres.connection", "status": "missing"},
                {"key": "postgres.catalog", "status": "blocked"},
            ]
        ),
    )
    failed_run = LiveDiagnosticRun(
        id="diagnostic-failed-run",
        user_id="diagnostic-admin",
        app_version=APP_VERSION,
        status="completed_with_failures",
        mode="live",
        checks_json=json.dumps(
            [{"key": "mss.connection", "status": "failed", "code": "permission_denied"}]
        ),
    )
    deadline_run = LiveDiagnosticRun(
        id="diagnostic-deadline-run",
        user_id="diagnostic-admin",
        app_version=APP_VERSION,
        status="completed_with_failures",
        mode="live",
        checks_json=json.dumps(
            [
                {
                    "key": "postgres.catalog",
                    "status": "skipped",
                    "code": "diagnostic_deadline_expired",
                }
            ]
        ),
    )

    assert diagnostic_run_status(gap_run) == "completed_with_gaps"
    assert "Run status: completed_with_gaps" in format_readiness_report(gap_run)
    assert diagnostic_run_status(failed_run) == "completed_with_failures"
    assert diagnostic_run_status(deadline_run) == "completed_with_failures"
    assert "Run status: completed_with_failures" in format_readiness_report(deadline_run)

    legacy_missing_foundry = LiveDiagnosticRun(
        id="diagnostic-foundry-gap-run",
        user_id="diagnostic-admin",
        app_version=APP_VERSION,
        status="completed_with_failures",
        mode="live",
        checks_json=json.dumps(
            [
                {
                    "key": "mss.connection",
                    "status": "failed",
                    "code": "default_dataset_not_configured",
                },
                {
                    "key": "mss.catalog",
                    "status": "failed",
                    "code": "default_dataset_not_configured",
                },
            ]
        ),
    )
    displayed_checks = diagnostic_checks_for_display(legacy_missing_foundry)

    assert diagnostic_run_status(legacy_missing_foundry) == "completed_with_gaps"
    assert (
        diagnostic_check_counts(
            legacy_missing_foundry.checks_json,
            run_status=legacy_missing_foundry.status,
        )["missing"]
        == 1
    )
    assert displayed_checks == [
        {"key": "mss.connection", "status": "missing", "code": "default_dataset_not_configured"},
        {"key": "mss.catalog", "status": "blocked", "code": "default_dataset_not_configured"},
    ]
    assert "Run status: completed_with_gaps" in format_readiness_report(legacy_missing_foundry)


def test_readiness_report_excludes_saved_connection_values(client) -> None:
    from app.config import get_settings

    web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    with SessionLocal() as db:
        admin = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert admin is not None
        store_user_credentials(
            db,
            get_settings(),
            user=admin,
            provider="postgres",
            credentials={
                "host": "warehouse-secret.example",
                "port": "5432",
                "database": "diagnostic-report",
                "username": "report-user",
                "password": "diagnostic-report-secret-canary",
                "sslmode": "verify-full",
            },
        )
        postgres_secret = db.scalar(
            select(UserSecret).where(
                UserSecret.user_id == admin.id,
                UserSecret.provider == "postgres",
            )
        )
        assert postgres_secret is not None
        postgres_secret.validation_status = "connected"
        postgres_secret.validation_code = "previous_manual_check"
        postgres_secret.validation_reference = "previous-reference"
        postgres_secret.validation_message = "Previous connection health result."
        postgres_secret.validation_check_id = "previous-check-id"
        db.commit()

    page = client.get("/admin/diagnostics")
    started = client.post(
        "/admin/diagnostics/run",
        data={"csrf_token": csrf_from(page.text)},
        follow_redirects=False,
    )
    run_id = parse_qs(urlparse(started.headers["location"]).query)["run_id"][0]
    active_report = client.get(f"/admin/diagnostics/runs/{run_id}/report")
    assert active_report.status_code == 409
    assert process_queued_diagnostic_run(client)
    report = client.get(f"/admin/diagnostics/runs/{run_id}/report")

    assert report.status_code == 200
    assert "PostgreSQL catalog access" in report.text
    assert "diagnostic-report-secret-canary" not in report.text
    assert "warehouse-secret.example" not in report.text
    assert "report-user" not in report.text
    with SessionLocal() as db:
        admin = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert admin is not None
        postgres_secret = db.scalar(
            select(UserSecret).where(
                UserSecret.user_id == admin.id,
                UserSecret.provider == "postgres",
            )
        )
        assert postgres_secret is not None
        assert postgres_secret.validation_status == "connected"
        assert postgres_secret.validation_code == "previous_manual_check"
        assert postgres_secret.validation_reference == "previous-reference"
        assert postgres_secret.validation_message == "Previous connection health result."
        assert postgres_secret.validation_check_id == "previous-check-id"


def test_non_admin_cannot_access_live_diagnostics(client, make_user) -> None:
    from tests.helpers import USER_PASSWORD

    make_user("diagnostics-user@example.gov")
    web_login(client, "diagnostics-user@example.gov", USER_PASSWORD)
    response = client.get("/admin/diagnostics")
    assert response.status_code == 403


def test_diagnostics_navigation_and_run_links_keep_connect_mount(access_app) -> None:
    mounted_client = TestClient(
        access_app,
        root_path="/content/data-mover",
        follow_redirects=False,
        client=("127.0.0.1", 50000),
    )
    mount = "/content/data-mover"
    login_page = mounted_client.get(f"{mount}/login")
    login = mounted_client.post(
        f"{mount}/login",
        data={
            "email": ADMIN_EMAIL,
            "password": ADMIN_PASSWORD,
            "next": "/profile",
            "preauth_csrf_token": login_csrf_from(login_page.text),
        },
    )
    assert login.status_code == 303

    page = mounted_client.get(f"{mount}/admin/diagnostics")

    assert page.status_code == 200
    assert f'href="{mount}/security"' in page.text
    assert f'action="{mount}/admin/diagnostics/run"' in page.text

    started = mounted_client.post(
        f"{mount}/admin/diagnostics/run",
        data={"csrf_token": csrf_from(page.text)},
        follow_redirects=False,
    )
    assert started.status_code == 303
    assert started.headers["location"].startswith(f"{mount}/admin/diagnostics?run_id=")
    run_id = parse_qs(urlparse(started.headers["location"]).query)["run_id"][0]
    reopened = mounted_client.get(started.headers["location"])
    assert reopened.status_code == 200
    assert f'hx-get="{mount}/admin/diagnostics/runs/{run_id}"' in reopened.text

    with SessionLocal() as db:
        run = db.get(LiveDiagnosticRun, run_id)
        assert run is not None
        run.status = "succeeded"
        run.active_slot = None
        run.finished_at = utcnow()
        db.commit()

    finished = mounted_client.get(
        f"{mount}/admin/diagnostics/runs/{run_id}",
        headers={"HX-Request": "true", "HX-Target": "#diagnostic-run"},
    )
    assert finished.status_code == 200
    assert "hx-swap-oob" in finished.text
    assert f'href="{mount}/admin/diagnostics/runs/{run_id}/report"' in finished.text
    report = mounted_client.get(f"{mount}/admin/diagnostics/runs/{run_id}/report")
    assert report.status_code == 200

    history_reopen = mounted_client.get(f"{mount}/admin/diagnostics?run_id={run_id}")
    assert history_reopen.status_code == 200
    assert f"Run {run_id}" in history_reopen.text


def test_queued_diagnostic_fragment_renders_polling_root(client) -> None:
    web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    page = client.get("/admin/diagnostics")
    started = client.post(
        "/admin/diagnostics/run",
        data={"csrf_token": csrf_from(page.text)},
        follow_redirects=False,
    )
    run_id = parse_qs(urlparse(started.headers["location"]).query)["run_id"][0]

    fragment = client.get(
        f"/admin/diagnostics/runs/{run_id}",
        headers={"HX-Request": "true", "HX-Target": "#diagnostic-run"},
    )

    assert fragment.status_code == 200
    assert 'id="diagnostic-run"' in fragment.text
    assert "queued" in fragment.text
    assert "every 2s" in fragment.text

    with SessionLocal() as db:
        run = db.get(LiveDiagnosticRun, run_id)
        assert run is not None
        run.status = "succeeded"
        run.active_slot = None
        run.finished_at = utcnow()
        db.commit()

    terminal = client.get(
        f"/admin/diagnostics/runs/{run_id}",
        headers={"HX-Request": "true", "HX-Target": "#diagnostic-run"},
    )
    assert terminal.status_code == 200
    assert "hx-swap-oob" in terminal.text
    assert "diagnostic-announcement" in terminal.text
    assert "succeeded" in terminal.text
    assert terminal.text.count('id="diagnostic-checks"') == 1
    assert terminal.text.count('id="diagnostic-resources"') == 1

    busy_notice = client.get("/admin/diagnostics?notice=run-busy")
    assert busy_notice.status_code == 200
    assert 'data-diagnostic-busy-notice="true"' in busy_notice.text
    ordinary_page = client.get("/admin/diagnostics")
    assert 'data-diagnostic-busy-notice="true"' not in ordinary_page.text


def test_cancel_diagnostic_run_is_owner_only_and_csrf_protected(client, make_user) -> None:
    web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    page = client.get("/admin/diagnostics")
    started = client.post(
        "/admin/diagnostics/run",
        data={"csrf_token": csrf_from(page.text)},
        follow_redirects=False,
    )
    run_id = parse_qs(urlparse(started.headers["location"]).query)["run_id"][0]
    cancelled = client.post(
        f"/admin/diagnostics/runs/{run_id}/cancel",
        data={"csrf_token": csrf_from(page.text)},
        follow_redirects=False,
    )
    assert cancelled.status_code == 303
    with SessionLocal() as db:
        run = db.get(LiveDiagnosticRun, run_id)
        assert run is not None
        assert run.cancel_requested_at is not None

    make_user(
        "diagnostic-cancel-other-admin@example.gov",
        password=ADMIN_PASSWORD,
        roles=("administrator",),
    )
    client.post(
        "/logout",
        data={"csrf_token": csrf_from(page.text)},
        follow_redirects=False,
    )
    web_login(client, "diagnostic-cancel-other-admin@example.gov", ADMIN_PASSWORD)
    other_page = client.get("/admin/diagnostics")
    forbidden = client.post(
        f"/admin/diagnostics/runs/{run_id}/cancel",
        data={"csrf_token": csrf_from(other_page.text)},
        follow_redirects=False,
    )
    assert forbidden.status_code == 404


def test_cancel_request_is_visible_while_the_active_check_stops(client) -> None:
    from app.config import get_settings
    from app.services.live_diagnostics import create_diagnostic_run

    web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    page = client.get("/admin/diagnostics")
    with SessionLocal() as db:
        admin = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert admin is not None
        run = create_diagnostic_run(
            db,
            user=admin,
            settings=get_settings(),
            submission_key="cancel-progress-feedback",
        )
        run.status = "running"
        run.worker_token = "diagnostic-active-worker"
        run.started_at = utcnow()
        run.lease_expires_at = utcnow() + timedelta(minutes=5)
        db.commit()
        run_id = run.id

    cancelled = client.post(
        f"/admin/diagnostics/runs/{run_id}/cancel",
        data={"csrf_token": csrf_from(page.text)},
        follow_redirects=False,
    )
    assert cancelled.status_code == 303
    progress = client.get(
        f"/admin/diagnostics/runs/{run_id}",
        headers={"HX-Request": "true", "HX-Target": "#diagnostic-run"},
    )

    assert progress.status_code == 200
    assert "Cancellation requested. The current operation is stopping safely." in progress.text
    assert "Cancelling diagnostic run…" in progress.text
    assert "disabled" in progress.text


def test_stale_diagnostic_run_returns_unfinished_checks_to_queue(client) -> None:
    from app.services.live_diagnostics import DiagnosticLeaseLost, reconcile_stale_diagnostic_runs

    web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    page = client.get("/admin/diagnostics")
    started = client.post(
        "/admin/diagnostics/run",
        data={"csrf_token": csrf_from(page.text)},
        follow_redirects=False,
    )
    run_id = parse_qs(urlparse(started.headers["location"]).query)["run_id"][0]

    with SessionLocal() as db:
        run = db.get(LiveDiagnosticRun, run_id)
        assert run is not None
        checks = json.loads(run.checks_json)
        checks[0].update(status="passed", code="database_accessible")
        checks[1].update(status="running", code="spool_timeout")
        checks[2].update(status="pending")
        run.checks_json = json.dumps(checks)
        run.status = "running"
        run.worker_token = "stale-worker-token"
        run.lease_expires_at = utcnow() - timedelta(seconds=1)
        db.commit()

    with SessionLocal() as db:
        admin = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert admin is not None
        reconcile_stale_diagnostic_runs(db, user_id=admin.id)
        run = db.get(LiveDiagnosticRun, run_id)
        assert run is not None
        assert run.status == "queued"
        recovered_checks = json.loads(run.checks_json)
        assert recovered_checks[0]["status"] == "passed"
        assert recovered_checks[1]["status"] == "pending"
        assert recovered_checks[2]["status"] == "pending"
        assert run.worker_token is None
        with pytest.raises(DiagnosticLeaseLost):
            from app.services.live_diagnostics import _record_check

            _record_check(db, run, "deployment.database", "failed", "database_unavailable")

    with SessionLocal() as db:
        run = db.get(LiveDiagnosticRun, run_id)
        assert run is not None
        assert run.status == "queued"
        assert json.loads(run.checks_json)[0]["status"] == "passed"


def test_duplicate_start_reuses_active_run_and_history_keeps_active_control(client) -> None:
    web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    page = client.get("/admin/diagnostics")
    csrf_token = csrf_from(page.text)
    submission_key = hidden_input_value(page.text, "submission_key")
    form = {"csrf_token": csrf_token, "submission_key": submission_key}
    oversized = client.post(
        "/admin/diagnostics/run",
        data={**form, "submission_key": "x" * 65},
        follow_redirects=False,
    )
    assert oversized.status_code == 422
    first = client.post(
        "/admin/diagnostics/run",
        data=form,
        follow_redirects=False,
    )
    first_run_id = parse_qs(urlparse(first.headers["location"]).query)["run_id"][0]
    repeated = client.post(
        "/admin/diagnostics/run",
        data=form,
        follow_redirects=False,
    )
    repeated_run_id = parse_qs(urlparse(repeated.headers["location"]).query)["run_id"][0]

    assert repeated_run_id == first_run_id
    busy = client.post(
        "/admin/diagnostics/run",
        data={**form, "submission_key": "different-submission-while-active"},
        follow_redirects=False,
    )
    assert busy.status_code == 303
    assert parse_qs(urlparse(busy.headers["location"]).query) == {"notice": ["run-busy"]}
    busy_page = client.get(busy.headers["location"])
    assert "Running connection checks" in busy_page.text
    assert 'data-diagnostic-busy-notice="true"' in busy_page.text

    htmx_busy = client.post(
        "/admin/diagnostics/run",
        data={**form, "submission_key": "another-active-submission"},
        headers={"HX-Request": "true", "HX-Target": "#main-panel"},
    )
    assert htmx_busy.status_code == 200
    assert htmx_busy.headers["HX-Reswap"] == "none"
    assert "A diagnostic suite is already running" in htmx_busy.text
    with SessionLocal() as db:
        run = db.get(LiveDiagnosticRun, first_run_id)
        assert run is not None
        run.status = "succeeded"
        run.active_slot = None
        run.finished_at = utcnow()
        db.commit()

    replayed = client.post(
        "/admin/diagnostics/run",
        data=form,
        follow_redirects=False,
    )
    replayed_run_id = parse_qs(urlparse(replayed.headers["location"]).query)["run_id"][0]
    assert replayed_run_id == first_run_id

    fresh_page = client.get("/admin/diagnostics")
    fresh_submission_key = hidden_input_value(fresh_page.text, "submission_key")
    assert fresh_submission_key != submission_key
    second = client.post(
        "/admin/diagnostics/run",
        data={"csrf_token": csrf_from(fresh_page.text), "submission_key": fresh_submission_key},
        follow_redirects=False,
    )
    second_run_id = parse_qs(urlparse(second.headers["location"]).query)["run_id"][0]
    historical = client.get(f"/admin/diagnostics?run_id={first_run_id}")

    assert second_run_id != first_run_id
    assert "disabled" in historical.text
    assert "View active run" in historical.text
    assert f"run_id={second_run_id}" in historical.text

    active_fragment = client.get(
        "/admin/diagnostics/active",
        headers={"HX-Request": "true", "HX-Target": "#diagnostic-run-control"},
    )
    assert active_fragment.status_code == 200, active_fragment.text
    assert 'id="diagnostic-history"' in active_fragment.text
    assert 'id="diagnostic-run-control"' in active_fragment.text
    assert active_fragment.text.count('id="diagnostic-history"') == 1
    assert active_fragment.text.count('id="diagnostic-run-control"') == 1
    assert (
        f"run_id={second_run_id}" in client.get(f"/admin/diagnostics?run_id={second_run_id}").text
    )


def test_diagnostic_active_poll_returns_no_content_when_visible_state_is_unchanged(client) -> None:
    from app.services.live_diagnostics import active_diagnostic_run, list_diagnostic_runs
    from app.ui.routes.diagnostics import _control_version, _history_version

    web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    client.get("/admin/diagnostics")
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert user is not None
        active = active_diagnostic_run(db, user_id=user.id)
        runs = list_diagnostic_runs(db, user_id=user.id)
        control_version = _control_version(active, None)
        history_version = _history_version(runs, None)

    response = client.get(
        "/admin/diagnostics/active",
        params={
            "control_version": control_version,
            "history_version": history_version,
        },
        headers={"HX-Request": "true", "HX-Target": "#diagnostic-run-control"},
    )

    assert response.status_code == 204, response.text
    assert response.content == b""


def test_active_poll_refreshes_requeued_history_while_viewing_an_older_run(
    client,
) -> None:
    from app.services.live_diagnostics import active_diagnostic_run, list_diagnostic_runs
    from app.ui.routes.diagnostics import _control_version, _history_version

    web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    page = client.get("/admin/diagnostics")
    first = client.post(
        "/admin/diagnostics/run",
        data={"csrf_token": csrf_from(page.text)},
        follow_redirects=False,
    )
    first_run_id = parse_qs(urlparse(first.headers["location"]).query)["run_id"][0]
    with SessionLocal() as db:
        old_run = db.get(LiveDiagnosticRun, first_run_id)
        assert old_run is not None
        old_run.status = "succeeded"
        old_run.active_slot = None
        old_run.finished_at = utcnow()
        db.commit()

    second = client.post(
        "/admin/diagnostics/run",
        data={"csrf_token": csrf_from(page.text)},
        follow_redirects=False,
    )
    active_run_id = parse_qs(urlparse(second.headers["location"]).query)["run_id"][0]
    client.get(f"/admin/diagnostics?run_id={first_run_id}")
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        active_run = db.get(LiveDiagnosticRun, active_run_id)
        assert user is not None and active_run is not None
        active_run.status = "running"
        active_run.worker_token = "expired-worker"
        active_run.lease_expires_at = utcnow() - timedelta(seconds=1)
        db.commit()
        active = active_diagnostic_run(db, user_id=user.id)
        runs = list_diagnostic_runs(db, user_id=user.id)
        control_version = _control_version(active, first_run_id)
        history_version = _history_version(runs, first_run_id)

    response = client.get(
        "/admin/diagnostics/active",
        params={
            "control_version": control_version,
            "history_version": history_version,
            "selected_run_id": first_run_id,
        },
        headers={"HX-Request": "true", "HX-Target": "#diagnostic-run-control"},
    )

    assert response.status_code == 200, response.text
    assert "queued" in response.text
    assert 'id="diagnostic-history"' in response.text
    assert 'id="diagnostic-run-control"' in response.text
    assert f"run_id={first_run_id}" in response.text
    assert f"run_id={active_run_id}" in response.text
    assert f'href="/admin/diagnostics?run_id={first_run_id}" aria-current="page"' in response.text


def test_unexpected_diagnostic_worker_error_finishes_run(client, monkeypatch) -> None:
    from app.services import live_diagnostics

    def fail_before_checks(_run_id, _settings):
        raise RuntimeError("provider detail should not be displayed")

    monkeypatch.setattr(live_diagnostics, "_run_diagnostic_checks", fail_before_checks)
    web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    page = client.get("/admin/diagnostics")
    started = client.post(
        "/admin/diagnostics/run",
        data={"csrf_token": csrf_from(page.text)},
        follow_redirects=False,
    )
    run_id = parse_qs(urlparse(started.headers["location"]).query)["run_id"][0]
    assert process_queued_diagnostic_run(client)

    with SessionLocal() as db:
        run = db.scalar(select(LiveDiagnosticRun).where(LiveDiagnosticRun.id == run_id))
        assert run is not None
        assert run.status == "completed_with_failures"
        checks = json.loads(run.checks_json)
        assert all(check["status"] == "skipped" for check in checks)
        assert all(check["code"] == "diagnostic_not_run" for check in checks)


def test_database_probes_report_a_bounded_timeout(client, monkeypatch) -> None:
    import subprocess

    from app.services import live_diagnostics

    timeouts = []

    def hang_probe(*_args, **kwargs):
        timeouts.append(kwargs["timeout"])
        raise subprocess.TimeoutExpired("database-probe", kwargs["timeout"])

    monkeypatch.setattr(live_diagnostics.subprocess, "run", hang_probe)
    web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    page = client.get("/admin/diagnostics")
    started = client.post(
        "/admin/diagnostics/run",
        data={"csrf_token": csrf_from(page.text)},
        follow_redirects=False,
    )
    run_id = parse_qs(urlparse(started.headers["location"]).query)["run_id"][0]
    assert process_queued_diagnostic_run(client)

    with SessionLocal() as db:
        run = db.get(LiveDiagnosticRun, run_id)
        assert run is not None
        checks = json.loads(run.checks_json)
        database_check = next(check for check in checks if check["key"] == "deployment.database")
        schema_check = next(check for check in checks if check["key"] == "deployment.schema")

    assert timeouts == [5, 5]
    assert database_check["code"] == "database_timeout"
    assert schema_check["code"] == "schema_revision_timeout"


def test_spool_probe_isolated_write_read_and_cleanup(tmp_path) -> None:
    from app.services.live_diagnostics import _run_spool_process

    result = _run_spool_process(
        str(tmp_path),
        "diagnostic-test.tmp",
        operation="probe",
        timeout=5,
    )

    assert result["ok"] is True
    assert result["cleanup_ok"] is True
    assert list(tmp_path.iterdir()) == []


def test_timed_out_spool_probe_cleans_its_exact_file(tmp_path, monkeypatch) -> None:
    import subprocess

    from app.services import live_diagnostics

    name = "data-mover-diagnostic-test.tmp"
    test_file = tmp_path / name
    test_file.write_text("partial diagnostic data")
    original_run = subprocess.run

    def timeout_probe(command, *, input, **kwargs):
        request = json.loads(input)
        if request["operation"] == "probe":
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return original_run(command, input=input, **kwargs)

    monkeypatch.setattr(live_diagnostics.subprocess, "run", timeout_probe)

    with pytest.raises(subprocess.TimeoutExpired):
        live_diagnostics._run_spool_process(
            str(tmp_path),
            name,
            operation="probe",
            timeout=5,
        )

    assert live_diagnostics._cleanup_spool_probe(str(tmp_path), name) is True
    assert not test_file.exists()


def test_diagnostic_catalog_credentials_disable_databricks_startup(client) -> None:
    from app.config import get_settings
    from app.services.catalogs import UserCatalog

    settings = get_settings()
    with SessionLocal() as db:
        admin = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert admin is not None
        store_user_credentials(
            db,
            settings,
            user=admin,
            provider="databricks",
            credentials={
                "workspace_url": "https://databricks.demo.invalid",
                "token": "synthetic-diagnostics-token",
                "compute_kind": "warehouse",
                "compute_id": "diagnostics-warehouse",
                "http_path": "sql/1.0/warehouses/diagnostics-warehouse",
                "startup_policy": "allow_start",
            },
        )
        catalog = UserCatalog(
            db,
            settings,
            admin,
            cache_enabled=False,
            allow_compute_start=False,
        )

        credentials = catalog._credentials_for("databricks")

    assert credentials["startup_policy"] == "manual"
    assert "_startup_request" not in credentials


def test_diagnostics_block_provider_result_if_credentials_change_during_connection(
    client, monkeypatch
) -> None:
    from datetime import timedelta

    from app.config import get_settings
    from app.services import live_diagnostics

    web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    with SessionLocal() as db:
        admin = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert admin is not None
        store_user_credentials(
            db,
            get_settings(),
            user=admin,
            provider="postgres",
            credentials={
                "host": "warehouse.internal.example",
                "port": "5432",
                "database": "diagnostics",
                "username": "diagnostics_user",
                "password": "synthetic-diagnostics-password",
                "sslmode": "verify-full",
            },
        )

    original_resolver = live_diagnostics._diagnostic_connection_tester_for

    class RotateCredentialsDuringProbe:
        def __init__(self, connector):
            self.connector = connector

        def test_connection(self, credentials):
            result = self.connector.test_connection(credentials)
            with SessionLocal() as second_session:
                secret = second_session.scalar(
                    select(UserSecret).where(
                        UserSecret.user_id
                        == second_session.scalar(select(User.id).where(User.email == ADMIN_EMAIL)),
                        UserSecret.provider == "postgres",
                    )
                )
                assert secret is not None
                secret.updated_at = secret.updated_at + timedelta(seconds=1)
                second_session.commit()
            return result

    monkeypatch.setattr(
        live_diagnostics,
        "_diagnostic_connection_tester_for",
        lambda provider: RotateCredentialsDuringProbe(original_resolver(provider)),
    )
    page = client.get("/admin/diagnostics")
    started = client.post(
        "/admin/diagnostics/run",
        data={"csrf_token": csrf_from(page.text)},
        follow_redirects=False,
    )
    run_id = parse_qs(urlparse(started.headers["location"]).query)["run_id"][0]
    assert process_queued_diagnostic_run(client)

    with SessionLocal() as db:
        run = db.get(LiveDiagnosticRun, run_id)
        assert run is not None
        checks = json.loads(run.checks_json)
        connection = next(check for check in checks if check["key"] == "postgres.connection")
        assert connection["status"] == "blocked"
        assert connection["code"] == "credentials_stale"
        catalog_check = next(check for check in checks if check["key"] == "postgres.catalog")
        assert catalog_check["status"] == "blocked"
        assert catalog_check["code"] == "credentials_stale"


def test_diagnostics_block_remaining_checks_when_admin_is_revoked(client, monkeypatch) -> None:
    from app.config import get_settings
    from app.services import live_diagnostics

    web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    with SessionLocal() as db:
        admin = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert admin is not None
        store_user_credentials(
            db,
            get_settings(),
            user=admin,
            provider="postgres",
            credentials={
                "host": "warehouse.internal.example",
                "port": "5432",
                "database": "diagnostics",
                "username": "diagnostics_user",
                "password": "synthetic-diagnostics-password",
                "sslmode": "verify-full",
            },
        )

    original_resolver = live_diagnostics._diagnostic_connection_tester_for

    class RevokeAdminDuringProbe:
        def __init__(self, connector):
            self.connector = connector

        def test_connection(self, credentials):
            result = self.connector.test_connection(credentials)
            with SessionLocal() as second_session:
                user = second_session.scalar(select(User).where(User.email == ADMIN_EMAIL))
                assert user is not None
                user.status = "inactive"
                second_session.commit()
            return result

    monkeypatch.setattr(
        live_diagnostics,
        "_diagnostic_connection_tester_for",
        lambda provider: RevokeAdminDuringProbe(original_resolver(provider)),
    )
    page = client.get("/admin/diagnostics")
    started = client.post(
        "/admin/diagnostics/run",
        data={"csrf_token": csrf_from(page.text)},
        follow_redirects=False,
    )
    run_id = parse_qs(urlparse(started.headers["location"]).query)["run_id"][0]
    assert process_queued_diagnostic_run(client)

    with SessionLocal() as db:
        run = db.get(LiveDiagnosticRun, run_id)
        assert run is not None
        checks = json.loads(run.checks_json)
        postgres_connection = next(
            check for check in checks if check["key"] == "postgres.connection"
        )
        assert postgres_connection["status"] == "blocked"
        assert postgres_connection["code"] == "administrator_unavailable"
        postgres_catalog = next(check for check in checks if check["key"] == "postgres.catalog")
        assert postgres_catalog["status"] == "blocked"
        assert postgres_catalog["code"] == "administrator_unavailable"
        assert all(check["status"] != "pending" for check in checks)


@pytest.mark.parametrize(
    ("change", "expected_code"),
    [("rotate", "credentials_stale"), ("revoke", "administrator_unavailable")],
)
def test_postgres_catalog_guard_runs_before_provider_call(
    client, monkeypatch, change, expected_code
) -> None:
    from app.config import get_settings
    from app.services.catalogs import UserCatalog

    web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    with SessionLocal() as db:
        admin = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert admin is not None
        store_user_credentials(
            db,
            get_settings(),
            user=admin,
            provider="postgres",
            credentials={
                "host": "warehouse.internal.example",
                "port": "5432",
                "database": "diagnostics",
                "username": "diagnostics_user",
                "password": "synthetic-diagnostics-password",
                "sslmode": "verify-full",
            },
        )

    original_guard = UserCatalog._check_diagnostic_authorization

    def change_before_guard(credentials):
        if "host" in credentials and "database" in credentials:
            with SessionLocal() as second_session:
                if change == "revoke":
                    user = second_session.scalar(select(User).where(User.email == ADMIN_EMAIL))
                    assert user is not None
                    user.status = "inactive"
                else:
                    user = second_session.scalar(select(User).where(User.email == ADMIN_EMAIL))
                    assert user is not None
                    secret = second_session.scalar(
                        select(UserSecret).where(
                            UserSecret.user_id == user.id,
                            UserSecret.provider == "postgres",
                        )
                    )
                    assert secret is not None
                    secret.updated_at += timedelta(seconds=1)
                second_session.commit()
        original_guard(credentials)

    monkeypatch.setattr(
        UserCatalog,
        "_check_diagnostic_authorization",
        staticmethod(change_before_guard),
    )
    page = client.get("/admin/diagnostics")
    started = client.post(
        "/admin/diagnostics/run",
        data={"csrf_token": csrf_from(page.text)},
        follow_redirects=False,
    )
    run_id = parse_qs(urlparse(started.headers["location"]).query)["run_id"][0]
    assert process_queued_diagnostic_run(client)

    with SessionLocal() as db:
        run = db.get(LiveDiagnosticRun, run_id)
        assert run is not None
        checks = json.loads(run.checks_json)
        catalog = next(check for check in checks if check["key"] == "postgres.catalog")
        assert catalog["status"] == "blocked"
        assert catalog["code"] == expected_code
        if change == "revoke":
            assert all(check["status"] != "pending" for check in checks)


def test_diagnostics_requests_authorized_databricks_compute_start(make_user, monkeypatch) -> None:
    from collections import UserDict
    from datetime import timedelta
    from types import SimpleNamespace

    from app.config import get_settings
    from app.services import databricks_compute
    from app.services import live_diagnostics as diagnostics

    user = make_user("diagnostic-compute-admin@example.gov", roles=("administrator",))
    revision = utcnow()
    run = LiveDiagnosticRun(
        id="diagnostic-start-request",
        user_id=user.id,
        status="running",
        worker_token="diagnostic-worker",
        lease_expires_at=utcnow() + timedelta(minutes=5),
        deadline_at=utcnow() + timedelta(minutes=10),
    )
    db = cast(
        Session,
        SimpleNamespace(scalar=lambda _statement: run, get=lambda *_args: run, commit=lambda: None),
    )
    settings = get_settings().model_copy(
        update={"pipeline_databricks_startup_contract_verified": True}
    )
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(diagnostics, "_active_administrator", lambda _db, _user_id: user)
    monkeypatch.setattr(diagnostics, "_renew_diagnostic_lease", lambda *_args: None)
    monkeypatch.setattr(diagnostics, "_credential_identity", lambda *_args: ("secret-1", revision))
    monkeypatch.setattr(
        diagnostics,
        "decrypt_user_credentials_for_run_with_revision",
        lambda *_args, **_kwargs: (
            {
                "startup_policy": "allow_start",
                "connection_generation": revision.isoformat(timespec="microseconds"),
            },
            "secret-1",
            revision,
        ),
    )
    monkeypatch.setattr(
        databricks_compute,
        "request_compute_start",
        lambda *_args, **kwargs: (
            kwargs["before_start"](),
            calls.append(kwargs),
            {"outcome": "start_submitted"},
        )[-1],
    )
    monkeypatch.setattr(
        diagnostics,
        "_diagnostic_connection_tester_for",
        lambda _provider: SimpleNamespace(
            compute_status=lambda _credentials: UserDict({"state": "RUNNING"})
        ),
    )

    assert (
        diagnostics._request_diagnostic_compute_start(
            db,
            run=run,
            user=user,
            settings=settings,
            expected_identity=("secret-1", revision),
        )
        == "compute_ready"
    )
    assert calls and calls[0]["require_opt_in"] is True

    calls.clear()
    monkeypatch.setattr(
        diagnostics,
        "decrypt_user_credentials_for_run_with_revision",
        lambda *_args, **_kwargs: ({"startup_policy": "manual"}, "secret-1", revision),
    )
    assert (
        diagnostics._request_diagnostic_compute_start(
            db,
            run=run,
            user=user,
            settings=settings,
            expected_identity=("secret-1", revision),
        )
        == "compute_start_not_authorized"
    )
    assert not calls

    settings = settings.model_copy(
        update={
            "pipeline_databricks_startup_contract_verified": True,
            "pipeline_databricks_startup_timeout_seconds": 1,
        }
    )
    monkeypatch.setattr(
        diagnostics,
        "decrypt_user_credentials_for_run_with_revision",
        lambda *_args, **_kwargs: (
            {
                "startup_policy": "allow_start",
                "connection_generation": revision.isoformat(timespec="microseconds"),
            },
            "secret-1",
            revision,
        ),
    )
    monkeypatch.setattr(
        databricks_compute,
        "request_compute_start",
        lambda *_args, **_kwargs: {"outcome": "start_uncertain"},
    )
    monkeypatch.setattr(
        diagnostics,
        "_diagnostic_connection_tester_for",
        lambda _provider: SimpleNamespace(
            compute_status=lambda _credentials: UserDict({"state": "PENDING"})
        ),
    )
    clock_values = iter((10.0, 10.0, 12.0, 12.0))
    monkeypatch.setattr(diagnostics.time, "monotonic", lambda: next(clock_values))
    monkeypatch.setattr(diagnostics.time, "sleep", lambda _seconds: None)
    assert (
        diagnostics._request_diagnostic_compute_start(
            db,
            run=run,
            user=user,
            settings=settings,
            expected_identity=("secret-1", revision),
        )
        == "compute_start_uncertain"
    )

    settings = settings.model_copy(update={"pipeline_databricks_startup_contract_verified": False})
    assert (
        diagnostics._request_diagnostic_compute_start(
            db,
            run=run,
            user=user,
            settings=settings,
            expected_identity=("secret-1", revision),
        )
        == "sql_operations_disabled"
    )
    assert not calls


def test_submission_key_is_idempotent_and_admission_is_deployment_wide(make_user) -> None:
    from app.config import get_settings
    from app.services.live_diagnostics import DiagnosticRunBusy, create_diagnostic_run

    other_admin = make_user(
        "diagnostic-capacity-admin@example.gov",
        password=ADMIN_PASSWORD,
        roles=("administrator",),
    )
    with SessionLocal() as db:
        admin = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert admin is not None
        first = create_diagnostic_run(
            db, user=admin, settings=get_settings(), submission_key="submission-1"
        )
        assert (
            create_diagnostic_run(
                db, user=admin, settings=get_settings(), submission_key="submission-1"
            ).id
            == first.id
        )
        with pytest.raises(DiagnosticRunBusy):
            create_diagnostic_run(
                db,
                user=admin,
                settings=get_settings(),
                submission_key="different-submission-while-active",
            )
        with pytest.raises(DiagnosticRunBusy):
            create_diagnostic_run(
                db,
                user=other_admin,
                settings=get_settings(),
                submission_key="submission-2",
            )
        first.status = "succeeded"
        first.active_slot = None
        first.finished_at = utcnow()
        db.commit()
        assert (
            create_diagnostic_run(
                db, user=admin, settings=get_settings(), submission_key="submission-1"
            ).id
            == first.id
        )


def test_submission_key_created_during_admission_is_reused(access_app, monkeypatch) -> None:
    from app.config import get_settings
    from app.services import live_diagnostics as diagnostics

    with SessionLocal() as db:
        admin = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert admin is not None

        def create_competing_run(session, *, user_id: str):
            run = LiveDiagnosticRun(
                user_id=user_id,
                app_version=APP_VERSION,
                status="queued",
                active_slot="deployment",
                submission_key="concurrent-idempotent-submission",
                checks_json="[]",
            )
            session.add(run)
            session.commit()
            session.refresh(run)
            return run

        monkeypatch.setattr(diagnostics, "active_diagnostic_run", create_competing_run)
        reused = diagnostics.create_diagnostic_run(
            db,
            user=admin,
            settings=get_settings(),
            submission_key="concurrent-idempotent-submission",
        )

    assert reused.submission_key == "concurrent-idempotent-submission"
    assert reused.status == "queued"


def test_deployment_busy_control_disables_and_recovers_for_other_admin(client, make_user) -> None:
    from app.config import get_settings
    from app.services.live_diagnostics import create_diagnostic_run
    from app.ui.routes.diagnostics import _control_version, _history_version

    other_admin = make_user(
        "diagnostic-deployment-busy-admin@example.gov",
        password=ADMIN_PASSWORD,
        roles=("administrator",),
    )
    web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    initial_page = client.get("/admin/diagnostics")
    with SessionLocal() as db:
        owner = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert owner is not None
        run = create_diagnostic_run(
            db,
            user=owner,
            settings=get_settings(),
            submission_key="deployment-busy-control",
        )
        run_id = run.id

    client.post(
        "/logout",
        data={"csrf_token": csrf_from(initial_page.text)},
        follow_redirects=False,
    )
    web_login(client, other_admin.email, ADMIN_PASSWORD)
    page = client.get("/admin/diagnostics")
    assert "Diagnostics running in this deployment" in page.text
    assert "This control will be available when they finish" in page.text

    with SessionLocal() as db:
        run = db.get(LiveDiagnosticRun, run_id)
        assert run is not None
        run.status = "succeeded"
        run.active_slot = None
        run.finished_at = utcnow()
        db.commit()

    cleared = client.get(
        "/admin/diagnostics/active",
        params={
            "control_version": _control_version(None, None, deployment_busy=True),
            "history_version": _history_version([], None),
        },
        headers={"HX-Request": "true", "HX-Target": "#diagnostic-run-control"},
    )
    assert cleared.status_code == 200
    assert 'id="diagnostic-run-control"' in cleared.text
    assert "Run connection checks" in cleared.text
    assert "Diagnostics running in this deployment" not in cleared.text


def test_diagnostic_history_keeps_unresolved_holds_past_the_recent_run_limit(access_app) -> None:
    from app.services.live_diagnostics import HISTORY_LIMIT, list_diagnostic_runs

    now = utcnow()
    old = now - timedelta(days=60)
    with SessionLocal() as db:
        admin = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert admin is not None
        resource_run = LiveDiagnosticRun(
            user_id=admin.id,
            app_version=APP_VERSION,
            submission_key="history-resource-hold",
            status="completed_with_failures",
            active_slot=None,
            finished_at=old,
            created_at=old,
            checks_json="[]",
        )
        child_run = LiveDiagnosticRun(
            user_id=admin.id,
            app_version=APP_VERSION,
            submission_key="history-child-hold",
            status="completed_with_failures",
            active_slot=None,
            finished_at=old + timedelta(seconds=1),
            created_at=old + timedelta(seconds=1),
            checks_json="[]",
        )
        db.add_all([resource_run, child_run])
        db.flush()
        db.add(
            LiveDiagnosticResource(
                run_id=resource_run.id,
                check_key="postgres.write",
                provider="postgres",
                resource_kind="table",
                resource_intent="diagnostic write",
                resource_identity="review-target",
                state="manual_cleanup",
            )
        )
        db.add(
            LiveDiagnosticChild(
                run_id=child_run.id,
                user_id=admin.id,
                check_key="diagnostic.transfer.synthetic",
                idempotency_token="history-hold-child-token",
                dispatch_state="uncertain",
            )
        )
        db.add_all(
            [
                LiveDiagnosticRun(
                    user_id=admin.id,
                    app_version=APP_VERSION,
                    submission_key=f"history-recent-{index}",
                    status="succeeded",
                    active_slot=None,
                    finished_at=now - timedelta(minutes=index),
                    created_at=now - timedelta(minutes=index),
                    checks_json="[]",
                )
                for index in range(1, HISTORY_LIMIT + 2)
            ]
        )
        db.commit()

        runs = list_diagnostic_runs(db, user_id=admin.id)
        run_ids = {run.id for run in runs}

    assert resource_run.id in run_ids
    assert child_run.id in run_ids
    assert len(runs) == HISTORY_LIMIT + 2


def test_diagnostic_retention_keeps_unresolved_resource_until_resolved(access_app) -> None:
    from app.config import get_settings
    from app.services.live_diagnostics import prune_diagnostic_history

    old = utcnow() - timedelta(days=60)
    with SessionLocal() as db:
        admin = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert admin is not None
        run = LiveDiagnosticRun(
            user_id=admin.id,
            app_version=APP_VERSION,
            status="succeeded",
            active_slot=None,
            finished_at=old,
            checks_json="[]",
        )
        db.add(run)
        db.flush()
        resource = LiveDiagnosticResource(
            run_id=run.id,
            check_key="postgres.write",
            provider="postgres",
            resource_kind="table",
            resource_intent="fixture",
            resource_identity="approved-target-id",
            state="uncertain",
        )
        db.add(resource)
        db.commit()

        retention_days = get_settings().diagnostic_run_retention_days
        assert prune_diagnostic_history(db, retention_days=retention_days) == 0
        resource.state = "resolved"
        db.commit()
        assert prune_diagnostic_history(db, retention_days=retention_days) == 1
        assert db.get(LiveDiagnosticRun, run.id) is None


@pytest.mark.parametrize(
    ("terminal_status", "expected_child_state", "expected_run_status"),
    [
        (PipelineRunStatus.SUCCEEDED.value, "succeeded", "queued"),
        (
            PipelineRunStatus.FAILED_NEEDS_RECONCILIATION.value,
            "uncertain",
            "completed_with_failures",
        ),
    ],
)
def test_diagnostic_child_dispatch_recovers_enqueue_and_tracks_outcome(
    access_app,
    monkeypatch,
    terminal_status,
    expected_child_state,
    expected_run_status,
) -> None:
    from app.application.catalogs import CatalogAccess
    from app.config import get_settings
    from app.connectors.base import ColumnSchema, ObjectSchema
    from app.connectors.locators import (
        DefinitionSnapshot,
        FoundryDatasetFilesLocator,
        PostgresAppendPolicy,
        postgres_table,
    )
    from app.domain.feedback import DataImpact
    from app.services import live_diagnostics as diagnostics
    from app.services.pipeline_runs import enqueue_run, snapshot_from_definition

    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert user is not None
        diagnostic_run = diagnostics.create_diagnostic_run(
            db,
            user=user,
            settings=get_settings(),
            submission_key=f"child-recovery-{terminal_status}",
        )
        checks = json.loads(diagnostic_run.checks_json)
        checks.append(
            {
                "key": "diagnostic.transfer.synthetic",
                "label": "Diagnostic synthetic transfer",
                "status": "pending",
            }
        )
        diagnostic_run.checks_json = json.dumps(checks, separators=(",", ":"))
        diagnostic_run.status = "running"
        diagnostic_run.worker_token = "diagnostic-worker-token"
        diagnostic_run.lease_expires_at = utcnow() + timedelta(minutes=5)

        snapshot = DefinitionSnapshot(
            name="Synthetic diagnostic transfer",
            source_provider="mss",
            destination_provider="postgres",
            source=FoundryDatasetFilesLocator(
                dataset_rid="ri.foundry.main.dataset.diagnostic",
                branch="master",
                file_paths=["fixture.csv"],
            ),
            destination=postgres_table("public", "diagnostic_fixture"),
            write_policy=PostgresAppendPolicy(),
        )
        pipeline = PipelineDefinition(
            user_id=user.id,
            name=snapshot.name,
            source_provider=snapshot.source_provider,
            source_dataset="ri.foundry.main.dataset.diagnostic",
            source_locator_json=snapshot.source.model_dump_json(),
            destination_provider=snapshot.destination_provider,
            destination_schema="public",
            destination_table="diagnostic_fixture",
            destination_locator_json=snapshot.destination.model_dump_json(),
            write_mode="append",
            write_policy_json=snapshot.write_policy.model_dump_json(),
        )
        db.add(pipeline)
        db.commit()
        db.refresh(pipeline)

        preflight_calls: list[str] = []

        class FakeCatalog:
            def preflight_source(self, provider, locator):
                preflight_calls.append(f"source:{provider}")
                return ObjectSchema(
                    locator=locator,
                    columns=(ColumnSchema(name="id", data_type="integer"),),
                )

            def preflight_destination(self, provider, locator, schema, write_policy):
                preflight_calls.append(f"destination:{provider}")

        def enqueue(child_id: str, token: str, worker_token: str) -> PipelineRun:
            return enqueue_run(
                db,
                user=user,
                pipeline=pipeline,
                snapshot=snapshot_from_definition(pipeline),
                idempotency_token=token,
                diagnostic_child_id=child_id,
                diagnostic_worker_token=worker_token,
                route_policy=lambda _source, _destination: True,
                writer_policy=lambda _destination: True,
            )

        original_attach = diagnostics.attach_diagnostic_child

        def simulate_process_crash(*_args, **_kwargs):
            raise RuntimeError("simulated crash after queue commit")

        monkeypatch.setattr(diagnostics, "attach_diagnostic_child", simulate_process_crash)
        with pytest.raises(RuntimeError, match="simulated crash"):
            diagnostics.dispatch_diagnostic_child(
                db,
                run=diagnostic_run,
                check_key="diagnostic.transfer.synthetic",
                pipeline=pipeline,
                catalog=cast(CatalogAccess, FakeCatalog()),
                enqueue=enqueue,
            )
        monkeypatch.setattr(diagnostics, "attach_diagnostic_child", original_attach)
        diagnostics._record_unexpected_failure(
            diagnostic_run.id,
            "diagnostic-worker-token",
            RuntimeError("simulated worker exit after enqueue"),
        )
        db.refresh(diagnostic_run)
        assert diagnostic_run.status == "queued"
        assert diagnostic_run.active_slot == "deployment"
        assert diagnostic_run.finished_at is None

        assert diagnostics.reconcile_diagnostic_children(db)
        child = db.scalar(
            select(diagnostics.LiveDiagnosticChild).where(
                diagnostics.LiveDiagnosticChild.run_id == diagnostic_run.id,
                diagnostics.LiveDiagnosticChild.check_key == "diagnostic.transfer.synthetic",
            )
        )
        assert child is not None and child.pipeline_run_id is not None
        pipeline_run = db.get(PipelineRun, child.pipeline_run_id)
        assert pipeline_run is not None
        assert diagnostic_run.status == "waiting_child"
        assert diagnostic_run.worker_token is None
        assert preflight_calls == ["source:mss", "destination:postgres"]

        pipeline_run.status = terminal_status
        pipeline_run.finished_at = utcnow()
        pipeline_run.data_impact = (
            DataImpact.UNCERTAIN.value
            if terminal_status == PipelineRunStatus.FAILED_NEEDS_RECONCILIATION.value
            else DataImpact.VERIFIED.value
        )
        pipeline_run.reconciliation_required = (
            terminal_status == PipelineRunStatus.FAILED_NEEDS_RECONCILIATION.value
        )
        db.commit()
        child.dispatch_state = expected_child_state
        checks = json.loads(diagnostic_run.checks_json)
        split_commit_check = next(
            item for item in checks if item["key"] == "diagnostic.transfer.synthetic"
        )
        split_commit_check.update(
            status="succeeded" if expected_child_state == "succeeded" else "failed",
            code="transfer_completed_unverified"
            if expected_child_state == "succeeded"
            else "transfer_reconciliation_required",
            completed_at=utcnow().isoformat(),
            details={
                "pipeline_run_id": pipeline_run.id,
                "pipeline_status": terminal_status,
                "destination_impact": "uncertain"
                if expected_child_state == "uncertain"
                else DataImpact.VERIFIED.value,
                "verification": "unverified",
            },
        )
        diagnostic_run.checks_json = json.dumps(checks, separators=(",", ":"))
        db.commit()

        if expected_child_state == "uncertain":
            immediate_retry = PipelineDefinition(
                user_id=user.id,
                name="Ordinary route during delayed hold creation",
                source_provider=pipeline.source_provider,
                source_dataset=pipeline.source_dataset,
                source_locator_json=pipeline.source_locator_json,
                destination_provider=pipeline.destination_provider,
                destination_schema=pipeline.destination_schema,
                destination_table=pipeline.destination_table,
                destination_locator_json=pipeline.destination_locator_json,
                write_mode=pipeline.write_mode,
                write_policy_json=pipeline.write_policy_json,
            )
            db.add(immediate_retry)
            db.commit()
            with pytest.raises(ValueError, match="unresolved transfer outcome"):
                enqueue_run(
                    db,
                    user=user,
                    pipeline=immediate_retry,
                    snapshot=snapshot_from_definition(immediate_retry),
                    route_policy=lambda _source, _destination: True,
                    writer_policy=lambda _destination: True,
                )

        original_commit = Session.commit
        fail_commit = True

        def fail_first_commit(session):
            nonlocal fail_commit
            if fail_commit:
                fail_commit = False
                raise RuntimeError("simulated crash during atomic child finalization")
            original_commit(session)

        monkeypatch.setattr(Session, "commit", fail_first_commit)
        with pytest.raises(RuntimeError, match="atomic child finalization"):
            diagnostics.reconcile_diagnostic_children(db)
        db.rollback()
        with SessionLocal() as recovery_check:
            persisted_run = recovery_check.get(LiveDiagnosticRun, diagnostic_run.id)
            persisted_child = recovery_check.scalar(
                select(diagnostics.LiveDiagnosticChild).where(
                    diagnostics.LiveDiagnosticChild.run_id == diagnostic_run.id,
                    diagnostics.LiveDiagnosticChild.check_key == "diagnostic.transfer.synthetic",
                )
            )
            assert persisted_run is not None and persisted_run.status == "waiting_child"
            assert persisted_child is not None
            assert persisted_child.dispatch_state == expected_child_state
            assert persisted_run.active_slot == "deployment"
            assert (
                recovery_check.scalar(
                    select(LiveDiagnosticResource.id).where(
                        LiveDiagnosticResource.run_id == diagnostic_run.id,
                        LiveDiagnosticResource.check_key == "diagnostic.transfer.synthetic",
                    )
                )
                is None
            )
        monkeypatch.setattr(Session, "commit", original_commit)

        assert diagnostics.reconcile_diagnostic_children(db)
        db.refresh(diagnostic_run)
        db.refresh(child)
        assert child.dispatch_state == expected_child_state
        assert diagnostic_run.status == expected_run_status
        result = next(
            item
            for item in json.loads(diagnostic_run.checks_json)
            if item["key"] == "diagnostic.transfer.synthetic"
        )
        assert result["details"]["pipeline_run_id"] == pipeline_run.id
        assert result["details"]["verification"] == "unverified"
        assert not diagnostics.reconcile_diagnostic_children(db)
        db.refresh(diagnostic_run)
        assert diagnostic_run.status == expected_run_status
        if expected_child_state == "uncertain":
            resource = db.scalar(
                select(LiveDiagnosticResource).where(
                    LiveDiagnosticResource.run_id == diagnostic_run.id,
                    LiveDiagnosticResource.check_key == "diagnostic.transfer.synthetic",
                )
            )
            assert resource is not None
            with pytest.raises(ValueError, match="held for reconciliation"):
                diagnostics.require_diagnostic_target_available(
                    db,
                    user_id=user.id,
                    provider="postgres",
                    resource_identity=resource.resource_identity or "",
                )
            regular_pipeline = PipelineDefinition(
                user_id=user.id,
                name="Ordinary route to held diagnostic target",
                source_provider=pipeline.source_provider,
                source_dataset=pipeline.source_dataset,
                source_locator_json=pipeline.source_locator_json,
                destination_provider=pipeline.destination_provider,
                destination_schema=pipeline.destination_schema,
                destination_table=pipeline.destination_table,
                destination_locator_json=pipeline.destination_locator_json,
                write_mode=pipeline.write_mode,
                write_policy_json=pipeline.write_policy_json,
            )
            db.add(regular_pipeline)
            db.commit()
            with pytest.raises(ValueError, match="held for reconciliation"):
                enqueue_run(
                    db,
                    user=user,
                    pipeline=regular_pipeline,
                    snapshot=snapshot_from_definition(regular_pipeline),
                    route_policy=lambda _source, _destination: True,
                    writer_policy=lambda _destination: True,
                )
            diagnostic_run.finished_at = utcnow() - timedelta(days=60)
            db.commit()
            assert (
                diagnostics.prune_diagnostic_history(
                    db, retention_days=get_settings().diagnostic_run_retention_days
                )
                == 0
            )
            from app.services.pipeline_runs import record_reconciliation_review

            record_reconciliation_review(db, user=user, run_id=pipeline_run.id)
            diagnostics.resolve_diagnostic_resource(db, resource_id=resource.id, user_id=user.id)
            queued = enqueue_run(
                db,
                user=user,
                pipeline=regular_pipeline,
                snapshot=snapshot_from_definition(regular_pipeline),
                route_policy=lambda _source, _destination: True,
                writer_policy=lambda _destination: True,
            )
            assert queued.status == PipelineRunStatus.QUEUED.value
            assert (
                diagnostics.prune_diagnostic_history(
                    db, retention_days=get_settings().diagnostic_run_retention_days
                )
                == 1
            )
        else:
            assert result["status"] == "succeeded"
            report = diagnostics.format_readiness_report(diagnostic_run, db=db)
            assert f"Child run reference: {pipeline_run.id}" in report
            assert "verification: unverified" in report
            from types import SimpleNamespace

            from app.services.pipeline_runs import janitor

            old = utcnow() - timedelta(days=60)
            diagnostic_run.status = "succeeded"
            diagnostic_run.active_slot = None
            diagnostic_run.finished_at = old
            pipeline_run.finished_at = old
            db.commit()
            retention_settings = SimpleNamespace(
                pipeline_event_retention_days=30,
                pipeline_run_retention_days=30,
                pipeline_spool_root=None,
            )
            assert janitor(db, retention_settings)["runs"] == 0
            assert db.get(PipelineRun, pipeline_run.id) is not None
            assert (
                diagnostics.prune_diagnostic_history(
                    db, retention_days=get_settings().diagnostic_run_retention_days
                )
                == 1
            )
            assert janitor(db, retention_settings)["runs"] == 1
            assert db.get(PipelineRun, pipeline_run.id) is None


def test_diagnostic_child_enqueue_rejects_cancelled_suite(access_app, demo_connections) -> None:
    from app.config import get_settings
    from app.connectors.locators import (
        DefinitionSnapshot,
        FoundryDatasetFilesLocator,
        PostgresAppendPolicy,
        postgres_table,
    )
    from app.models import LiveDiagnosticChild
    from app.services import live_diagnostics as diagnostics
    from app.services.pipeline_runs import enqueue_run, snapshot_from_definition

    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert user is not None
        run = diagnostics.create_diagnostic_run(
            db,
            user=user,
            settings=get_settings(),
            submission_key="cancel-at-dispatch-admission",
        )
        checks = json.loads(run.checks_json)
        checks.append(
            {"key": "diagnostic.transfer.cancelled", "status": "pending", "label": "Transfer"}
        )
        run.checks_json = json.dumps(checks, separators=(",", ":"))
        run.status = "running"
        run.worker_token = "cancel-race-worker"
        run.lease_expires_at = utcnow() + timedelta(minutes=5)

        snapshot = DefinitionSnapshot(
            name="Cancelled diagnostic transfer",
            source_provider="mss",
            destination_provider="postgres",
            source=FoundryDatasetFilesLocator(
                dataset_rid="ri.foundry.main.dataset.diagnostic",
                branch="master",
                file_paths=["fixture.csv"],
            ),
            destination=postgres_table("public", "cancelled_diagnostic_fixture"),
            write_policy=PostgresAppendPolicy(),
        )
        pipeline = PipelineDefinition(
            user_id=user.id,
            name=snapshot.name,
            source_provider=snapshot.source_provider,
            source_dataset="ri.foundry.main.dataset.diagnostic",
            source_locator_json=snapshot.source.model_dump_json(),
            destination_provider=snapshot.destination_provider,
            destination_schema="public",
            destination_table="cancelled_diagnostic_fixture",
            destination_locator_json=snapshot.destination.model_dump_json(),
            write_mode="append",
            write_policy_json=snapshot.write_policy.model_dump_json(),
            diagnostic_suite_id=run.id,
            diagnostic_check_key="diagnostic.transfer.cancelled",
        )
        child = LiveDiagnosticChild(
            run_id=run.id,
            user_id=user.id,
            check_key="diagnostic.transfer.cancelled",
            pipeline_definition_id=pipeline.id,
            idempotency_token="c" * 64,
            dispatch_state="prepared",
        )
        db.add_all((pipeline, child))
        db.commit()
        db.refresh(pipeline)

        diagnostics.request_diagnostic_cancel(db, run_id=run.id, user_id=user.id)
        with pytest.raises(LookupError, match="diagnostic pipeline is no longer available"):
            enqueue_run(
                db,
                user=user,
                pipeline=pipeline,
                snapshot=snapshot_from_definition(pipeline),
                idempotency_token=child.idempotency_token,
                diagnostic_child_id=child.id,
                diagnostic_worker_token="cancel-race-worker",
                route_policy=lambda _source, _destination: True,
                writer_policy=lambda _destination: True,
            )
        assert db.scalar(select(PipelineRun.id).where(PipelineRun.user_id == user.id)) is None

        assert diagnostics.reconcile_diagnostic_children(db)
        db.refresh(run)
        db.refresh(child)
        assert run.status == "cancelled"
        assert run.active_slot is None
        assert child.dispatch_state == "cancelled"


def test_diagnostic_child_preflight_rejection_is_reported_without_dispatch(access_app) -> None:
    from app.application.catalogs import CatalogAccess
    from app.config import get_settings
    from app.connectors.errors import ConnectorError, TransferErrorCode
    from app.connectors.locators import (
        DefinitionSnapshot,
        FoundryDatasetFilesLocator,
        PostgresAppendPolicy,
        postgres_table,
    )
    from app.services import live_diagnostics as diagnostics

    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert user is not None
        run = diagnostics.create_diagnostic_run(
            db,
            user=user,
            settings=get_settings(),
            submission_key="preflight-rejection",
        )
        checks = json.loads(run.checks_json)
        checks.append(
            {
                "key": "diagnostic.transfer.synthetic",
                "label": "Diagnostic synthetic transfer",
                "status": "pending",
            }
        )
        run.checks_json = json.dumps(checks, separators=(",", ":"))
        run.status = "running"
        run.worker_token = "diagnostic-worker-token"
        run.lease_expires_at = utcnow() + timedelta(minutes=5)
        snapshot = DefinitionSnapshot(
            name="Synthetic diagnostic transfer",
            source_provider="mss",
            destination_provider="postgres",
            source=FoundryDatasetFilesLocator(
                dataset_rid="ri.foundry.main.dataset.diagnostic",
                branch="master",
                file_paths=["fixture.csv"],
            ),
            destination=postgres_table("public", "diagnostic_fixture"),
            write_policy=PostgresAppendPolicy(),
        )
        pipeline = PipelineDefinition(
            user_id=user.id,
            name=snapshot.name,
            source_provider=snapshot.source_provider,
            source_dataset="ri.foundry.main.dataset.diagnostic",
            source_locator_json=snapshot.source.model_dump_json(),
            destination_provider=snapshot.destination_provider,
            destination_schema="public",
            destination_table="diagnostic_fixture",
            destination_locator_json=snapshot.destination.model_dump_json(),
            write_mode="append",
            write_policy_json=snapshot.write_policy.model_dump_json(),
        )
        db.add(pipeline)
        db.commit()

        class DeniedCatalog:
            def preflight_source(self, _provider, _locator):
                with SessionLocal() as heartbeat_session:
                    concurrent_run = heartbeat_session.get(LiveDiagnosticRun, run.id)
                    assert concurrent_run is not None
                    concurrent_run.lease_expires_at = utcnow() + timedelta(minutes=6)
                    heartbeat_session.commit()
                raise ConnectorError(
                    TransferErrorCode.PERMISSION_DENIED,
                    "secret provider response must not enter the report",
                    retryable=False,
                )

        enqueue_calls: list[str] = []

        def enqueue(child_id: str, token: str, worker_token: str) -> PipelineRun:
            enqueue_calls.append(child_id)
            raise AssertionError(f"unexpected enqueue with token {token}")

        assert (
            diagnostics.dispatch_diagnostic_child(
                db,
                run=run,
                check_key="diagnostic.transfer.synthetic",
                pipeline=pipeline,
                catalog=cast(CatalogAccess, DeniedCatalog()),
                enqueue=enqueue,
            )
            is None
        )
        child = db.scalar(
            select(diagnostics.LiveDiagnosticChild).where(
                diagnostics.LiveDiagnosticChild.run_id == run.id,
                diagnostics.LiveDiagnosticChild.check_key == "diagnostic.transfer.synthetic",
            )
        )
        assert child is not None and child.dispatch_state == "failed"
        db.refresh(run)
        assert run.status == "queued"
        assert run.active_slot == "deployment"
        assert run.worker_token is None
        check = next(
            item
            for item in json.loads(run.checks_json)
            if item["key"] == "diagnostic.transfer.synthetic"
        )
        assert check["status"] == "blocked"
        assert check["code"] == "source_permission_denied"
        assert "secret provider response" not in run.checks_json
        assert enqueue_calls == []

        child.dispatch_state = "dispatching"
        run.status = "waiting_child"
        run.worker_token = None
        run.lease_expires_at = None
        checks = json.loads(run.checks_json)
        for item in checks:
            if item.get("key") == child.check_key:
                item.update(status="running", code="transfer_running")
        run.checks_json = json.dumps(checks, separators=(",", ":"))
        db.commit()
        assert diagnostics.reconcile_diagnostic_children(db)
        db.refresh(run)
        db.refresh(child)
        assert child.dispatch_state == "failed"
        assert run.status == "queued"
        interrupted_check = next(
            item for item in json.loads(run.checks_json) if item.get("key") == child.check_key
        )
        assert interrupted_check["code"] == "transfer_dispatch_interrupted"


def test_databricks_diagnostic_target_identity_uses_publication_identity() -> None:
    from app.domain.locators import DatabricksTableLocator
    from app.services.live_diagnostics import diagnostic_target_identity

    first_locator = DatabricksTableLocator(
        workspace_id="a" * 64,
        catalog="Clinical",
        schema="Reporting",
        table="Visits",
        object_id="object-one",
        connection_generation="credential-generation-one",
        schema_fingerprint="1" * 64,
        sensitivity_fingerprint="2" * 64,
    )
    refreshed_locator = DatabricksTableLocator(
        workspace_id="a" * 64,
        catalog="clinical",
        schema="reporting",
        table="visits",
        object_id="object-two",
        connection_generation="credential-generation-two",
        schema_fingerprint="3" * 64,
        sensitivity_fingerprint="4" * 64,
    )

    def definition(locator: DatabricksTableLocator) -> PipelineDefinition:
        return PipelineDefinition(
            user_id="diagnostic-owner",
            name="Synthetic diagnostic transfer",
            source_provider="mss",
            source_dataset="source",
            destination_provider="databricks",
            write_mode="append",
            destination_locator_json=locator.model_dump_json(),
        )

    first_identity = diagnostic_target_identity(definition(first_locator))
    assert diagnostic_target_identity(definition(refreshed_locator)) == first_identity
    assert (
        diagnostic_target_identity(
            definition(
                DatabricksTableLocator(
                    workspace_id="b" * 64,
                    catalog="Clinical",
                    schema="Reporting",
                    table="Visits",
                )
            )
        )
        != first_identity
    )
    assert (
        diagnostic_target_identity(
            definition(
                DatabricksTableLocator(
                    workspace_id="a" * 64,
                    catalog="Clinical",
                    schema="Reporting",
                    table="DifferentTable",
                )
            )
        )
        != first_identity
    )


def test_owner_routes_hide_generated_diagnostic_pipeline_definitions(client, monkeypatch) -> None:
    from app.config import get_settings
    from app.services.live_diagnostics import create_diagnostic_run
    from app.ui.routes import pipeline_runs

    web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert user is not None
        diagnostic_run = create_diagnostic_run(
            db,
            user=user,
            settings=get_settings(),
            submission_key="generated-definition-route-isolation",
        )
        pipeline = PipelineDefinition(
            user_id=user.id,
            name="Generated diagnostic pipeline",
            source_provider="mss",
            source_dataset="ri.foundry.main.dataset.diagnostic",
            source_locator_json="{}",
            destination_provider="postgres",
            destination_locator_json="{}",
            write_mode="append",
            diagnostic_suite_id=diagnostic_run.id,
            diagnostic_check_key="diagnostic.transfer.synthetic",
        )
        db.add(pipeline)
        db.commit()
        pipeline_id = pipeline.id

    editor = client.get(f"/pipeline?pipeline_id={pipeline_id}")
    assert editor.status_code == 404

    monkeypatch.setattr(
        pipeline_runs,
        "run_owned_sync",
        lambda *_args, **_kwargs: pytest.fail("generated definitions must be rejected first"),
    )
    page = client.get("/admin/diagnostics")
    launched = client.post(
        "/pipeline/runs",
        data={"csrf_token": csrf_from(page.text), "pipeline_id": pipeline_id},
        follow_redirects=False,
    )
    assert launched.status_code == 404
    with SessionLocal() as db:
        assert (
            db.scalar(
                select(PipelineRun.id).where(PipelineRun.pipeline_definition_id == pipeline_id)
            )
            is None
        )


def test_recovered_suite_skips_terminal_read_only_checks(
    access_app, demo_connections, monkeypatch
) -> None:
    from app.config import get_settings
    from app.services import live_diagnostics as diagnostics

    settings = get_settings()
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert user is not None
        run = diagnostics.create_diagnostic_run(
            db, user=user, settings=settings, submission_key="resume-only-unfinished"
        )
        postgres_secret = db.scalar(
            select(UserSecret).where(
                UserSecret.user_id == user.id,
                UserSecret.provider == "postgres",
            )
        )
        assert postgres_secret is not None
        checks = json.loads(run.checks_json)
        for check in checks:
            if check["key"] == "deployment.database":
                check.update(status="passed", code="database_accessible")
            if check["key"] == "postgres.connection":
                check.update(
                    status="passed",
                    code="connection_available",
                    details={
                        "credential_ref": postgres_secret.id,
                        "credential_revision": postgres_secret.updated_at.isoformat(),
                    },
                )
        run.checks_json = json.dumps(checks, separators=(",", ":"))
        db.commit()
        run_id = run.id

    probe_calls: list[str] = []
    connection_calls: list[str] = []
    original_probe = diagnostics._run_database_probe
    original_connection = diagnostics._test_diagnostic_connection

    def count_probe(db, operation):
        probe_calls.append(operation)
        return original_probe(db, operation)

    def count_connection(db, *, provider, **kwargs):
        connection_calls.append(provider)
        return original_connection(db, provider=provider, **kwargs)

    monkeypatch.setattr(diagnostics, "_run_database_probe", count_probe)
    monkeypatch.setattr(diagnostics, "_test_diagnostic_connection", count_connection)
    diagnostics._execute_diagnostic_checks(run_id, settings)

    with SessionLocal() as db:
        run = db.get(LiveDiagnosticRun, run_id)
        assert run is not None
        checks = json.loads(run.checks_json)
        assert run.status == "completed_with_gaps"
        assert (
            next(check for check in checks if check["key"] == "deployment.database")["status"]
            == "passed"
        )
        assert (
            next(check for check in checks if check["key"] == "postgres.connection")["status"]
            == "passed"
        )
        assert (
            next(check for check in checks if check["key"] == "postgres.catalog")["status"]
            == "passed"
        )
    assert "database" not in probe_calls
    assert "schema" in probe_calls
    assert "postgres" not in connection_calls


def test_databricks_compute_race_is_reported_as_blocked(client, monkeypatch) -> None:
    from app.config import get_settings
    from app.connectors.errors import ConnectorError, TransferErrorCode
    from app.services.catalogs import UserCatalog

    web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    with SessionLocal() as db:
        admin = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert admin is not None
        store_user_credentials(
            db,
            get_settings(),
            user=admin,
            provider="databricks",
            credentials={
                "workspace_url": "https://databricks.demo.invalid",
                "token": "synthetic-diagnostics-token",
                "compute_kind": "warehouse",
                "compute_id": "diagnostics-warehouse",
                "http_path": "sql/1.0/warehouses/diagnostics-warehouse",
                "startup_policy": "manual",
            },
        )

    original_list_namespaces = UserCatalog.list_namespaces

    def warehouse_stops(self, provider):
        if provider == "databricks":
            raise ConnectorError(TransferErrorCode.COMPUTE_NOT_READY, "synthetic race")
        return original_list_namespaces(self, provider)

    monkeypatch.setattr(UserCatalog, "list_namespaces", warehouse_stops)
    page = client.get("/admin/diagnostics")
    started = client.post(
        "/admin/diagnostics/run",
        data={"csrf_token": csrf_from(page.text)},
        follow_redirects=False,
    )
    run_id = parse_qs(urlparse(started.headers["location"]).query)["run_id"][0]
    assert process_queued_diagnostic_run(client)

    with SessionLocal() as db:
        run = db.get(LiveDiagnosticRun, run_id)
        assert run is not None
        checks = json.loads(run.checks_json)
        sql_check = next(check for check in checks if check["key"] == "databricks.catalog")
        assert sql_check["status"] == "blocked"
        assert sql_check["code"] == "compute_not_ready"


def test_catalog_failure_logs_the_visible_diagnostic_reference(client, monkeypatch, caplog) -> None:
    from app.config import get_settings
    from app.connectors.errors import ConnectorError, TransferErrorCode
    from app.services.catalogs import UserCatalog

    web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    with SessionLocal() as db:
        admin = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert admin is not None
        store_user_credentials(
            db,
            get_settings(),
            user=admin,
            provider="postgres",
            credentials={
                "host": "warehouse.internal.example",
                "port": "5432",
                "database": "diagnostics",
                "username": "diagnostics_user",
                "password": "synthetic-diagnostics-password",
                "sslmode": "verify-full",
            },
        )

    original_list_namespaces = UserCatalog.list_namespaces

    def provider_rejects_probe(self, provider):
        if provider == "postgres":
            raise ConnectorError(
                TransferErrorCode.TLS_FAILED,
                "synthetic provider detail",
                http_status=503,
                sqlstate="08001",
                provider_correlation_id="synthetic-correlation",
            )
        return original_list_namespaces(self, provider)

    monkeypatch.setattr(UserCatalog, "list_namespaces", provider_rejects_probe)
    page = client.get("/admin/diagnostics")
    started = client.post(
        "/admin/diagnostics/run",
        data={"csrf_token": csrf_from(page.text)},
        follow_redirects=False,
    )
    run_id = parse_qs(urlparse(started.headers["location"]).query)["run_id"][0]
    assert process_queued_diagnostic_run(client)

    report = client.get(f"/admin/diagnostics/runs/{run_id}/report")
    assert report.status_code == 200
    assert f"support reference: {run_id}" in report.text
    assert "HTTP status: 503" in report.text
    assert "SQLSTATE: 08001" in report.text
    assert "code: tls_failed" in report.text
    for forbidden in (
        "synthetic provider detail",
        "synthetic-correlation",
        "warehouse.internal.example",
        "synthetic-diagnostics-password",
    ):
        assert forbidden not in report.text

    failure = next(
        record
        for record in caplog.records
        if getattr(record, "event", "") == "diagnostic.check.failed"
        and getattr(record, "run_id", "") == run_id
    )
    assert failure.reference_id == run_id
    assert failure.provider == "postgres"
    assert failure.error_code == "tls_failed"
    assert "synthetic provider detail" not in failure.getMessage()
    with SessionLocal() as db:
        events = db.scalars(
            select(AuditEvent).where(AuditEvent.event_type == "error.diagnostic.check.failed")
        ).all()
        details = next(json.loads(event.detail) for event in events if run_id in event.detail)
        assert details["http_status"] == 503
        assert details["sqlstate"] == "08001"
        assert details["provider_correlation_id"] == "synthetic-correlation"
        assert "provider_rejects_probe" in details["traceback"]
        assert "synthetic provider detail" not in json.dumps(details)

    response = client.get(
        "/admin/audit/results",
        params={"event_type": run_id},
        headers={"HX-Request": "true", "HX-Target": "audit-results-region"},
    )
    assert response.status_code == 200
    assert "Copy error details" in response.text
    assert "synthetic-correlation" in response.text
    assert "synthetic provider detail" not in response.text


@pytest.mark.parametrize(
    "access_app", ["sqlite", pytest.param("postgres", marks=pytest.mark.postgres)], indirect=True
)
def test_diagnostics_checks_saved_demo_connections_and_catalogs(client) -> None:
    from app.config import get_settings
    from app.services.live_diagnostics import format_readiness_report

    web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    with SessionLocal() as db:
        admin = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert admin is not None
        store_user_credentials(
            db,
            get_settings(),
            user=admin,
            provider="postgres",
            credentials={
                "host": "warehouse.internal.example",
                "port": "5432",
                "database": "diagnostics",
                "username": "diagnostics_user",
                "password": "synthetic-diagnostics-password",
                "sslmode": "verify-full",
            },
        )
        stale_cache = PipelineCatalogCache(
            user_id=admin.id,
            provider="postgres",
            namespace="",
            payload_json='{"items":[]}',
            expires_at=utcnow() + timedelta(hours=1),
        )
        db.add(stale_cache)
        db.commit()
        store_user_credentials(
            db,
            get_settings(),
            user=admin,
            provider="databricks",
            credentials={
                "workspace_url": "https://databricks.demo.invalid",
                "token": "synthetic-diagnostics-token",
                "compute_kind": "warehouse",
                "compute_id": "diagnostics-warehouse",
                "http_path": "sql/1.0/warehouses/diagnostics-warehouse",
                "startup_policy": "manual",
            },
        )

    page = client.get("/admin/diagnostics")
    started = client.post(
        "/admin/diagnostics/run",
        data={"csrf_token": csrf_from(page.text)},
        follow_redirects=False,
    )
    run_id = parse_qs(urlparse(started.headers["location"]).query)["run_id"][0]
    assert process_queued_diagnostic_run(client)
    with SessionLocal() as db:
        run = db.scalar(select(LiveDiagnosticRun).where(LiveDiagnosticRun.id == run_id))
        assert run is not None
        checks = json.loads(run.checks_json)
        assert (
            next(check for check in checks if check["key"] == "postgres.connection")["status"]
            == "passed"
        )
        assert (
            next(check for check in checks if check["key"] == "postgres.catalog")["status"]
            == "passed"
        )
        databricks_management = next(
            check for check in checks if check["key"] == "databricks.connection"
        )
        databricks_compute = next(check for check in checks if check["key"] == "databricks.compute")
        databricks_catalog = next(check for check in checks if check["key"] == "databricks.catalog")
        assert databricks_management["status"] == "passed"
        assert databricks_management["code"] == "management_api_available"
        assert databricks_compute["status"] == "passed"
        assert databricks_compute["code"] == "compute_ready"
        assert databricks_compute["details"] == {
            "compute_kind": "warehouse",
            "initial_compute_state": "RUNNING",
            "last_compute_state": "RUNNING",
            "startup_outcome": "already_running",
        }
        report = format_readiness_report(run, db=db)
        assert (
            "Compute kind: warehouse; initial state: RUNNING; last observed state: RUNNING; startup: already_running"
            in report
        )
        assert databricks_catalog["status"] == "passed"
        assert databricks_catalog["code"] == "databricks_sql_catalog_available"
        postgres_cache = db.scalar(
            select(PipelineCatalogCache).where(
                PipelineCatalogCache.user_id == admin.id,
                PipelineCatalogCache.provider == "postgres",
                PipelineCatalogCache.namespace == "",
            )
        )
        assert postgres_cache is not None
        assert postgres_cache.payload_json == '{"items":[]}'


@pytest.mark.parametrize(
    ("dataset_rid", "expected_code", "expected_connection_status", "expected_catalog_status"),
    [
        (None, "default_dataset_not_configured", "missing", "blocked"),
        ("ri.foundry.main.dataset.missing", "source_not_found", "failed", "failed"),
    ],
)
def test_foundry_diagnostic_reports_default_dataset_failure_from_one_probe(
    client,
    monkeypatch,
    dataset_rid,
    expected_code,
    expected_connection_status,
    expected_catalog_status,
) -> None:
    from app.config import get_settings
    from app.connectors.fake import FakeFoundryConnector
    from app.services.demo import DEMO_CONNECTION_CREDENTIALS

    web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    credentials = dict(DEMO_CONNECTION_CREDENTIALS["mss"])
    if dataset_rid is None:
        credentials.pop("dataset_rid")
    else:
        credentials["dataset_rid"] = dataset_rid
    with SessionLocal() as db:
        admin = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert admin is not None
        store_user_credentials(
            db,
            get_settings(),
            user=admin,
            provider="mss",
            credentials=credentials,
        )

    calls = 0
    original_probe = FakeFoundryConnector.test_diagnostic_connection

    def count_probe(self, saved_credentials):
        nonlocal calls
        calls += 1
        return original_probe(self, saved_credentials)

    monkeypatch.setattr(FakeFoundryConnector, "test_diagnostic_connection", count_probe)
    page = client.get("/admin/diagnostics")
    started = client.post(
        "/admin/diagnostics/run",
        data={"csrf_token": csrf_from(page.text)},
        follow_redirects=False,
    )
    run_id = parse_qs(urlparse(started.headers["location"]).query)["run_id"][0]
    assert process_queued_diagnostic_run(client)

    with SessionLocal() as db:
        run = db.get(LiveDiagnosticRun, run_id)
        assert run is not None
        checks = json.loads(run.checks_json)
        connection = next(check for check in checks if check["key"] == "mss.connection")
        catalog = next(check for check in checks if check["key"] == "mss.catalog")

    assert calls == 1
    assert connection["status"] == expected_connection_status
    assert connection["code"] == expected_code
    assert catalog["status"] == expected_catalog_status
    assert catalog["code"] == (
        "connection_check_required" if expected_catalog_status == "blocked" else expected_code
    )
    assert dataset_rid is None or dataset_rid not in run.checks_json


@pytest.mark.parametrize(
    ("change", "expected_status", "expected_code"),
    [
        ("rotate", "blocked", "credentials_stale"),
        ("revoke", "blocked", "administrator_unavailable"),
        ("provider_denial", "failed", "permission_denied"),
    ],
)
def test_databricks_diagnostic_guard_classifies_provider_and_run_changes(
    client, monkeypatch, change, expected_status, expected_code
) -> None:
    from app.config import get_settings
    from app.connectors.errors import ConnectorError, TransferErrorCode
    from app.services.catalogs import UserCatalog

    web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    with SessionLocal() as db:
        admin = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert admin is not None
        store_user_credentials(
            db,
            get_settings(),
            user=admin,
            provider="databricks",
            credentials={
                "workspace_url": "https://databricks.demo.invalid",
                "token": "synthetic-diagnostics-token",
                "compute_kind": "warehouse",
                "compute_id": "diagnostics-warehouse",
                "http_path": "sql/1.0/warehouses/diagnostics-warehouse",
                "startup_policy": "manual",
            },
        )

    original_list_namespaces = UserCatalog.list_namespaces

    def change_after_credentials_resolve(self, provider):
        if provider == "databricks":
            if change == "provider_denial":
                raise ConnectorError(
                    TransferErrorCode.PERMISSION_DENIED,
                    "synthetic provider denial",
                    retryable=False,
                )
            credentials = self._credentials_for(provider)
            with SessionLocal() as second_session:
                if change == "revoke":
                    admin = second_session.scalar(select(User).where(User.email == ADMIN_EMAIL))
                    assert admin is not None
                    admin.status = "inactive"
                else:
                    secret = second_session.scalar(
                        select(UserSecret).where(
                            UserSecret.user_id == self.user.id,
                            UserSecret.provider == provider,
                        )
                    )
                    assert secret is not None
                    secret.updated_at += timedelta(seconds=1)
                second_session.commit()
            credentials["_authorization_check"]()
        return original_list_namespaces(self, provider)

    monkeypatch.setattr(UserCatalog, "list_namespaces", change_after_credentials_resolve)
    page = client.get("/admin/diagnostics")
    started = client.post(
        "/admin/diagnostics/run",
        data={"csrf_token": csrf_from(page.text)},
        follow_redirects=False,
    )
    run_id = parse_qs(urlparse(started.headers["location"]).query)["run_id"][0]
    assert process_queued_diagnostic_run(client)

    with SessionLocal() as db:
        run = db.get(LiveDiagnosticRun, run_id)
        assert run is not None
        checks = json.loads(run.checks_json)
        catalog = next(check for check in checks if check["key"] == "databricks.catalog")
        assert catalog["status"] == expected_status
        assert catalog["code"] == expected_code
        if change == "revoke":
            assert all(check["status"] != "pending" for check in checks)


def test_unfingerprinted_diagnostic_hold_is_scoped_to_its_owner(access_app, make_user) -> None:
    from app.services import live_diagnostics as diagnostics

    holder = make_user("legacy-diagnostic-hold@example.gov", roles=("admin",))
    with SessionLocal() as db:
        other_admin = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert other_admin is not None
        legacy_identity = "locator-only-target"
        run = LiveDiagnosticRun(user_id=holder.id, status="completed_with_failures")
        db.add(run)
        db.flush()
        db.add(
            LiveDiagnosticResource(
                run_id=run.id,
                check_key="diagnostic.transfer.synthetic",
                provider="postgres",
                resource_kind="table",
                resource_intent="fixture",
                resource_identity=legacy_identity,
                state="uncertain",
            )
        )
        db.commit()

        diagnostics.require_diagnostic_target_available(
            db,
            user_id=other_admin.id,
            provider="postgres",
            resource_identity=legacy_identity,
            legacy_resource_identity=legacy_identity,
        )
        with pytest.raises(ValueError, match="held for reconciliation"):
            diagnostics.require_diagnostic_target_available(
                db,
                user_id=holder.id,
                provider="postgres",
                resource_identity=legacy_identity,
                legacy_resource_identity=legacy_identity,
            )


def test_databricks_diagnostic_hold_matches_across_admins(access_app, make_user) -> None:
    from app.services import live_diagnostics as diagnostics

    holder = make_user("databricks-hold-owner@example.gov", roles=("admin",))
    target_identity = "workspace-catalog-schema-table-key"
    with SessionLocal() as db:
        other_admin = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert other_admin is not None
        run = LiveDiagnosticRun(user_id=holder.id, status="completed_with_failures")
        db.add(run)
        db.flush()
        db.add(
            LiveDiagnosticResource(
                run_id=run.id,
                check_key="diagnostic.transfer.synthetic",
                provider="databricks",
                resource_kind="table",
                resource_intent="fixture",
                resource_identity=target_identity,
                state="uncertain",
            )
        )
        db.commit()
        with pytest.raises(ValueError, match="held for reconciliation"):
            diagnostics.require_diagnostic_target_available(
                db,
                user_id=other_admin.id,
                provider="databricks",
                resource_identity=target_identity,
                legacy_resource_identity=target_identity,
            )


def test_cancelled_suite_cancels_linked_pipeline_and_worker_observes_it(
    access_app, demo_connections
) -> None:
    from app.config import get_settings
    from app.models import LiveDiagnosticChild
    from app.services import live_diagnostics as diagnostics

    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert user is not None
        diagnostic_run = diagnostics.create_diagnostic_run(
            db,
            user=user,
            settings=get_settings(),
            submission_key="cancel-linked-child",
        )
        pipeline_run = PipelineRun(
            user_id=user.id,
            definition_snapshot_json="{}",
            status=PipelineRunStatus.QUEUED.value,
            stage="queued",
        )
        db.add(pipeline_run)
        db.flush()
        child = LiveDiagnosticChild(
            run_id=diagnostic_run.id,
            user_id=user.id,
            check_key="diagnostic.transfer.synthetic",
            pipeline_run_id=pipeline_run.id,
            idempotency_token="d" * 64,
            dispatch_state="linked",
        )
        db.add(child)
        db.commit()

        diagnostics.request_diagnostic_cancel(db, run_id=diagnostic_run.id, user_id=user.id)
        db.refresh(pipeline_run)
        assert pipeline_run.status == PipelineRunStatus.CANCELLED.value
        assert diagnostics.diagnostic_child_cancel_requested(db, pipeline_run_id=pipeline_run.id)


def test_diagnostic_deadline_is_visible_to_active_child_worker(
    access_app, demo_connections
) -> None:
    from app.config import get_settings
    from app.models import LiveDiagnosticChild
    from app.services import live_diagnostics as diagnostics

    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert user is not None
        diagnostic_run = diagnostics.create_diagnostic_run(
            db,
            user=user,
            settings=get_settings(),
            submission_key="deadline-linked-child",
        )
        pipeline_run = PipelineRun(
            user_id=user.id,
            definition_snapshot_json="{}",
            status=PipelineRunStatus.LOADING.value,
            stage="loading",
        )
        db.add(pipeline_run)
        db.flush()
        db.add(
            LiveDiagnosticChild(
                run_id=diagnostic_run.id,
                user_id=user.id,
                check_key="diagnostic.transfer.synthetic",
                pipeline_run_id=pipeline_run.id,
                idempotency_token="e" * 64,
                dispatch_state="linked",
            )
        )
        diagnostic_run.deadline_at = utcnow() - timedelta(seconds=1)
        db.commit()

        assert diagnostics.diagnostic_child_cancel_requested(db, pipeline_run_id=pipeline_run.id)


def test_diagnostic_resource_resolution_requires_owner_and_confirmation(client, make_user) -> None:
    from app.config import get_settings
    from app.services.live_diagnostics import create_diagnostic_run

    web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    other_admin = make_user("unrelated-hold-admin@example.gov", roles=("admin",))
    with SessionLocal() as db:
        owner = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert owner is not None
        run = create_diagnostic_run(
            db,
            user=owner,
            settings=get_settings(),
            submission_key="visible-hold-resolution",
        )
        resource = LiveDiagnosticResource(
            run_id=run.id,
            check_key="diagnostic.transfer.synthetic",
            provider="postgres",
            resource_kind="table",
            resource_intent="diagnostic destination write",
            resource_identity="safe-identity",
            state="reconciliation_required",
        )
        db.add(resource)
        db.commit()
        resource_id = resource.id
        with pytest.raises(LookupError, match="Diagnostic resource not found"):
            from app.services.live_diagnostics import resolve_diagnostic_resource

            resolve_diagnostic_resource(db, resource_id=resource_id, user_id=other_admin.id)

    page = client.get(f"/admin/diagnostics?run_id={run.id}")
    assert "Destination review" in page.text
    assert page.text.index("Destination review") < page.text.index("Deployment")
    assert "I verified this exact target and completed cleanup" in page.text
    csrf_token = csrf_from(page.text)

    unconfirmed = client.post(
        f"/admin/diagnostics/resources/{resource_id}/resolve",
        data={"csrf_token": csrf_token},
        follow_redirects=False,
    )
    assert unconfirmed.status_code == 422

    denied = client.post(
        f"/admin/diagnostics/resources/{resource_id}/resolve",
        data={"csrf_token": csrf_token, "confirm_reconciliation": "yes"},
        follow_redirects=False,
    )
    assert denied.status_code == 303
    with SessionLocal() as db:
        persisted = db.get(LiveDiagnosticResource, resource_id)
        assert persisted is not None
        assert persisted.state == "resolved"


@pytest.mark.parametrize(
    "scenario", ["resume", "changed", "removed", "poll_failure", "late_compute", "late_sql"]
)
def test_diagnostics_waits_resumes_and_retries_sql_after_compute_start(
    client, monkeypatch, scenario
) -> None:
    from types import SimpleNamespace

    from databricks.sql.exc import RequestError

    from app.config import get_settings
    from app.connectors.base import ConnectionHealth
    from app.connectors.databricks import _provider_error
    from app.connectors.errors import ConnectorError, TransferErrorCode
    from app.services import databricks_compute
    from app.services import live_diagnostics as diagnostics
    from app.services.catalogs import UserCatalog

    web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    settings = get_settings()
    now = [utcnow()]
    late = scenario in {"late_compute", "late_sql"}
    if late:
        monkeypatch.setattr(diagnostics, "utcnow", lambda: now[0])
    with SessionLocal() as db:
        admin = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert admin is not None
        store_user_credentials(
            db,
            settings,
            user=admin,
            provider="databricks",
            credentials={
                "workspace_url": "https://databricks.demo.invalid",
                "token": "synthetic-diagnostics-token",
                "compute_kind": "warehouse",
                "compute_id": "diagnostics-warehouse",
                "http_path": "sql/1.0/warehouses/diagnostics-warehouse",
                "startup_policy": "allow_start",
            },
        )
        run = diagnostics.create_diagnostic_run(db, user=admin, settings=settings)
        run_id = run.id
        if late:
            checks = json.loads(run.checks_json)
            compute = next(check for check in checks if check["key"] == "databricks.compute")
            compute["details"] = {
                "startup_deadline_at": (now[0] + timedelta(seconds=5)).isoformat()
            }
            run.checks_json = json.dumps(checks)
            db.commit()

    original_test = diagnostics._test_diagnostic_connection

    def test_connection(db, **kwargs):
        if kwargs["provider"] == "databricks":
            return ConnectionHealth("connected", "synthetic", 0, runtime_status="STOPPED")
        return original_test(db, **kwargs)

    starts = []
    observations = iter(["PENDING", "PENDING", "RUNNING"])
    waits = []
    catalogs = []
    monkeypatch.setattr(diagnostics, "_test_diagnostic_connection", test_connection)
    monkeypatch.setattr(
        databricks_compute,
        "request_compute_start",
        lambda *args, **kwargs: (
            kwargs["before_start"](),
            starts.append(True),
            {"outcome": "start_submitted"},
        )[-1],
    )

    def compute_status(_credentials):
        if scenario == "poll_failure":
            raise ConnectorError(
                TransferErrorCode.PERMISSION_DENIED,
                "synthetic provider detail",
                http_status=403,
                provider_correlation_id="safe-compute-reference",
            )
        if scenario == "late_compute":
            now[0] += timedelta(seconds=6)
            return {"state": "RUNNING"}
        if scenario == "late_sql":
            return {"state": "RUNNING"}
        return {"state": next(observations)}

    monkeypatch.setattr(
        diagnostics,
        "_diagnostic_connection_tester_for",
        lambda provider: SimpleNamespace(compute_status=compute_status),
    )

    def wait(seconds):
        waits.append(seconds)
        if len(waits) == 1:
            if scenario == "changed":
                with SessionLocal() as db:
                    secret = db.scalar(
                        select(UserSecret).where(UserSecret.provider == "databricks")
                    )
                    assert secret is not None
                    secret.updated_at = utcnow() + timedelta(seconds=1)
                    db.commit()
            elif scenario in {"resume", "removed"}:
                raise diagnostics.DiagnosticWorkerStopping()

    monkeypatch.setattr(diagnostics, "_diagnostic_wait", wait)
    original_list_namespaces = UserCatalog.list_namespaces

    def list_namespaces(self, provider):
        if provider == "databricks":
            catalogs.append(provider)
            if scenario == "late_sql":
                now[0] += timedelta(seconds=6)
                return []
            if len(catalogs) == 1:
                raise _provider_error(
                    RequestError("synthetic", context={"http-code": 503}), "SQL connection"
                )
        return original_list_namespaces(self, provider)

    monkeypatch.setattr(UserCatalog, "list_namespaces", list_namespaces)
    assert process_queued_diagnostic_run(client)
    if scenario in {"poll_failure", "late_compute", "late_sql"}:
        with SessionLocal() as db:
            run = db.get(LiveDiagnosticRun, run_id)
            assert run is not None
            checks = {c["key"]: c for c in json.loads(run.checks_json)}
            if scenario == "poll_failure":
                assert checks["databricks.compute"]["code"] == "permission_denied"
                assert checks["databricks.compute"]["status"] == "blocked"
                error = db.scalar(
                    select(AuditEvent).where(
                        AuditEvent.event_type == "error.diagnostic.check.failed",
                        AuditEvent.detail.contains(run_id),
                    )
                )
                assert error is not None
                facts = json.loads(error.detail)
                assert facts["http_status"] == 403
                assert facts["provider_correlation_id"] == "safe-compute-reference"
                assert "compute_status" in facts["traceback"]
                assert "synthetic provider detail" not in error.detail
            elif scenario == "late_compute":
                assert checks["databricks.compute"]["code"] == "compute_start_timeout"
                assert not catalogs
            else:
                assert checks["databricks.compute"]["status"] == "passed"
                assert checks["databricks.catalog"]["code"] == "connection_timeout"
                assert checks["databricks.catalog"]["status"] == "failed"
        assert starts == [True]
        return
    if scenario == "changed":
        with SessionLocal() as db:
            run = db.get(LiveDiagnosticRun, run_id)
            assert run is not None and run.status == "completed_with_gaps"
            checks = {c["key"]: c for c in json.loads(run.checks_json)}
            for key in ("databricks.compute", "databricks.catalog"):
                assert checks[key]["status"] == "blocked"
                assert checks[key]["code"] == "credentials_stale"
            assert checks["deployment.database"]["status"] == "passed"
        assert starts == [True]
        assert not catalogs
        return
    with SessionLocal() as db:
        run = db.get(LiveDiagnosticRun, run_id)
        assert run is not None and run.status == "queued"
        check = next(c for c in json.loads(run.checks_json) if c["key"] == "databricks.compute")
        assert check["details"]["startup_outcome"] == "start_submitted"
        deadline = check["details"]["startup_deadline_at"]
    assert not catalogs
    if scenario == "removed":
        with SessionLocal() as db:
            secret = db.scalar(select(UserSecret).where(UserSecret.provider == "databricks"))
            assert secret is not None
            db.delete(secret)
            db.commit()
    assert process_queued_diagnostic_run(client)
    if scenario == "removed":
        with SessionLocal() as db:
            run = db.get(LiveDiagnosticRun, run_id)
            assert run is not None and run.status == "completed_with_gaps"
            checks = {c["key"]: c for c in json.loads(run.checks_json)}
            assert checks["databricks.connection"]["status"] == "passed"
            assert checks["databricks.compute"]["code"] == "credentials_stale"
            assert checks["databricks.catalog"]["code"] == "credentials_stale"
        assert starts == [True]
        assert not catalogs
        return
    with SessionLocal() as db:
        run = db.get(LiveDiagnosticRun, run_id)
        assert run is not None and run.status == "completed_with_gaps"
        checks = {c["key"]: c for c in json.loads(run.checks_json)}
        assert checks["databricks.compute"]["code"] == "compute_ready_after_start"
        assert checks["databricks.compute"]["details"]["startup_deadline_at"] == deadline
        assert checks["databricks.compute"]["details"]["initial_compute_state"] == "STOPPED"
        assert checks["databricks.compute"]["details"]["last_compute_state"] == "RUNNING"
        assert checks["databricks.compute"]["details"]["compute_kind"] == "warehouse"
        assert (
            "initial state: STOPPED; last observed state: RUNNING; startup: start_submitted"
            in diagnostics.format_readiness_report(run, db=db)
        )
        assert checks["databricks.catalog"]["status"] == "passed"
    assert starts == [True]
    assert catalogs == ["databricks", "databricks"]
    assert len(waits) == 3


@pytest.mark.parametrize(
    ("outcome", "code"),
    [
        ("ok", "spool_available"),
        ("timeout", "spool_timeout"),
        ("unconfirmed", "spool_cleanup_unconfirmed"),
        ("launch", "spool_unavailable"),
    ],
)
def test_diagnostic_spool_outcomes_are_persisted(
    access_app, tmp_path, monkeypatch, outcome, code
) -> None:
    import subprocess

    from app.config import get_settings
    from app.services import live_diagnostics as diagnostics

    settings = get_settings().model_copy(update={"pipeline_spool_root": str(tmp_path)})

    def probe(*args, **kwargs):
        if outcome == "timeout":
            raise subprocess.TimeoutExpired("synthetic probe", 1)
        if outcome == "launch":
            raise diagnostics._SpoolProbeLaunchFailure()
        return {"ok": outcome == "ok", "cleanup_ok": outcome == "ok"}

    monkeypatch.setattr(diagnostics, "_run_spool_process", probe)
    monkeypatch.setattr(diagnostics, "_cleanup_spool_probe", lambda *args: outcome != "unconfirmed")
    with SessionLocal() as db:
        admin = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert admin is not None
        run = diagnostics.create_diagnostic_run(db, user=admin, settings=settings)
        run_id = run.id
    assert diagnostics._execute_diagnostic_checks(run_id, settings)
    with SessionLocal() as db:
        run = db.get(LiveDiagnosticRun, run_id)
        assert run is not None
        result = next(
            check for check in json.loads(run.checks_json) if check["key"] == "deployment.spool"
        )
        assert result["code"] == code
        assert result["status"] == ("passed" if outcome == "ok" else "failed")


@pytest.mark.parametrize(
    ("state", "gate", "policy", "expected_code"),
    [
        ("STOPPED", True, "manual", "compute_start_not_authorized"),
        ("FAILED", True, "allow_start", "compute_start_failed"),
        ("STOPPED", False, "allow_start", "sql_operations_disabled"),
    ],
)
def test_databricks_early_exit_preserves_observed_compute_facts(
    client,
    monkeypatch,
    state,
    gate,
    policy,
    expected_code,
):
    from app.config import get_settings
    from app.connectors.base import ConnectionHealth
    from app.services import databricks_compute
    from app.services import live_diagnostics as diagnostics

    settings = get_settings()
    monkeypatch.setattr(
        cast(FastAPI, client.app).state.execution,
        "execution_settings",
        settings.model_copy(update={"pipeline_databricks_startup_contract_verified": gate}),
    )
    web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    with SessionLocal() as db:
        admin = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert admin is not None
        store_user_credentials(
            db,
            settings,
            user=admin,
            provider="databricks",
            credentials={
                "workspace_url": "https://databricks.demo.invalid",
                "token": "synthetic-diagnostics-token",
                "compute_kind": "warehouse",
                "compute_id": "diagnostics-warehouse",
                "http_path": "sql/1.0/warehouses/diagnostics-warehouse",
                "startup_policy": policy,
            },
        )
        run_id = diagnostics.create_diagnostic_run(db, user=admin, settings=settings).id
    original_test = diagnostics._test_diagnostic_connection

    def test_connection(db, **kwargs):
        if kwargs["provider"] == "databricks":
            return ConnectionHealth(
                "connected", "synthetic", 0, runtime_status=state, compute_kind="warehouse"
            )
        return original_test(db, **kwargs)

    def unexpected_start(*args, **kwargs):
        pytest.fail("Early-exit readiness checks must not submit a start")

    monkeypatch.setattr(diagnostics, "_test_diagnostic_connection", test_connection)
    monkeypatch.setattr(databricks_compute, "request_compute_start", unexpected_start)
    assert process_queued_diagnostic_run(client)
    with SessionLocal() as db:
        run = db.get(LiveDiagnosticRun, run_id)
        assert run is not None
        checks = {check["key"]: check for check in json.loads(run.checks_json)}
        compute = checks["databricks.compute"]
        assert compute["code"] == expected_code
        assert compute["details"] == {
            "compute_kind": "warehouse",
            "initial_compute_state": state,
            "last_compute_state": state,
            "startup_outcome": "not_requested",
        }
        report = diagnostics.format_readiness_report(run, db=db)
        assert (
            f"Compute kind: warehouse; initial state: {state}; last observed state: {state}; startup: not_requested"
            in report
        )
