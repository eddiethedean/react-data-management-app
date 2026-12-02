"""LD-5 launch, actual pipeline readback and independent cleanup evidence."""

import json
import uuid
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

import pytest
from psycopg import sql
from sqlalchemy import select

from app.config import get_settings
from app.connectors.postgres import PostgresConnector, connect
from app.database import SessionLocal
from app.models import (
    LiveDiagnosticChild,
    LiveDiagnosticPreview,
    LiveDiagnosticResource,
    LiveDiagnosticRun,
    PipelineDefinition,
    PipelineRun,
    PipelineUpload,
    User,
)
from app.services.diagnostic_scratch import ScratchApproval, endpoint_fingerprint
from app.services.diagnostic_smoke_fixture import CHECKSUM, CONTENT, EXPECTED, rows_match
from app.services.pipeline_tasks import (
    process_pending_diagnostic_run_background,
    process_pending_pipeline_run_background,
)
from app.services.secrets import store_user_credentials
from tests.helpers import ADMIN_EMAIL, csrf_from, web_login
from tests.test_diagnostic_scratch import tls_postgres_credentials  # noqa: F401


def test_frozen_fixture_typed_values():
    assert CHECKSUM == "826f1fcb0809965322da0cc513d08a5227b776e1a6bf6ba978b912e87d4c8b9b"
    assert len(CONTENT) == 197
    assert rows_match(list(reversed(EXPECTED)))
    changed = list(EXPECTED)
    changed[0] = (1, "alpha", 10, Decimal("12.5"), True, "sample")
    assert not rows_match(changed)
    assert not rows_match([EXPECTED[0]] * 6)


