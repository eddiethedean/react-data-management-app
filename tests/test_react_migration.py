"""Regression checks for the shared FastAPI surface used by the React shell."""

from __future__ import annotations

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Barrier, Event
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.config import get_settings
from app.connectors.errors import unmatched_columns_message
from app.database import SessionLocal
from app.domain.feedback import DataImpact
from app.models import PipelineDefinition, PipelineRun, PipelineUpload, User
from app.services.audit import record_event
from app.services.csv_uploads import MAX_CSV_UPLOAD_BYTES
from app.services.invitations import create_invitation
from app.services.pipeline_preflight import PipelineReadinessError
from app.services.submission_admission import set_submissions_paused
from app.worker import process_one
from tests.helpers import ADMIN_EMAIL, ADMIN_PASSWORD, USER_PASSWORD, copy_cookies

API = "/api/ui/v1"


@pytest.fixture
def api_headers(client: TestClient):
    proof = client.get(f"{API}/auth/preauth").json()["csrf_token"]
    sign_in = client.post(
        f"{API}/auth/login",
        json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD, "csrf_token": proof},
    )
    assert sign_in.status_code == 200
    return {"X-CSRF-Token": client.get(f"{API}/session").json()["csrf_token"]}


def _saved_csv_route(client: TestClient, headers: dict[str, str], table: str) -> dict:
    uploaded = client.post(
        f"{API}/uploads/csv",
        headers=headers,
        files={"file": ("sample.csv", b"id,region\n1,west\n", "text/csv")},
    )
    assert uploaded.status_code == 200, uploaded.text
    return _csv_route_from_upload(uploaded.json(), table)


def _csv_route_from_upload(data: dict, table: str) -> dict:
    return {
        "name": table,
        "source_provider": "csv",
        "source_namespace": "uploaded",
        "source_object": data["filename"],
        "source_upload_id": data["id"],
        "destination_provider": "postgres",
        "destination_namespace": "public",
        "destination_object": "__new__",
        "destination_table_new": table,
        "write_mode": "append",
    }


def _catalog_pick(client: TestClient, provider: str) -> tuple[str, dict]:
    namespaces = client.get(f"{API}/catalog/{provider}/namespaces").json()["items"]
    for namespace in namespaces:
        objects = client.get(
            f"{API}/catalog/{provider}/objects", params={"namespace": namespace["name"]}
        ).json()["items"]
        if objects:
            return namespace["name"], objects[0]
    pytest.fail(f"No demo objects for {provider}")


def test_authoring_rejects_existing_postgres_table_as_new(
    client: TestClient, api_headers, demo_connections
):
    namespace, target = _catalog_pick(client, "postgres")
    draft = _saved_csv_route(client, api_headers, "migration_scratch")
    draft.update(
        destination_namespace=namespace, destination_table_new=target["name"], write_mode="replace"
    )
    result = client.post(f"{API}/pipelines", headers=api_headers, json=draft)
    assert result.status_code == 422
    assert "already exists" in result.json()["detail"]
    assert client.get(f"{API}/pipelines").json()["items"] == []


def test_upsert_ignore_reports_committed_rows_in_run_and_history(
    client: TestClient, api_headers, demo_connections
) -> None:
    saved = client.post(
        f"{API}/pipelines",
        headers=api_headers,
        json={
            "name": "Ignore existing events",
            "source_provider": "postgres",
            "source_namespace": "public",
            "source_object": "asset_inventory",
            "destination_provider": "postgres",
            "destination_namespace": "public",
            "destination_object": "readiness_events",
            "write_mode": "upsert",
            "conflict_columns": "event_id",
            "upsert_action": "ignore",
        },
    )
    assert saved.status_code == 200, saved.text
    pipeline_id = saved.json()["pipeline"]["id"]
    started = client.post(
        f"{API}/pipelines/{pipeline_id}/runs",
        headers=api_headers,
        json={"idempotency_key": str(uuid4())},
    )
    assert started.status_code == 200, started.text
    run_id = started.json()["run"]["id"]
    with SessionLocal() as db:
        assert process_one(db, get_settings(), run_id=run_id)

    run = client.get(f"{API}/runs/{run_id}").json()["run"]
    history = client.get(f"{API}/pipelines/{pipeline_id}/runs").json()["items"]
    assert len(history) == 1 and history[0]["id"] == run_id
    for summary in (run, history[0]):
        assert summary["status"] == "succeeded"
        assert summary["source_rows"] == "3"
        assert summary["loaded_rows_measured"] is True
        assert summary["loaded_rows"] == "0"
        assert summary["verification"]["loaded_rows"] == 0
        assert summary["data_impact"] == DataImpact.UNCHANGED.value