@pytest.mark.parametrize(
    ("backend", "cleanup", "outcome"),
    [
        ("demo", "automatic", "verified"),
        ("demo", "manual", "verified"),
        pytest.param("postgres", "automatic", "verified", marks=pytest.mark.postgres),
        pytest.param("postgres", "manual", "verified", marks=pytest.mark.postgres),
        pytest.param("postgres", "automatic", "mismatch", marks=pytest.mark.postgres),
        pytest.param("postgres", "automatic", "extra_rows", marks=pytest.mark.postgres),
        pytest.param("postgres", "automatic", "missing_rows", marks=pytest.mark.postgres),
        pytest.param("postgres", "automatic", "key_mismatch", marks=pytest.mark.postgres),
        pytest.param("postgres", "automatic", "schema_mismatch", marks=pytest.mark.postgres),
        pytest.param("postgres", "automatic", "byte_limit", marks=pytest.mark.postgres),
        ("demo", "automatic", "inconsistent"),
        ("demo", "automatic", "lost_readback"),
        ("demo", "automatic", "lost_cleanup"),
        pytest.param("postgres", "automatic", "incomplete", marks=pytest.mark.postgres),
        pytest.param("postgres", "automatic", "cleanup_failure", marks=pytest.mark.postgres),
        pytest.param("postgres", "automatic", "occupied", marks=pytest.mark.postgres),
        ("demo", "automatic", "tampered"),
        ("demo", "automatic", "stale"),
        ("demo", "automatic", "cancel"),
    ],
)
def test_smoke_end_to_end(
    client,
    access_app,
    request_settings_override,
    monkeypatch,
    tmp_path,
    cleanup,
    backend,
    outcome,
    request,
):
    credentials = {
        "host": "warehouse.example.invalid",
        "port": "5432",
        "database": "demo",
        "username": "smoke",
        "password": "synthetic-only",
        "sslmode": "require",
    }
    if backend == "postgres":
        credentials = request.getfixturevalue("tls_postgres_credentials")
    approval = ScratchApproval(
        approval_id="pg-smoke",
        provider="postgres",
        endpoint_fingerprint=endpoint_fingerprint("postgres", credentials),
        namespace={"schema": "scratch" if backend == "postgres" else "public"},
        cleanup=cleanup,
    )
    settings = get_settings().model_copy(
        update={
            "diagnostic_scratch_approvals": json.dumps([approval.model_dump(mode="json")]),
            "pipeline_spool_root": str(tmp_path / "spool"),
        }
    )
    (tmp_path / "spool").mkdir()
    request_settings_override(settings)
    runtime = access_app.state.execution
    monkeypatch.setattr(runtime, "execution_settings", settings)
    if backend == "postgres":
        from app.connectors.registry import ConnectorRegistry, load_builtin_connectors

        registry = ConnectorRegistry()
        load_builtin_connectors(demo=True, registry=registry, settings=settings)
        registry.register(lambda: PostgresConnector(settings))
        monkeypatch.setattr(runtime, "connectors", registry.snapshot(settings))
        with connect(credentials, settings) as remote:
            remote.execute("CREATE SCHEMA scratch")
            remote.execute("CREATE TABLE scratch.sibling (value integer)")
            remote.execute("INSERT INTO scratch.sibling VALUES (7)")
    with SessionLocal() as db:
        owner = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert owner is not None
        store_user_credentials(
            db, settings, user=owner, provider="postgres", credentials=credentials
        )
    web_login(client)
    csrf = csrf_from(client.get("/admin/diagnostics").text)
    response = client.post(
        "/admin/diagnostics/scratch/preview",
        data={
            "approval_id": approval.approval_id,
            "submission_key": str(uuid.uuid4()),
            "csrf_token": csrf,
        },
    )
    assert response.status_code == 303
    preview_id = parse_qs(urlsplit(response.headers["location"]).query)["preview_id"][0]
    url = f"/admin/diagnostics/scratch/previews/{preview_id}"
    assert client.post(f"{url}/run", data={"csrf_token": csrf}).status_code == 409
    assert client.post(f"{url}/accept", data={"csrf_token": csrf}).status_code == 303
    page = client.get(response.headers["location"])
    assert "Run CSV to PostgreSQL smoke transfer" in page.text
    launched = client.post(f"{url}/run", data={"csrf_token": csrf})
    assert launched.status_code == 303, launched.text
    suite_id = parse_qs(urlsplit(launched.headers["location"]).query)["run_id"][0]
    assert (
        client.post(f"{url}/run", data={"csrf_token": csrf}).headers["location"]
        == launched.headers["location"]
    )
    with SessionLocal() as db:
        preview = db.get(LiveDiagnosticPreview, preview_id)
        assert preview is not None and preview.accepted_suite_id == suite_id
        locator = json.loads(preview.target_locator_json)
        from app.services.diagnostic_scratch import require_current_preview
        from app.services.live_diagnostics import require_diagnostic_target_available

        with pytest.raises(ValueError, match="reserved by an active preview"):
            require_diagnostic_target_available(
                db,
                user_id=preview.user_id,
                provider="postgres",
                resource_identity=preview.resource_identity,
            )
        if backend == "demo" and cleanup == "automatic" and outcome == "verified":
            from datetime import timedelta

            from app.models import utcnow

            # An accepted, bound suite continues reserving its target after the
            # preview's original expiry until the suite settles.
            preview.expires_at = utcnow() - timedelta(seconds=1)
            db.commit()
            with pytest.raises(ValueError, match="reserved by an active preview"):
                require_diagnostic_target_available(
                    db,
                    user_id=preview.user_id,
                    provider="postgres",
                    resource_identity=preview.resource_identity,
                )
            relocated = settings.model_copy(
                update={
                    "database_url": f"postgresql+psycopg://app@{credentials['host']}:{credentials['port']}/{credentials['database']}"
                }
            )
            with pytest.raises(ValueError, match="application database"):
                require_current_preview(
                    db,
                    preview_id=preview.id,
                    user_id=preview.user_id,
                    settings=relocated,
                    allow_expired_linked_run=True,
                )
    relation = sql.Identifier(locator["schema"], locator["table"])
    assert process_pending_diagnostic_run_background(runtime)
    with SessionLocal() as db:
        suite = db.get(LiveDiagnosticRun, suite_id)
        assert suite is not None
        assert suite.status == "waiting_child", suite.checks_json
        child = db.scalar(select(LiveDiagnosticChild).where(LiveDiagnosticChild.run_id == suite_id))
        assert child is not None and child.pipeline_run_id
        child_id = child.pipeline_run_id
        assert (
            len(
                list(
                    db.scalars(
                        select(PipelineDefinition).where(
                            PipelineDefinition.diagnostic_suite_id == suite_id
                        )
                    )
                )
            )
            == 1
        )
        assert len(list(db.scalars(select(PipelineUpload)))) == 1
    if outcome == "tampered":
        with SessionLocal() as db:
            upload = db.scalar(select(PipelineUpload))
            assert upload is not None
            upload.content = CONTENT + b"unexpected"
            db.commit()
    if outcome == "stale":
        from datetime import timedelta

        from app.models import UserSecret, utcnow

        with SessionLocal() as db:
            secret = db.scalar(select(UserSecret).where(UserSecret.provider == "postgres"))
            assert secret is not None
            secret.updated_at = utcnow() + timedelta(seconds=1)
            db.commit()
    if outcome == "cancel":
        assert (
            client.post(
                f"/admin/diagnostics/runs/{suite_id}/cancel", data={"csrf_token": csrf}
            ).status_code
            == 303
        )
    if outcome == "occupied":
        with connect(credentials, settings) as remote:
            remote.execute(
                sql.SQL(
                    "CREATE TABLE {} (id bigint PRIMARY KEY,label text,units bigint,amount numeric(5,2),active boolean,note text)"
                ).format(relation)
            )
            remote.execute(
                sql.SQL("INSERT INTO {} VALUES (99,'untouched',1,1.00,true,NULL)").format(relation)
            )
    process_pending_pipeline_run_background(runtime)
    with SessionLocal() as db:
        run = db.get(PipelineRun, child_id)
        assert run is not None
        if outcome in {"tampered", "stale", "occupied", "cancel"}:
            assert run.status in {
                "failed",
                "failed_needs_reconciliation",
                "blocked",
                "cancelled",
            }, (run.error_code, run.status)
        else:
            assert run.status == "succeeded", (run.error_code, run.error_summary, run.status)
    if outcome in {"tampered", "stale", "occupied", "cancel"}:
        process_pending_diagnostic_run_background(runtime)
        with SessionLocal() as db:
            suite = db.get(LiveDiagnosticRun, suite_id)
            run = db.get(PipelineRun, child_id)
            assert suite is not None
            assert suite.status not in {"queued", "running", "waiting_child", "succeeded"}, (
                suite.checks_json
            )
            assert (
                run is not None
                and json.loads(run.verification_json or "{}")["diagnostic_readback_state"]
                == "not_attempted"
            )
        if outcome == "occupied":
            with connect(credentials, settings) as remote:
                assert remote.execute(
                    sql.SQL("SELECT id,label FROM {}").format(relation)
                ).fetchall() == [(99, "untouched")]
        return
    if backend == "postgres":
        with connect(credentials, settings) as remote:
            assert remote.execute(
                sql.SQL("SELECT count(*) FROM {}").format(relation)
            ).fetchone() == (6,)
            if outcome == "mismatch":
                remote.execute(
                    sql.SQL("UPDATE {} SET label='different' WHERE id=1").format(relation)
                )
            elif outcome == "extra_rows":
                remote.execute(
                    sql.SQL("INSERT INTO {} VALUES (7,'extra',1,1.00,true,NULL)").format(relation)
                )
            elif outcome == "missing_rows":
                remote.execute(sql.SQL("DELETE FROM {} WHERE id=6").format(relation))
            elif outcome == "key_mismatch":
                remote.execute(sql.SQL("UPDATE {} SET id=8 WHERE id=6").format(relation))
            elif outcome == "schema_mismatch":
                remote.execute(sql.SQL("ALTER TABLE {} ADD COLUMN extra text").format(relation))
    if outcome in {"incomplete", "cleanup_failure"}:
        from app.connectors.errors import ConnectorError, TransferErrorCode

        def denied(*args, **kwargs):
            raise ConnectorError(
                TransferErrorCode.PERMISSION_DENIED, "synthetic provider detail", sqlstate="42501"
            )

        monkeypatch.setattr(
            PostgresConnector,
            "read_smoke_fixture" if outcome == "incomplete" else "delete_diagnostic_target",
            denied,
        )
    if outcome == "inconsistent":
        with SessionLocal() as db:
            pipeline = db.get(PipelineRun, child_id)
            assert pipeline is not None
            facts = json.loads(pipeline.verification_json or "{}")
            facts.update(
                diagnostic_readback_state="verified",
                diagnostic_readback_verified=True,
                diagnostic_expected_rows=6,
                diagnostic_observed_rows=5,
                diagnostic_schema_match=True,
                diagnostic_values_match=True,
            )
            pipeline.verification_json = json.dumps(facts)
            db.commit()
    # Recover after the child committed, using the same persisted run and target.
    if backend == "postgres":
        from app.infrastructure.runtime import ExecutionRuntime

        if outcome == "byte_limit":
            settings = settings.model_copy(update={"pipeline_max_source_bytes": 220})
            from app.connectors.registry import ConnectorRegistry, load_builtin_connectors

            bounded_registry = ConnectorRegistry()
            load_builtin_connectors(demo=True, registry=bounded_registry, settings=settings)
            bounded_registry.register(lambda: PostgresConnector(settings))
            runtime = ExecutionRuntime(
                settings, runtime.sessions, bounded_registry.snapshot(settings)
            )
        else:
            runtime = ExecutionRuntime(settings, runtime.sessions, runtime.connectors)
    if outcome in {"lost_readback", "lost_cleanup"}:
        from datetime import timedelta

        from app.connectors.fake import FakePostgresConnector
        from app.models import utcnow
        from app.services.live_diagnostics import _heartbeat_diagnostic_lease

        method = "read_smoke_fixture" if outcome == "lost_readback" else "delete_diagnostic_target"
        original = getattr(FakePostgresConnector, method)

        def lose_lease(connector, *args, **kwargs):
            result = original(connector, *args, **kwargs)
            with SessionLocal() as db:
                suite = db.get(LiveDiagnosticRun, suite_id)
                assert suite is not None and suite.worker_token is not None
                token = suite.worker_token
                db.commit()
            assert _heartbeat_diagnostic_lease(
                SessionLocal, suite_id, token, status="waiting_child"
            )
            with SessionLocal() as db:
                suite = db.get(LiveDiagnosticRun, suite_id)
                assert suite is not None
                suite.worker_token = str(uuid.uuid4())
                suite.lease_expires_at = utcnow() - timedelta(seconds=1)
                db.commit()
            assert not _heartbeat_diagnostic_lease(
                SessionLocal, suite_id, token, status="waiting_child"
            )
            return result

        with monkeypatch.context() as patch:
            patch.setattr(FakePostgresConnector, method, lose_lease)
            process_pending_diagnostic_run_background(runtime)
        with SessionLocal() as db:
            suite = db.get(LiveDiagnosticRun, suite_id)
            pipeline = db.get(PipelineRun, child_id)
            resource = db.scalar(
                select(LiveDiagnosticResource).where(LiveDiagnosticResource.run_id == suite_id)
            )
            assert suite is not None and suite.status == "waiting_child"
            assert pipeline is not None and resource is not None
            facts = json.loads(pipeline.verification_json or "{}")
            if outcome == "lost_readback":
                assert "diagnostic_readback_state" not in facts
                assert resource.state == "creating"
            else:
                assert facts["diagnostic_readback_verified"] is True
                assert resource.state == "cleaning"
    process_pending_diagnostic_run_background(runtime)
    with SessionLocal() as db:
        suite = db.get(LiveDiagnosticRun, suite_id)
        assert suite is not None
        expected_status = (
            "completed_with_failures"
            if outcome
            in {
                "mismatch",
                "cleanup_failure",
                "extra_rows",
                "missing_rows",
                "key_mismatch",
                "schema_mismatch",
            }
            else "succeeded"
            if cleanup == "automatic" and outcome in {"verified", "lost_readback", "lost_cleanup"}
            else "completed_with_gaps"
        )
        assert suite.status == expected_status, suite.checks_json
        run = db.get(PipelineRun, child_id)
        assert run is not None
        facts = json.loads(run.verification_json or "{}")
        expected_readback = (
            "verified"
            if outcome in {"verified", "cleanup_failure", "lost_readback", "lost_cleanup"}
            else "incomplete"
            if outcome in {"incomplete", "byte_limit", "inconsistent"}
            else "mismatch"
        )
        assert facts["diagnostic_readback_verified"] is (expected_readback == "verified"), facts
        assert facts["diagnostic_readback_state"] == expected_readback, facts
        resource = db.scalar(
            select(LiveDiagnosticResource).where(LiveDiagnosticResource.run_id == suite_id)
        )
        assert resource is not None and resource.state == (
            "reconciliation_required"
            if outcome == "cleanup_failure"
            else "removed"
            if cleanup == "automatic"
            else "manual_cleanup"
        )
        assert len(list(db.scalars(select(PipelineRun)))) == 1
    report = client.get(f"/admin/diagnostics/runs/{suite_id}/report")
    assert report.status_code == 200
    assert f"Diagnostic readback: {expected_readback}" in report.text
    observed = (
        "unavailable"
        if outcome in {"incomplete", "extra_rows", "schema_mismatch"}
        else "5"
        if outcome in {"missing_rows", "inconsistent"}
        else "6"
    )
    assert f"expected rows: 6; observed destination rows: {observed}" in report.text
    reasons = {
        "mismatch": "readback_value_mismatch",
        "extra_rows": "readback_extra_rows",
        "missing_rows": "readback_missing_rows",
        "key_mismatch": "readback_key_mismatch",
        "schema_mismatch": "readback_schema_mismatch",
        "byte_limit": "readback_byte_limit_exceeded",
        "inconsistent": "readback_evidence_inconsistent",
    }
    if outcome in reasons:
        assert f"Readback reason: {reasons[outcome]}" in report.text
    if outcome == "extra_rows":
        assert "Row overflow: true" in report.text
    if outcome == "incomplete":
        assert "SQLSTATE: 42501" in report.text
    assert "synthetic-only" not in report.text
    from tests.test_diagnostic_reports import preview_text

    page = client.get(f"/admin/diagnostics?run_id={suite_id}")
    assert preview_text(page.text) == report.text
    assert locator["table"] not in report.text
    if backend == "demo" and cleanup == "automatic" and outcome == "verified":
        from datetime import timedelta

        from app.models import utcnow
        from app.services.live_diagnostics import (
            prune_diagnostic_history,
            require_diagnostic_target_available,
        )
        from app.services.pipeline_runs import owned_run

        with SessionLocal() as db:
            suite = db.get(LiveDiagnosticRun, suite_id)
            pipeline = db.get(PipelineRun, child_id)
            preview = db.get(LiveDiagnosticPreview, preview_id)
            assert suite is not None and pipeline is not None and preview is not None
            assert pipeline.is_diagnostic
            # Settled, terminal destinations are no longer reserved.
            require_diagnostic_target_available(
                db,
                user_id=suite.user_id,
                provider="postgres",
                resource_identity=preview.resource_identity,
            )
            suite.finished_at = utcnow() - timedelta(days=31)
            db.commit()
            assert prune_diagnostic_history(db, retention_days=30) == 1
            db.expire_all()
            assert db.get(LiveDiagnosticRun, suite_id) is None
            retained = db.get(PipelineRun, child_id)
            assert (
                retained is not None
                and retained.pipeline_definition_id is None
                and retained.is_diagnostic
            )
            owner = db.get(User, retained.user_id)
            assert owner is not None
            assert owned_run(db, user=owner, run_id=child_id).id == child_id
            owner.roles = [role for role in owner.roles if role.name != "administrator"]
            db.commit()
            with pytest.raises(LookupError):
                owned_run(db, user=owner, run_id=child_id)
    if backend == "postgres":
        from app.domain.locators import PostgresTableLocator

        connector = PostgresConnector(settings)
        actual = connector.identify_diagnostic_target(
            credentials, PostgresTableLocator.model_validate(locator)
        )
        assert (actual is None) == (cleanup == "automatic" and outcome != "cleanup_failure")
        with connect(credentials, settings) as remote:
            assert remote.execute("SELECT value FROM scratch.sibling").fetchone() == (7,)