def test_csv_start_and_retry_use_the_validated_upload_schema(
    client: TestClient, api_headers, demo_connections
):
    saved = client.post(
        f"{API}/pipelines",
        headers=api_headers,
        json=_saved_csv_route(client, api_headers, "migration_csv"),
    )
    assert saved.status_code == 200, saved.text
    pipeline = saved.json()["pipeline"]["id"]
    first_key = str(uuid4())
    started = client.post(
        f"{API}/pipelines/{pipeline}/runs", headers=api_headers, json={"idempotency_key": first_key}
    )
    assert started.status_code == 200, started.text
    first_id = started.json()["run"]["id"]
    with SessionLocal() as db:
        first = db.get(PipelineRun, first_id)
        assert first is not None
        first.status = "failed"
        first.data_impact = DataImpact.UNCHANGED.value
        first.verification_json = json.dumps({"data_impact": DataImpact.UNCHANGED.value})
        first.retryable = True
        db.commit()

    retry_key = str(uuid4())
    retried = client.post(
        f"{API}/runs/{first_id}/retry", headers=api_headers, json={"idempotency_key": retry_key}
    )
    assert retried.status_code == 200, retried.text
    assert retried.json()["run"]["parent_run_id"] == first_id
    assert retried.json()["run"]["id"] != first_id
    retry_id = retried.json()["run"]["id"]
    with SessionLocal() as db:
        assert process_one(db, get_settings(), run_id=retry_id)
    succeeded = client.get(f"{API}/runs/{retry_id}").json()["run"]
    assert succeeded["status"] == "succeeded"
    assert succeeded["loaded_rows"] == "1"
    evidence = succeeded["schema_evidence"]
    assert evidence["destination_rows_after"] == "1"
    assert evidence["destination_row_delta"] == "1"
    assert evidence["source"]["schema"]["columns"][0]["name"] == "id"
    assert {item["name"] for item in evidence["differences"]} >= {"id", "region"}
    assert datetime.fromisoformat(succeeded["finished_at"]).tzinfo == UTC
    assert datetime.fromisoformat(succeeded["events"][-1]["occurred_at"]).tzinfo == UTC
    audit = client.get(f"{API}/admin/audit", params={"event_type": "pipeline.run.completed"})
    assert audit.status_code == 200
    assert datetime.fromisoformat(audit.json()["items"][0]["occurred_at"]).tzinfo == UTC
    wrong_operation = client.post(
        f"{API}/pipelines/{pipeline}/runs", headers=api_headers, json={"idempotency_key": retry_key}
    )
    assert wrong_operation.status_code == 409


@pytest.mark.parametrize(
    ("field", "invalid_value"),
    [("checksum_sha256", "0" * 64), ("columns_json", "{")],
    ids=["changed-checksum", "invalid-profile"],
)
def test_csv_start_and_retry_reject_an_invalidated_upload(
    client: TestClient, api_headers, demo_connections, field: str, invalid_value: str
) -> None:
    draft = _saved_csv_route(client, api_headers, "migration_stale_csv")
    saved = client.post(f"{API}/pipelines", headers=api_headers, json=draft)
    assert saved.status_code == 200, saved.text
    pipeline = saved.json()["pipeline"]["id"]
    start_url = f"{API}/pipelines/{pipeline}/runs"
    started = client.post(start_url, headers=api_headers, json={"idempotency_key": str(uuid4())})
    assert started.status_code == 200, started.text
    parent_id = started.json()["run"]["id"]

    with SessionLocal() as db:
        upload = db.get(PipelineUpload, draft["source_upload_id"])
        parent = db.get(PipelineRun, parent_id)
        assert upload is not None and parent is not None
        setattr(upload, field, invalid_value)
        parent.status = "failed"
        parent.data_impact = DataImpact.UNCHANGED.value
        parent.retryable = True
        db.commit()

    for url in (start_url, f"{API}/runs/{parent_id}/retry"):
        blocked = client.post(url, headers=api_headers, json={"idempotency_key": str(uuid4())})
        assert blocked.status_code == 422, blocked.text
        assert "Upload and inspect the CSV file again." in blocked.json()["detail"]

    with SessionLocal() as db:
        assert db.scalars(select(PipelineRun.id)).all() == [parent_id]


def test_databricks_authoring_resolves_selection_and_round_trips_picker_namespace(
    client: TestClient, api_headers, demo_connections
):
    namespace, table = _catalog_pick(client, "databricks")
    source_ns, source = _catalog_pick(client, "postgres")
    draft = {
        "name": "Databricks destination",
        "source_provider": "postgres",
        "source_namespace": source_ns,
        "source_object": source["name"],
        "destination_provider": "databricks",
        "destination_namespace": namespace,
        "destination_object": table["name"],
        "destination_locator": table["locator"],
        "write_mode": "append",
    }
    saved = client.post(f"{API}/pipelines", headers=api_headers, json=draft)
    assert saved.status_code == 200, saved.text
    reopened = saved.json()["pipeline"]
    assert reopened["destination_namespace"] == namespace
    assert reopened["destination_locator"]["sensitivity_fingerprint"]
    resaved = client.post(
        f"{API}/pipelines", headers=api_headers, json={**reopened, "name": "Edited"}
    )
    assert resaved.status_code == 200, resaved.text
    assert resaved.json()["pipeline"]["id"] == reopened["id"]
    new = client.post(
        f"{API}/pipelines",
        headers=api_headers,
        json={
            **draft,
            "destination_object": "__new__",
            "destination_table_new": "migration_delta",
            "destination_locator": None,
            "write_mode": "create",
        },
    )
    assert new.status_code == 200, new.text
    assert new.json()["pipeline"]["destination_locator"]["connection_generation"]

    review = client.post(
        f"{API}/catalog/databricks/inspect", headers=api_headers, json={"locator": table["locator"]}
    )
    assert review.status_code == 200, review.text
    schema = review.json()
    custodian = client.get(f"{API}/session").json()["user"]["id"]
    from app.domain.locators import parse_locator
    from app.domain.pipelines.guardrails import databricks_guardrail_source_key

    assert schema["guardrail_source_key"] == databricks_guardrail_source_key(
        parse_locator(schema["locator"]), owner_id=custodian
    )


@pytest.mark.parametrize("role_name", ["user", "administrator"])
def test_signed_in_browser_can_accept_an_invitation_with_separate_preauth_proof(
    client: TestClient, api_headers, role_name: str
):
    settings = get_settings()
    invitee_email = f"incoming.{role_name}@example.gov"
    with SessionLocal() as db:
        admin = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert admin is not None
        _, invitation_token = create_invitation(
            db, settings, email=invitee_email, role_name=role_name, inviter=admin
        )

    proof = client.get(f"{API}/auth/preauth")
    assert proof.headers["cache-control"] == "no-store"
    assert proof.json()["csrf_token"] != api_headers["X-CSRF-Token"]
    assert client.get(f"{API}/auth/preauth").json() == proof.json()

    result = client.post(
        f"{API}/auth/invitations/accept",
        json={
            "token": invitation_token,
            "password": USER_PASSWORD,
            "password_confirm": USER_PASSWORD,
            "csrf_token": proof.json()["csrf_token"],
        },
    )
    assert result.status_code == 200, result.text
    assert client.get(f"{API}/account").json()["user"]["email"] == ADMIN_EMAIL
    with SessionLocal() as db:
        invitee = db.scalar(select(User).where(User.email == invitee_email))
        assert invitee is not None and role_name in invitee.role_names


@pytest.mark.parametrize(
    ("same_pipeline", "preflight_race"), [(True, False), (False, False), (True, True)]
)
def test_concurrent_browser_submissions_schedule_only_the_new_run(
    access_app,
    client: TestClient,
    api_headers,
    demo_connections,
    monkeypatch,
    same_pipeline,
    preflight_race,
):
    import app.api as browser_api

    pipelines = []
    for table in ("migration_first", "migration_second"):
        saved = client.post(
            f"{API}/pipelines",
            headers=api_headers,
            json=_saved_csv_route(client, api_headers, table),
        )
        assert saved.status_code == 200, saved.text
        pipelines.append(saved.json()["pipeline"]["id"])
    if same_pipeline:
        pipelines[1] = pipelines[0]

    barrier = Barrier(2)
    committed = Event()
    scheduled = []

    def ready(*_args):
        order = barrier.wait(timeout=10)
        if preflight_race and order == 1:
            assert committed.wait(timeout=10)
            raise PipelineReadinessError(
                "source_unavailable", {"Source": "Test connection changed."}
            )

    def schedule(_tasks, _settings, run_id, **_kwargs):
        scheduled.append(run_id)
        committed.set()

    monkeypatch.setattr(browser_api, "read_only_pipeline_preflight", ready)
    monkeypatch.setattr(browser_api, "schedule_pipeline_run", schedule)
    key = str(uuid4())

    def start(pipeline_id: str):
        request_client = TestClient(access_app, follow_redirects=False, client=("127.0.0.1", 50000))
        try:
            copy_cookies(client, request_client)
            return request_client.post(
                f"{API}/pipelines/{pipeline_id}/runs",
                headers=api_headers,
                json={"idempotency_key": key},
            )
        finally:
            request_client.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(start, pipelines))
    assert len(scheduled) == 1
    assert sorted(result.status_code for result in results) == [200, 200 if same_pipeline else 409]
    successes = [result.json() for result in results if result.status_code == 200]
    assert {item["run"]["id"] for item in successes} == {scheduled[0]}
    assert sorted(item["replayed"] for item in successes) == (
        [False, True] if same_pipeline else [False]
    )

    def unavailable(*_args):
        raise PipelineReadinessError("source_unavailable", {"Source": "Offline"})

    monkeypatch.setattr(browser_api, "read_only_pipeline_preflight", unavailable)
    recovered = start(successes[0]["run"]["pipeline_id"])
    assert recovered.status_code == 200
    assert recovered.json()["replayed"]
    assert scheduled == [recovered.json()["run"]["id"]]