def test_mounted_smoke_launch_requires_owner_and_csrf(
    access_app, request_settings_override, monkeypatch, make_user, tmp_path
):
    from contextlib import closing

    from fastapi.testclient import TestClient

    from tests.helpers import ADMIN_PASSWORD, USER_PASSWORD, login_csrf_from

    credentials = {
        "host": "postgres.demo.invalid",
        "port": "5432",
        "database": "smoke",
        "username": "smoke",
        "password": "synthetic-only",
        "sslmode": "require",
    }
    approval = ScratchApproval(
        approval_id="pg-smoke",
        provider="postgres",
        endpoint_fingerprint=endpoint_fingerprint("postgres", credentials),
        namespace={"schema": "staging"},
    )
    settings = get_settings().model_copy(
        update={
            "diagnostic_scratch_approvals": json.dumps([approval.model_dump(mode="json")]),
            "pipeline_spool_root": str(tmp_path),
        }
    )
    request_settings_override(settings)
    monkeypatch.setattr(access_app.state.execution, "execution_settings", settings)
    with SessionLocal() as db:
        owner = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert owner is not None
        store_user_credentials(
            db, settings, user=owner, provider="postgres", credentials=credentials
        )
    other = make_user("smoke-other@example.gov", roles=("administrator",))
    regular = make_user("smoke-regular@example.gov", roles=("user",))
    mount = "/content/data-mover"

    def login(c, email, password):
        page = c.get(f"{mount}/login")
        response = c.post(
            f"{mount}/login",
            data={
                "email": email,
                "password": password,
                "next": "/profile",
                "preauth_csrf_token": login_csrf_from(page.text),
            },
        )
        assert response.status_code == 303

    with closing(
        TestClient(access_app, root_path=mount, follow_redirects=False, client=("127.0.0.1", 50000))
    ) as mounted:
        login(mounted, ADMIN_EMAIL, ADMIN_PASSWORD)
        csrf = csrf_from(mounted.get(f"{mount}/admin/diagnostics").text)
        response = mounted.post(
            f"{mount}/admin/diagnostics/scratch/preview",
            data={
                "approval_id": approval.approval_id,
                "submission_key": str(uuid.uuid4()),
                "csrf_token": csrf,
            },
        )
        assert response.status_code == 303
        assert response.headers["location"].startswith(mount)
        preview_id = parse_qs(urlsplit(response.headers["location"]).query)["preview_id"][0]
        url = f"{mount}/admin/diagnostics/scratch/previews/{preview_id}"
        assert mounted.post(f"{url}/accept", data={"csrf_token": csrf}).status_code == 303
        page = mounted.get(response.headers["location"])
        assert f'action="{url}/run"' in page.text
        assert mounted.post(f"{url}/run", data={"csrf_token": "invalid"}).status_code in {403, 422}
        for email in (other.email, regular.email):
            with closing(
                TestClient(
                    access_app, root_path=mount, follow_redirects=False, client=("127.0.0.1", 50000)
                )
            ) as denied:
                login(denied, email, USER_PASSWORD)
                # A regular user's profile carries their valid application CSRF token.
                own_csrf = csrf_from(denied.get(f"{mount}/profile").text)
                assert denied.post(f"{url}/run", data={"csrf_token": own_csrf}).status_code in {
                    403,
                    404,
                }
        launched = mounted.post(f"{url}/run", data={"csrf_token": csrf})
        assert launched.status_code == 303 and launched.headers["location"].startswith(mount)
        assert (
            mounted.post(f"{url}/run", data={"csrf_token": csrf}).headers["location"]
            == launched.headers["location"]
        )