@pytest.mark.parametrize("access_app", ["sqlite", "postgres"], indirect=True)
def test_paused_submissions_leave_react_and_safe_replays_available(
    client: TestClient, api_headers, demo_connections
):
    saved = client.post(
        f"{API}/pipelines",
        headers=api_headers,
        json=_saved_csv_route(client, api_headers, "migration_pause"),
    ).json()["pipeline"]["id"]
    run_url = f"{API}/pipelines/{saved}/runs"
    key = str(uuid4())
    run = client.post(run_url, headers=api_headers, json={"idempotency_key": key})
    assert run.status_code == 200, run.text
    diagnostic_key = str(uuid4())
    diagnostic_url = f"{API}/admin/diagnostics"
    suite = client.post(
        diagnostic_url, headers=api_headers, json={"submission_key": diagnostic_key}
    )
    assert suite.status_code == 200, suite.text
    with SessionLocal() as db:
        set_submissions_paused(db, paused=True)

    assert (
        client.post(
            run_url, headers=api_headers, json={"idempotency_key": str(uuid4())}
        ).status_code
        == 409
    )
    replay = client.post(run_url, headers=api_headers, json={"idempotency_key": key})
    assert replay.json()["replayed"]
    assert replay.json()["run"]["id"] == run.json()["run"]["id"]
    assert client.get(f"{API}/runs/{run.json()['run']['id']}").status_code == 200

    assert (
        client.post(
            diagnostic_url, headers=api_headers, json={"submission_key": str(uuid4())}
        ).status_code
        == 409
    )
    diagnostic_replay = client.post(
        diagnostic_url, headers=api_headers, json={"submission_key": diagnostic_key}
    )
    assert diagnostic_replay.json()["replayed"]
    assert diagnostic_replay.json()["run"]["id"] == suite.json()["run"]["id"]

    with SessionLocal() as db:
        set_submissions_paused(db, paused=False)
    # The first run is still queued, so a second one needs confirmation.
    resumed = client.post(
        run_url,
        headers=api_headers,
        json={"idempotency_key": str(uuid4()), "allow_concurrent": True},
    )
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["run"]["id"] != run.json()["run"]["id"]


def test_upload_part_budget_preserves_full_size_file_and_rejects_extra_parts(
    client: TestClient, api_headers
):
    header = b"value\n"
    whole, remainder = divmod(MAX_CSV_UPLOAD_BYTES - len(header), 1024)
    content = header + (b"x" * 1023 + b"\n") * whole + b"x" * remainder
    assert len(content) == MAX_CSV_UPLOAD_BYTES
    first = client.post(
        f"{API}/uploads/csv", headers=api_headers, files={"file": ("full.csv", content, "text/csv")}
    )
    assert first.status_code == 200, first.text
    too_large = client.post(
        f"{API}/uploads/csv",
        headers=api_headers,
        files={"file": ("large.csv", content + b"x", "text/csv")},
    )
    assert too_large.status_code == 413
    too_many = client.post(
        f"{API}/uploads/csv",
        headers=api_headers,
        files=[("file", ("extra.csv", b"value\nx\n", "text/csv"))]
        + [(f"field-{i}", (None, "value")) for i in range(16)],
    )
    assert too_many.status_code == 413
    result = too_many.json()
    assert result["error_code"] == "too_many_multipart_parts"
    assert result["reference_id"] == too_many.headers["x-support-reference"]
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(PipelineUpload)) == 1


def _stored_timestamp_upload(
    client: TestClient, api_headers, fraction: str, *, legacy: bool
) -> dict:
    url = f"{API}/uploads/csv"
    created = client.post(
        url,
        headers=api_headers,
        files={"file": ("times.csv", b"at\n2026-10-27T12:30:12.123456000Z\n", "text/csv")},
    )
    assert created.status_code == 200, created.text
    data = created.json()
    # Restore a previously accepted value without passing it through today's upload validation.
    timestamp = f"2026-10-27T12:30:12.{fraction}Z"
    with SessionLocal() as db:
        upload = db.get(PipelineUpload, data["id"])
        assert upload is not None
        profile = json.loads(upload.columns_json)
        if legacy:
            del profile["columns"][0]["timezone_aware"]
        profile["columns"][0]["example"] = timestamp
        upload.columns_json = json.dumps(profile)
        upload.content = f"at\n{timestamp}\n".encode()
        upload.checksum_sha256 = hashlib.sha256(upload.content).hexdigest()
        data["locator"]["checksum_sha256"] = upload.checksum_sha256
        db.commit()
    return data


@pytest.mark.parametrize(("fraction", "status"), [("123456000", 200), ("123456781", 422)])
def test_reopen_legacy_csv_checks_timestamp_precision(
    client: TestClient, api_headers, fraction: str, status: int
):
    data = _stored_timestamp_upload(client, api_headers, fraction, legacy=True)
    response = client.get(f"{API}/uploads/csv/{data['id']}")

    assert response.status_code == status, response.text
    assert fraction not in response.text
    if status == 422:
        assert "microsecond" in response.json()["detail"]
    else:
        assert response.json()["columns"][0]["timezone_aware"] is True


@pytest.mark.parametrize("legacy", [True, False], ids=["reprofile", "saved-profile"])
def test_csv_scan_reports_unsupported_timestamp_precision(client: TestClient, api_headers, legacy):
    data = _stored_timestamp_upload(client, api_headers, "123456781", legacy=legacy)
    response = client.post(
        f"{API}/catalog/csv/scan",
        headers=api_headers,
        json={"locator": data["locator"], "source_upload_id": data["id"]},
    )
    assert response.status_code == 422, response.text
    assert "microsecond" in response.json()["detail"]
    assert "123456781" not in response.text


def test_queued_legacy_csv_reports_nonretryable_precision_error(
    client: TestClient, api_headers, demo_connections
):
    data = _stored_timestamp_upload(client, api_headers, "123456781", legacy=False)
    saved = client.post(
        f"{API}/pipelines", headers=api_headers, json=_csv_route_from_upload(data, "legacy_times")
    )
    assert saved.status_code == 200, saved.text
    pipeline_id = saved.json()["pipeline"]["id"]
    queued = client.post(
        f"{API}/pipelines/{pipeline_id}/runs",
        headers=api_headers,
        json={"idempotency_key": str(uuid4())},
    )
    assert queued.status_code == 200, queued.text
    run_id = queued.json()["run"]["id"]

    # Model an already queued run whose profile predates timezone metadata.
    with SessionLocal() as db:
        upload = db.get(PipelineUpload, data["id"])
        assert upload is not None
        profile = json.loads(upload.columns_json)
        del profile["columns"][0]["timezone_aware"]
        upload.columns_json = json.dumps(profile)
        db.commit()
        assert process_one(db, get_settings(), run_id=run_id)

    run = client.get(f"{API}/runs/{run_id}").json()["run"]
    assert run["status"] == "failed"
    assert run["error_code"] == "unsupported_type"
    assert run["retryable"] is False
    assert "microsecond" in run["error_summary"]
    assert "123456781" not in run["error_summary"]
    assert run["loaded_rows"] == "0"


def test_react_shell_is_default(access_app, client: TestClient):
    assert 'id="root"' in client.get("/login").text
    assert 'id="root"' in client.get("/login?legacy=1").text
    assert client.head("/login").status_code == 200
    for path in ("/hedron-static/htmx.js", "/app-assets/hedron-desktop.css", "/assets/app.js"):
        assert client.get(path).status_code == 404
    assert client.post("/login", data={"email": "unused@example.gov"}).status_code == 404


@pytest.mark.parametrize(
    ("mount", "proxy_strips_prefix"),
    [
        ("/content/react-test", False),
        ("/s/session/p/react-test", True),
    ],
)
def test_react_shell_serves_mounted_assets(access_app, mount, proxy_strips_prefix):
    path_prefix = "" if proxy_strips_prefix else mount
    mounted = TestClient(
        access_app, root_path=mount, follow_redirects=False, client=("127.0.0.1", 50000)
    )
    try:
        page = mounted.get(f"{path_prefix}/profile")
        assert page.status_code == 200, page.text
        assert f'name="api-base" content="{mount}/api/ui/v1"' in page.text
        manifest = mounted.get(f"{path_prefix}/assets/react/react-assets.json")
        assert manifest.status_code == 200
        assets = manifest.json()["index.html"]
        script = assets["file"]
        assert f'src="{mount}/assets/react/{script}"' in page.text
        assert mounted.get(f"{path_prefix}/assets/react/{script}").status_code == 200
        for stylesheet in assets["css"]:
            assert f'href="{mount}/assets/react/{stylesheet}"' in page.text
            assert mounted.get(f"{path_prefix}/assets/react/{stylesheet}").status_code == 200
        assert mounted.get(f"{path_prefix}/api/ui/v1/session").json()["mount_path"] == mount
        assert mounted.get(f"{path_prefix}/api/ui/v1/account").status_code == 401
    finally:
        mounted.close()


@pytest.mark.parametrize(
    ("lengths", "expected"),
    [
        (["-1"], 400),
        (["invalid"], 400),
        (["2", "9"], 400),
        (["10485761"], 413),
    ],
)
def test_request_budget_rejects_invalid_or_excessive_lengths(client: TestClient, lengths, expected):
    response = client.post(
        f"{API}/auth/login",
        headers=[("content-length", length) for length in lengths],
        content=b"{}",
    )
    assert response.status_code == expected
    assert response.json()["reference_id"] == response.headers["x-support-reference"]


def test_request_budget_counts_received_bytes(client: TestClient, monkeypatch):
    monkeypatch.setattr("app.main.API_REQUEST_BODY_LIMIT", 4)
    response = client.post(
        f"{API}/auth/login",
        headers={"content-length": "4", "content-type": "application/json"},
        content=b'{"body":"above limit"}',
    )
    assert response.status_code == 413
    assert response.json()["error_code"] == "request_too_large"


def test_shell_security_headers_and_missing_asset_bundle(
    client: TestClient,
    request_settings_override,
    monkeypatch,
):
    for subdomains in (True, False):
        settings = get_settings().model_copy(
            update={"app_env": "production", "hsts_include_subdomains": subdomains}
        )
        request_settings_override(settings)
        response = client.get("/login")
        assert response.status_code == 200
        expected = "max-age=31536000"
        if subdomains:
            expected += "; includeSubDomains"
        assert response.headers["strict-transport-security"] == expected
        assert response.headers["x-frame-options"] == "DENY"
    from pathlib import Path

    exists = Path.exists

    def missing_manifest(path: Path):
        return path.name != "react-assets.json" and exists(path)

    monkeypatch.setattr(Path, "exists", missing_manifest)
    assert client.get("/login").status_code == 503
    assert client.get("/health").json()["status"] == "ok"


def test_unconfigured_provider_is_marked_and_explained(client: TestClient, api_headers):
    statuses = {
        item["provider"]: item["connection_status"]
        for item in client.get(f"{API}/providers").json()["items"]
    }
    assert statuses["csv"] == "not_required"
    assert statuses["mss"] == statuses["postgres"] == "not_configured"
    response = client.get(f"{API}/catalog/mss/namespaces")
    assert response.status_code == 409
    assert "Add its credentials in Connections" in response.json()["detail"]


def test_providers_require_sign_in(client: TestClient):
    assert client.get(f"{API}/providers").status_code == 401


def test_invalid_table_name_has_a_readable_error(client: TestClient, api_headers, demo_connections):
    statuses = {
        item["provider"]: item["connection_status"]
        for item in client.get(f"{API}/providers").json()["items"]
    }
    assert statuses["postgres"] == "connected"
    draft = _saved_csv_route(client, api_headers, "bad name!")
    response = client.post(f"{API}/pipelines", headers=api_headers, json=draft)
    assert response.status_code == 422
    assert response.json()["detail"] == (
        "PostgreSQL identifiers must be unquoted letters, numbers, or underscores."
    )


def test_provider_and_pipeline_mutations_keep_csv_owner_scoping(
    client: TestClient,
    api_headers,
    demo_connections,
):
    provider_names = {item["provider"] for item in client.get(f"{API}/providers").json()["items"]}
    assert {"csv", "postgres", "mss"}.issubset(provider_names)
    draft = _saved_csv_route(client, api_headers, "ownership_check")
    uploaded = client.get(f"{API}/uploads/csv/{draft['source_upload_id']}")
    assert uploaded.status_code == 200 and uploaded.json()["row_count"] == 1
    assert client.get(f"{API}/uploads/csv/unknown").status_code == 404
    for provider in ("postgres", "mss"):
        _, item = _catalog_pick(client, provider)
        url = f"{API}/catalog/{provider}/inspect"
        invalid = client.post(url, headers=api_headers, json={"locator": {}})
        assert invalid.status_code == 422
        inspected = client.post(url, headers=api_headers, json={"locator": item["locator"]})
        assert inspected.status_code == 200, inspected.text
        assert inspected.json()["columns"]
    saved = client.post(f"{API}/pipelines", headers=api_headers, json=draft)
    assert saved.status_code == 200, saved.text
    pipeline_id = saved.json()["pipeline"]["id"]
    url = f"{API}/pipelines/{pipeline_id}"
    assert client.delete(url).status_code == 403
    assert client.delete(url, headers=api_headers).status_code == 200
    assert client.delete(url, headers=api_headers).status_code == 404
    assert client.get(f"{url}/runs").status_code == 404
    assert (
        client.post(
            f"{url}/runs",
            headers=api_headers,
            json={"idempotency_key": str(uuid4())},
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"{API}/runs/unknown/cancel",
            headers=api_headers,
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"{API}/runs/unknown/reconcile",
            headers=api_headers,
        ).status_code
        == 404
    )


def test_diagnostics_handles_empty_history_and_unavailable_plans(client: TestClient, api_headers):
    route = f"{API}/admin/diagnostics"
    state = client.get(route)
    assert state.status_code == 200
    assert state.json()["selected_run"] is None
    for param in ("run_id", "preview_id", "matrix_plan_id"):
        assert client.get(route, params={param: "missing"}).status_code == 404
    assert (
        client.post(
            f"{route}/scratch/previews",
            headers=api_headers,
            json={"approval_id": "missing", "submission_key": str(uuid4())},
        ).status_code
        == 409
    )
    for suffix in (
        "/missing/cancel",
        "/scratch/previews/missing/accept",
        "/scratch/previews/missing/run",
        "/matrix/plans/missing/accept",
        "/matrix/plans/missing/run",
        "/resources/missing/cleanup",
    ):
        assert client.post(f"{route}{suffix}", headers=api_headers).status_code == 404


def test_response_budget_discards_an_overflow_before_sending_payload(monkeypatch):
    import asyncio

    from app.main import _run_api_with_budget

    monkeypatch.setattr("app.main.API_RESPONSE_BODY_LIMIT", 16)
    messages = []

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(message):
        messages.append(message)

    async def application(_scope, _receive, send_message):
        await send_message({"type": "http.response.start", "status": 200, "headers": []})
        await send_message({"type": "http.response.body", "body": b"x" * 32, "more_body": False})

    asyncio.run(
        _run_api_with_budget(
            {"type": "http", "method": "GET", "path": f"{API}/session", "headers": []},
            receive,
            send,
            application,
            timeout=1,
        )
    )
    assert messages[0]["status"] == 500
    payload = json.loads(messages[1]["body"])
    assert payload["error_code"] == "response_too_large"


def test_api_time_budget_cancels_the_blocked_request_and_returns_a_safe_reference():
    import asyncio

    from app.main import _run_api_with_budget

    responses = []
    cleaned_up = False

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(message):
        responses.append(message)

    async def blocked_application(_scope, _receive, _send):
        nonlocal cleaned_up
        try:
            await asyncio.Event().wait()
        finally:
            cleaned_up = True

    asyncio.run(
        _run_api_with_budget(
            {"type": "http", "method": "GET", "path": f"{API}/session", "headers": []},
            receive,
            send,
            blocked_application,
            timeout=0.01,
        )
    )
    assert cleaned_up
    assert responses[0]["status"] == 504
    body = json.loads(responses[1]["body"])
    assert body["error_code"] == "request_timeout"
    assert body["reference_id"].startswith("ref-")


@pytest.mark.parametrize("access_app", ["sqlite", "postgres"], indirect=True)
def test_deleted_pipeline_history_is_owner_scoped_and_paginated(
    client: TestClient, api_headers, demo_connections, make_user
):
    other = make_user("other@example.gov")
    pipeline = client.post(
        f"{API}/pipelines",
        headers=api_headers,
        json=_saved_csv_route(client, api_headers, "archive_check"),
    ).json()["pipeline"]
    url = f"{API}/pipelines/{pipeline['id']}"
    archive = f"{API}/history/deleted-pipelines"
    run = client.post(
        f"{url}/runs", headers=api_headers, json={"idempotency_key": str(uuid4())}
    ).json()["run"]
    assert client.get(archive).json()["total"] == 0
    assert client.delete(url, headers=api_headers).status_code == 200
    with SessionLocal() as db:
        owner = db.scalar(select(User.id).where(User.email == ADMIN_EMAIL))
        retained = PipelineRun(user_id=owner, definition_snapshot_json="{}", status="cancelled")
        db.add_all(
            [
                retained,
                PipelineRun(user_id=other.id, definition_snapshot_json="{}"),
                PipelineRun(user_id=owner, is_diagnostic=True, definition_snapshot_json="{}"),
            ]
        )
        db.flush()
        retained_id = retained.id
        db.commit()
    pages = [client.get(archive, params={"limit": 1, "page": i}).json() for i in (1, 2)]
    assert [page["page"] for page in pages] == [1, 2]
    assert all(page["total"] == page["pages"] == 2 for page in pages)
    rows = {page["items"][0]["id"]: page["items"][0] for page in pages}
    assert set(rows) == {run["id"], retained_id}
    assert rows[run["id"]]["destination_endpoint"]["object_label"] == "public.archive_check"
    assert rows[run["id"]]["pipeline_id"] is None
    assert "definition_snapshot_json" not in rows[run["id"]]


def test_unknown_page_serves_the_app_with_a_not_found_status(client: TestClient):
    page = client.get("/no/such/page", headers={"Accept": "text/html"})
    assert page.status_code == 404
    assert 'id="root"' in page.text
    assert page.headers["X-Support-Reference"].startswith("ref-")
    assert client.get("/no/such/page").json()["detail"] == "Not Found"
    missing_asset = client.get("/assets/missing.js", headers={"Accept": "text/html"})
    assert missing_asset.status_code == 404
    assert 'id="root"' not in missing_asset.text


def test_react_shell_has_an_icon_and_follows_the_computer_until_a_theme_is_saved(
    client: TestClient, api_headers
):
    # Signing in does not choose a theme.
    assert "data_mover_color_mode" not in client.cookies
    assert client.get(f"{API}/account").json()["user"]["preferred_color_mode"] == "system"
    page = client.get("/login").text
    assert 'rel="icon" type="image/svg+xml" href="/assets/brand/favicon.svg"' in page
    assert client.get("/assets/brand/favicon.svg").status_code == 200
    assert "data-theme=" not in page
    assert "(prefers-color-scheme: light)" in page

    saved = client.put(f"{API}/account/theme", headers=api_headers, json={"color_mode": "light"})
    assert saved.status_code == 200
    assert 'data-theme="light"' in client.get("/login").text


def test_pipeline_list_reports_the_newest_run_and_any_active_run(
    client: TestClient, api_headers, demo_connections
):
    saved = client.post(
        f"{API}/pipelines",
        headers=api_headers,
        json=_saved_csv_route(client, api_headers, "last_run_table"),
    )
    assert saved.status_code == 200, saved.text
    pipeline = saved.json()["pipeline"]
    assert pipeline["last_run"] is None and pipeline["has_active_run"] is False

    runs = []
    for _ in range(2):
        started = client.post(
            f"{API}/pipelines/{pipeline['id']}/runs",
            headers=api_headers,
            json={"idempotency_key": str(uuid4()), "allow_concurrent": True},
        )
        assert started.status_code == 200, started.text
        runs.append(started.json()["run"]["id"])
    with SessionLocal() as db:
        newest = db.get(PipelineRun, runs[1])
        assert newest is not None
        newest.status = "failed"
        newest.error_summary = "The destination refused the rows."
        db.commit()

    item = client.get(f"{API}/pipelines").json()["items"][0]
    assert item["last_run"]["id"] == runs[1]
    assert item["last_run"]["status"] == "failed"
    assert item["last_run"]["error_summary"] == "The destination refused the rows."
    # The older run still waits, so starting another would write the same rows again.
    assert item["has_active_run"] is True


def test_rename_changes_only_the_owners_pipeline_name(
    client: TestClient, api_headers, demo_connections, access_app
):
    saved = client.post(
        f"{API}/pipelines",
        headers=api_headers,
        json=_saved_csv_route(client, api_headers, "rename_table"),
    )
    before = saved.json()["pipeline"]
    route = f"{API}/pipelines/{before['id']}"
    assert client.patch(route, json={"name": "No proof"}).status_code == 403
    assert client.patch(route, headers=api_headers, json={"name": " a "}).status_code == 422
    missing = client.patch(
        f"{API}/pipelines/{uuid4()}", headers=api_headers, json={"name": "Missing"}
    )
    assert missing.status_code == 404

    renamed = client.patch(route, headers=api_headers, json={"name": "  Monthly   roster "})
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["pipeline"] == before | {"name": "Monthly roster"}

    with SessionLocal() as db:
        other = User(email="other@example.gov", email_original="other@example.gov")
        db.add(other)
        db.flush()
        pipeline = db.get(PipelineDefinition, before["id"])
        assert pipeline is not None
        pipeline.user_id = other.id
        db.commit()
    assert client.patch(route, headers=api_headers, json={"name": "Taken"}).status_code == 404


def test_audit_and_account_activity_leave_out_routine_events(client: TestClient, api_headers):
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert user is not None
        record_event(db, "api_token.used", actor=user, target=user)
        record_event(db, "api_token.used", actor=user, target=user, outcome="failure")
        db.commit()

    def outcomes(items: list[dict]) -> list[str]:
        return [item["outcome"] for item in items if item["event_type"] == "api_token.used"]

    def audit(**params) -> list[str]:
        return outcomes(client.get(f"{API}/admin/audit", params=params).json()["items"])

    assert audit() == ["failure"]
    assert sorted(audit(include_routine=True)) == ["failure", "success"]
    assert sorted(audit(event_type="api_token")) == ["failure", "success"]
    assert outcomes(client.get(f"{API}/account/activity").json()["items"]) == ["failure"]


def test_mismatched_transfer_names_the_columns_without_a_destination(
    client: TestClient, api_headers, demo_connections
):
    draft = _saved_csv_route(client, api_headers, "unused")
    draft.update(destination_object="asset_inventory", destination_table_new="")
    saved = client.post(f"{API}/pipelines", headers=api_headers, json=draft)
    assert saved.status_code == 200, saved.text
    started = client.post(
        f"{API}/pipelines/{saved.json()['pipeline']['id']}/runs",
        headers=api_headers,
        json={"idempotency_key": str(uuid4())},
    )
    run_id = started.json()["run"]["id"]
    with SessionLocal() as db:
        process_one(db, get_settings(), run_id=run_id)
    run = client.get(f"{API}/runs/{run_id}").json()["run"]
    assert run["status"] == "failed"
    assert run["error_summary"] == (
        "The source columns “id”, “region” are not in the destination table."
    )


def test_unmatched_columns_message_stays_short():
    assert unmatched_columns_message(["region"]) == (
        "The source column “region” is not in the destination table."
    )
    message = unmatched_columns_message([str(index) * 300 for index in range(8)])
    assert "and 3 more are not in the destination table." in message
    assert len(message) < 500


def test_second_active_transfer_needs_confirmation(
    client: TestClient, api_headers, demo_connections
):
    saved = client.post(
        f"{API}/pipelines",
        headers=api_headers,
        json=_saved_csv_route(client, api_headers, "confirm_table"),
    )
    assert saved.status_code == 200, saved.text
    pipeline_id = saved.json()["pipeline"]["id"]
    runs = f"{API}/pipelines/{pipeline_id}/runs"

    def submit(url: str, **body):
        return client.post(url, headers=api_headers, json={"idempotency_key": str(uuid4())} | body)

    first_key = str(uuid4())
    first = submit(runs, idempotency_key=first_key)
    assert first.status_code == 200, first.text
    first_id = first.json()["run"]["id"]

    refused = submit(runs)
    assert refused.status_code == 409
    assert refused.json()["code"] == "run_active"
    assert "already running" in refused.json()["detail"]
    # Sending the first submission again still returns its own run.
    again = submit(runs, idempotency_key=first_key)
    assert again.status_code == 200 and again.json()["replayed"] is True
    assert client.get(runs).json()["total"] == 1

    confirmed_key = str(uuid4())
    assert submit(runs, idempotency_key=confirmed_key).status_code == 409
    second = submit(runs, idempotency_key=confirmed_key, allow_concurrent=True)
    assert second.status_code == 200 and second.json()["replayed"] is False

    # Retrying the first run is refused while the second is still active.
    with SessionLocal() as db:
        failed = db.get(PipelineRun, first_id)
        assert failed is not None
        failed.status = "failed"
        failed.retryable = True
        failed.verification_json = '{"data_impact":"unchanged"}'
        db.commit()
    retry = f"{API}/runs/{first_id}/retry"
    assert submit(retry).json()["code"] == "run_active"
    retried = submit(retry, allow_concurrent=True)
    assert retried.status_code == 200, retried.text

    # Once nothing is active, no confirmation is needed.
    with SessionLocal() as db:
        for run in db.scalars(
            select(PipelineRun).where(PipelineRun.pipeline_definition_id == pipeline_id)
        ):
            run.status = "succeeded"
        db.commit()
    assert submit(runs).status_code == 200
