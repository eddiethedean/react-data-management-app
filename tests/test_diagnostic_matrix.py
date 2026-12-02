"""LD-6 immutable plans and guarded, typed pipeline phases."""

import json
import uuid
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.connectors.postgres import PostgresConnector, connect
from app.database import SessionLocal
from app.models import (
    AuditEvent,
    LiveDiagnosticChild,
    LiveDiagnosticMatrixPlan,
    LiveDiagnosticResource,
    LiveDiagnosticRun,
    PipelineRun,
    User,
)
from app.services.diagnostic_matrix_catalog import SCENARIOS, selected_cases
from app.services.diagnostic_scratch import MatrixApproval, ScratchApproval, endpoint_fingerprint
from app.services.pipeline_tasks import (
    process_pending_diagnostic_run_background,
    process_pending_pipeline_run_background,
)
from app.services.secrets import store_user_credentials
from tests.helpers import ADMIN_EMAIL, csrf_from, web_login
from tests.test_diagnostic_scratch import tls_postgres_credentials  # noqa: F401


def test_matrix_catalog():
    assert len(SCENARIOS) == 55
    assert len({(case.source, case.destination) for case in SCENARIOS.values()}) == 20
    assert len(selected_cases("fanout")) == 4
    assert len(selected_cases("remote", "postgres")) == 4
    assert len(selected_cases("full")) == 55
    assert SCENARIOS["matrix.csv.postgres.upsert-ignore"].expected()[0][1] == "seed-one"
    with pytest.raises(ValueError):
        selected_cases("fanout", subset=("matrix.csv.postgres.append",))


@pytest.mark.parametrize("backend", ["demo", pytest.param("postgres", marks=pytest.mark.postgres)])
def test_postgres_matrix_all_policies(
    client, access_app, request_settings_override, monkeypatch, tmp_path, backend, request
):
    credentials = {
        "host": "warehouse.example.invalid",
        "port": "5432",
        "database": "demo",
        "username": "matrix",
        "password": "synthetic-only",
        "sslmode": "require",
    }
    schema = "public"
    if backend == "postgres":
        credentials = request.getfixturevalue("tls_postgres_credentials")
        schema = "scratch"
    approval = ScratchApproval(
        approval_id="pg-matrix",
        provider="postgres",
        endpoint_fingerprint=endpoint_fingerprint("postgres", credentials),
        namespace={"schema": schema},
        cleanup="automatic",
        write_modes=["create", "append", "upsert", "replace"],
        matrix=MatrixApproval(allow_recreate=True),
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
    with SessionLocal() as db:
        owner = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert owner is not None
        store_user_credentials(
            db, settings, user=owner, provider="postgres", credentials=credentials
        )
    web_login(client)
    page = client.get("/admin/diagnostics")
    assert page.status_code == 200
    assert "Route and write mode diagnostics" in page.text
    csrf = csrf_from(page.text)
    selected = [
        case.key
        for case in SCENARIOS.values()
        if case.source == "csv" and case.destination == "postgres"
    ]
    response = client.post(
        "/admin/diagnostics/matrix/preview",
        data={
            "submission_key": str(uuid.uuid4()),
            "selection": "full",
            "case_ids": selected,
            "csrf_token": csrf,
        },
    )
    assert response.status_code == 303, response.text
    plan_id = parse_qs(urlsplit(response.headers["location"]).query)["matrix_plan_id"][0]
    plan_url = f"/admin/diagnostics/matrix/plans/{plan_id}"
    preview_page = client.get(response.headers["location"])
    assert "6 bound" in preview_page.text
    assert client.post(plan_url + "/run", data={"csrf_token": csrf}).status_code == 409
    assert client.post(plan_url + "/accept", data={"csrf_token": csrf}).status_code == 303
    launched = client.post(plan_url + "/run", data={"csrf_token": csrf})
    assert launched.status_code == 303, launched.text
    suite_id = parse_qs(urlsplit(launched.headers["location"]).query)["run_id"][0]
    assert (
        client.post(plan_url + "/run", data={"csrf_token": csrf}).headers["location"]
        == launched.headers["location"]
    )
    for _ in range(30):
        process_pending_diagnostic_run_background(runtime)
        process_pending_pipeline_run_background(runtime)
        with SessionLocal() as db:
            suite = db.get(LiveDiagnosticRun, suite_id)
            assert suite
            if suite.status not in {"queued", "running", "waiting_child"}:
                break
    with SessionLocal() as db:
        suite = db.get(LiveDiagnosticRun, suite_id)
        assert suite is not None
        checks = json.loads(suite.checks_json)
        failures = [
            item
            for item in checks
            if item["key"] in selected or item["key"].removesuffix(".seed") in selected
        ]
        assert suite.status == "succeeded", (suite.status, failures)
        assert len(failures) == 11
        assert all(item["status"] == "succeeded" for item in failures)
        children = list(
            db.scalars(select(LiveDiagnosticChild).where(LiveDiagnosticChild.run_id == suite_id))
        )
        assert len(children) == 11
        for child in children:
            run = db.get(PipelineRun, child.pipeline_run_id)
            assert (
                run
                and json.loads(run.verification_json or "{}")["diagnostic_readback_verified"]
                is True
            )
        resources = list(
            db.scalars(
                select(LiveDiagnosticResource).where(LiveDiagnosticResource.run_id == suite_id)
            )
        )
        assert len(resources) == 6
        assert all(item.state == "removed" for item in resources)
        plan = db.get(LiveDiagnosticMatrixPlan, plan_id)
        assert plan is not None and plan.accepted_suite_id == suite_id
    report = client.get(f"/admin/diagnostics/runs/{suite_id}/report")
    assert report.status_code == 200
    assert "route-matrix-v1" in report.text
    assert "matrix.csv.postgres.upsert-ignore" in report.text
    assert "Diagnostic readback: verified" in report.text
    assert "dm_diag_" not in report.text


@pytest.fixture()
def matrix_environment(access_app, request_settings_override, monkeypatch, tmp_path):
    """One isolated demo registry with canonical approved source and sibling fixtures."""
    import polars as pl

    from app.connectors.base import TransferBatch
    from app.connectors.fake import DEMO_DATASET, DEMO_DEST_DATASET
    from app.connectors.registry import (
        ConnectorRegistry,
        destination_writer_for,
        load_builtin_connectors,
    )
    from app.domain.catalogs import ColumnSchema, ObjectSchema
    from app.domain.locators import (
        DatabricksCreatePolicy,
        DatabricksTableLocator,
        FoundryReplaceFilePolicy,
        FoundryUploadLocator,
        PostgresReplacePolicy,
        PostgresTableLocator,
        databricks_workspace_id,
    )
    from app.services.diagnostic_smoke_fixture import COLUMNS, EXPECTED
    from app.services.secrets import decrypt_user_credentials_for_run

    workspace = "https://databricks.demo.invalid"
    workspace_id = databricks_workspace_id(workspace)
    creds = {
        "postgres": {
            "host": "warehouse.example.invalid",
            "port": "5432",
            "database": "demo",
            "username": "matrix",
            "password": "synthetic-only",
            "sslmode": "require",
        },
        "mss": {
            "endpoint": "https://mss.example.invalid",
            "token": "synthetic-token",
            "dataset_rid": DEMO_DATASET,
            "branch": "master",
        },
        "mcscop": {
            "endpoint": "https://mcscop.example.invalid",
            "token": "synthetic-token",
            "dataset_rid": DEMO_DEST_DATASET,
            "branch": "master",
        },
        "databricks": {
            "workspace_url": workspace,
            "token": "synthetic-token",
            "compute_kind": "warehouse",
            "compute_id": "warehouse-1",
            "http_path": "sql/1.0/warehouses/warehouse-1",
        },
    }
    sources = {
        "postgres": {"kind": "postgres_table", "schema": "public", "table": "matrix_source"},
        "mss": {
            "kind": "foundry_dataset_files",
            "dataset_rid": DEMO_DATASET,
            "branch": "master",
            "file_paths": ["matrix-source.parquet"],
        },
        "mcscop": {
            "kind": "foundry_dataset_files",
            "dataset_rid": DEMO_DEST_DATASET,
            "branch": "master",
            "file_paths": ["matrix-source.parquet"],
        },
        "databricks": {
            "kind": "databricks_table",
            "workspace_id": workspace_id,
            "catalog": "demo",
            "schema": "analytics",
            "table": "matrix_source",
        },
    }
    namespaces = {
        "postgres": {"schema": "public"},
        "mss": {"dataset_rid": DEMO_DATASET, "branch": "master"},
        "mcscop": {"dataset_rid": DEMO_DEST_DATASET, "branch": "master"},
        "databricks": {
            "workspace_id": workspace_id,
            "catalog": "demo",
            "schema": "analytics",
            "compute_kind": "warehouse",
            "compute_id": "warehouse-1",
        },
    }
    approvals = [
        ScratchApproval(
            approval_id=f"matrix-{provider}",
            provider=provider,  # pyright: ignore[reportArgumentType]
            endpoint_fingerprint=endpoint_fingerprint(provider, bundle),
            namespace=namespaces[provider],
            source_selectors=[sources[provider]],
            cleanup="automatic" if provider == "postgres" else "manual",
            write_modes=["create", "append", "upsert", "replace"]
            if provider == "postgres"
            else ["create", "append", "replace"]
            if provider == "databricks"
            else ["create", "replace"],
            matrix=MatrixApproval(
                source_fixture=sources[provider],
                allow_recreate=provider == "postgres",
                sibling={**sources[provider], "file_paths": ["matrix-sibling.parquet"]}
                if provider in {"mss", "mcscop"}
                else None,
                parent_folder="ri.compass.main.folder.matrix-test"
                if provider in {"mss", "mcscop"}
                else "",
                staging_schema="demo.staging" if provider == "databricks" else "",
            ),
        ).model_dump(mode="json")
        for provider, bundle in creds.items()
    ]
    settings = get_settings().model_copy(
        update={
            "diagnostic_scratch_approvals": json.dumps(approvals),
            "pipeline_spool_root": str(tmp_path / "spool"),
            "pipeline_enable_databricks": True,
            "pipeline_enable_databricks_writer": True,
            "pipeline_databricks_metadata_visibility_verified": True,
            "pipeline_databricks_startup_contract_verified": True,
            "pipeline_databricks_writer_live_acceptance_verified": True,
            "pipeline_databricks_staging_schema": "demo.staging",
            "pipeline_enable_mss_writer": True,
            "pipeline_enable_mcscop_writer": True,
        }
    )
    (tmp_path / "spool").mkdir()
    request_settings_override(settings)
    runtime = access_app.state.execution
    monkeypatch.setattr(runtime, "execution_settings", settings)
    registry = load_builtin_connectors(demo=True, registry=ConnectorRegistry(), settings=settings)
    monkeypatch.setattr(runtime, "connectors", registry.snapshot(settings))
    with SessionLocal() as db:
        owner = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert owner is not None
        for provider, bundle in creds.items():
            store_user_credentials(db, settings, user=owner, provider=provider, credentials=bundle)
        resolved = {
            provider: decrypt_user_credentials_for_run(db, settings, user=owner, provider=provider)
            for provider in creds
        }
    frame = pl.DataFrame(
        EXPECTED,
        schema=dict(
            zip(
                COLUMNS,
                [pl.Int64, pl.String, pl.Int64, pl.Decimal(5, 2), pl.Boolean, pl.String],
                strict=True,
            )
        ),
        orient="row",
    )
    columns = tuple(
        ColumnSchema(name, str(dtype), nullable=name != "id")
        for name, dtype in frame.schema.items()
    )
    with runtime.context():
        for provider, source in sources.items():
            writer = destination_writer_for(provider)
            if provider == "postgres":
                targets = [PostgresTableLocator.model_validate(source)]
                policy = PostgresReplacePolicy(primary_key_columns=["id"])
            elif provider == "databricks":
                targets = [
                    DatabricksTableLocator.model_validate(
                        {
                            **source,
                            "connection_generation": resolved[provider]["connection_generation"],
                        }
                    )
                ]
                policy = DatabricksCreatePolicy()
            else:
                targets = [
                    FoundryUploadLocator(
                        dataset_rid=namespaces[provider]["dataset_rid"],
                        branch="master",
                        file_name=name,
                    )
                    for name in ("matrix-source.parquet", "matrix-sibling.parquet")
                ]
                policy = FoundryReplaceFilePolicy()
            for locator in targets:
                session = writer.prepare_destination(
                    resolved[provider],
                    locator,
                    ObjectSchema(locator=locator, columns=columns),
                    policy,
                    run_id=str(uuid.uuid4()),
                )
                writer.write_batch(
                    session, TransferBatch(frame, frame.height, int(frame.estimated_size()), 1)
                )
                writer.finalize(session)
    return runtime, settings, creds, sources, namespaces


def test_full_demo_matrix_all_routes_and_optional_provision(client, matrix_environment):
    from app.models import FoundryDataset

    runtime, _, _, _, _ = matrix_environment
    web_login(client)
    csrf = csrf_from(client.get("/admin/diagnostics").text)
    response = client.post(
        "/admin/diagnostics/matrix/preview",
        data={
            "selection": "full",
            "submission_key": str(uuid.uuid4()),
            "csrf_token": csrf,
            "provision": ["mss", "mcscop"],
        },
    )
    assert response.status_code == 303, response.text
    plan_id = parse_qs(urlsplit(response.headers["location"]).query)["matrix_plan_id"][0]
    with SessionLocal() as db:
        plan = db.get(LiveDiagnosticMatrixPlan, plan_id)
        assert plan is not None
        manifest = json.loads(plan.plan_json)
        blocked = [
            item
            for item in manifest["cases"] + manifest["provision"]
            if item["status"] != "pending"
        ]
        assert not blocked, blocked
    page = client.get(response.headers["location"])
    assert page.status_code == 200
    assert "55 bound · 0 unavailable · 0 not selected" in page.text
    assert "Generated dataset:" in page.text
    assert "Source fixture:" in page.text and "matrix-source.parquet" in page.text
    assert "demo.analytics.matrix_source" in page.text
    url = f"/admin/diagnostics/matrix/plans/{plan_id}"
    assert client.post(url + "/accept", data={"csrf_token": csrf}).status_code == 303
    launch = client.post(url + "/run", data={"csrf_token": csrf})
    assert launch.status_code == 303
    suite_id = parse_qs(urlsplit(launch.headers["location"]).query)["run_id"][0]
    for _ in range(120):
        process_pending_diagnostic_run_background(runtime)
        process_pending_pipeline_run_background(runtime)
        with SessionLocal() as db:
            run = db.get(LiveDiagnosticRun, suite_id)
            assert run is not None
            if run.status not in {"queued", "running", "waiting_child"}:
                break
    with SessionLocal() as db:
        run = db.get(LiveDiagnosticRun, suite_id)
        assert run is not None
        unexpected = [
            item
            for item in json.loads(run.checks_json)
            if item["status"] not in {"passed", "succeeded"}
        ]
        assert run.status == "succeeded", (run.status, unexpected)
        count = db.query(LiveDiagnosticResource).filter_by(run_id=suite_id).count()
        assert count == 57
        assert db.query(FoundryDataset).count() == 0
    page = client.get(launch.headers["location"])
    assert page.status_code == 200
    assert "Route coverage: 55 verified / 55 selected" in page.text
    assert "Dataset:" in page.text and "manual cleanup" in page.text
    report = client.get(f"/admin/diagnostics/runs/{suite_id}/report")
    assert report.status_code == 200
    assert "Fixture: ld3-synthetic-v1" in report.text
    assert "Route cases: 55 selected; 55 verified; 0 outside selection" in report.text
    assert "Sibling unchanged: true" in report.text
    assert "Staging cleanup: confirmed" in report.text
    assert "Parent receipt: confirmed" in report.text
    assert "dm_diag_" not in report.text


def _preview_plan(
    client, *, selection="full", case_ids=None, reference="", startup=False, provision=None
):
    page = client.get("/admin/diagnostics")
    if page.status_code != 200:
        web_login(client)
        page = client.get("/admin/diagnostics")
    csrf = csrf_from(page.text)
    response = client.post(
        "/admin/diagnostics/matrix/preview",
        data={
            "selection": selection,
            "reference": reference,
            "case_ids": case_ids or [],
            "startup": str(startup).lower(),
            "provision": provision or [],
            "submission_key": str(uuid.uuid4()),
            "csrf_token": csrf,
        },
    )
    assert response.status_code == 303, response.text
    plan_id = parse_qs(urlsplit(response.headers["location"]).query)["matrix_plan_id"][0]
    return csrf, plan_id, f"/admin/diagnostics/matrix/plans/{plan_id}"


def _launch(client, csrf, url):
    assert client.post(url + "/accept", data={"csrf_token": csrf}).status_code == 303
    response = client.post(url + "/run", data={"csrf_token": csrf})
    assert response.status_code == 303, response.text
    return parse_qs(urlsplit(response.headers["location"]).query)["run_id"][0]


def _complete(runtime, suite_id):
    for _ in range(12):
        process_pending_diagnostic_run_background(runtime)
        process_pending_pipeline_run_background(runtime)
        with SessionLocal() as db:
            run = db.get(LiveDiagnosticRun, suite_id)
            assert run is not None
            if run.status not in {"queued", "running", "waiting_child"}:
                return {item["key"]: item for item in json.loads(run.checks_json)}
    pytest.fail("The matrix suite did not settle.")


def test_matrix_source_only_and_independent_revision(
    client, matrix_environment, request_settings_override, monkeypatch
):
    runtime, settings, creds, _, _ = matrix_environment
    approvals = json.loads(settings.diagnostic_scratch_approvals)
    source = next(item for item in approvals if item["provider"] == "mss")
    source["write_modes"] = []
    source["matrix"]["source_only"] = True
    source["matrix"]["sibling"] = None
    source["matrix"]["parent_folder"] = ""
    settings = settings.model_copy(
        update={
            "diagnostic_scratch_approvals": json.dumps(approvals),
            "pipeline_enable_mss_writer": False,
        }
    )
    request_settings_override(settings)
    monkeypatch.setattr(runtime, "execution_settings", settings)
    key = "matrix.mss.postgres.create"
    csrf, plan_id, url = _preview_plan(
        client, selection="remote", reference="postgres", case_ids=[key]
    )
    assert client.post(url + "/accept", data={"csrf_token": csrf}).status_code == 303
    with SessionLocal() as db:
        owner = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert owner is not None
        store_user_credentials(
            db,
            settings,
            user=owner,
            provider="mss",
            credentials={**creds["mss"], "token": "new-synthetic-token"},
        )
    assert client.post(url + "/run", data={"csrf_token": csrf}).status_code == 409
    with SessionLocal() as db:
        plan = db.get(LiveDiagnosticMatrixPlan, plan_id)
        assert plan is not None and plan.accepted_suite_id is None
    csrf, _, url = _preview_plan(client, selection="remote", reference="postgres", case_ids=[key])
    suite_id = _launch(client, csrf, url)
    checks = _complete(runtime, suite_id)
    assert checks[key]["code"] == "matrix_transfer_verified"


def test_matrix_actual_source_drift_blocks_only_affected_case(client, matrix_environment):
    import polars as pl

    from app.connectors.base import TransferBatch
    from app.connectors.registry import destination_writer_for
    from app.domain.catalogs import ColumnSchema, ObjectSchema
    from app.domain.locators import FoundryReplaceFilePolicy, FoundryUploadLocator
    from app.services.diagnostic_smoke_fixture import COLUMNS, EXPECTED

    runtime, _, creds, sources, _ = matrix_environment
    drift_key = "matrix.mss.postgres.create"
    other_key = "matrix.mcscop.postgres.create"
    csrf, _, url = _preview_plan(
        client, selection="remote", reference="postgres", case_ids=[drift_key, other_key]
    )
    suite_id = _launch(client, csrf, url)
    # Preview and normal read-only preflight succeeded; alter only the
    # isolated synthetic source before the ordinary worker scans it.
    assert process_pending_diagnostic_run_background(runtime)
    with runtime.context():
        writer = destination_writer_for("mss")
        target = FoundryUploadLocator(
            dataset_rid=sources["mss"]["dataset_rid"],
            branch="master",
            file_name="matrix-source.parquet",
        )
        changed = list(EXPECTED)
        changed[0] = (1, "changed synthetic fixture", 10, EXPECTED[0][3], True, "sample")
        frame = pl.DataFrame(
            changed,
            schema=dict(
                zip(
                    COLUMNS,
                    [pl.Int64, pl.String, pl.Int64, pl.Decimal(5, 2), pl.Boolean, pl.String],
                    strict=True,
                )
            ),
            orient="row",
        )
        schema = ObjectSchema(
            locator=target,
            columns=tuple(ColumnSchema(name, str(dtype)) for name, dtype in frame.schema.items()),
        )
        session = writer.prepare_destination(
            creds["mss"], target, schema, FoundryReplaceFilePolicy(), run_id=str(uuid.uuid4())
        )
        writer.write_batch(
            session, TransferBatch(frame, frame.height, int(frame.estimated_size()), 1)
        )
        writer.finalize(session)
    checks = _complete(runtime, suite_id)
    assert checks[drift_key]["status"] == "failed"
    assert checks[other_key]["code"] == "matrix_transfer_verified"
    with SessionLocal() as db:
        resource = db.scalar(
            select(LiveDiagnosticResource).where(
                LiveDiagnosticResource.run_id == suite_id,
                LiveDiagnosticResource.check_key == drift_key,
            )
        )
        assert (
            resource is not None and resource.remote_identity is None and resource.state == "failed"
        )


@pytest.mark.parametrize("consent", [False, True])
def test_matrix_waits_for_approved_databricks_compute_and_sql(
    client, matrix_environment, monkeypatch, consent
):
    from dataclasses import replace

    from app.connectors.errors import ConnectorError, TransferErrorCode
    from app.connectors.fake_databricks import FakeDatabricksConnector
    from app.models import DatabricksComputeAttempt
    from app.services import live_diagnostics

    runtime, settings, creds, _, _ = matrix_environment
    with SessionLocal() as db:
        owner = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert owner is not None
        store_user_credentials(
            db,
            settings,
            user=owner,
            provider="databricks",
            credentials={**creds["databricks"], "startup_policy": "allow_start"},
        )
    starts = []
    state = ["STOPPED"]
    warming = [True]
    original_health = FakeDatabricksConnector.test_connection
    original_namespaces = FakeDatabricksConnector.list_namespaces

    def test_health(self, bundle):
        return replace(original_health(self, bundle), runtime_status=state[0])

    def start(self, bundle):
        starts.append(bundle["compute_id"])
        state[0] = "STARTING"
        return {
            "state": "STARTING",
            "outcome": "start_requested",
            "kind": bundle["compute_kind"],
            "compute_id": bundle["compute_id"],
        }

    def status(self, bundle):
        if state[0] == "STARTING":
            state[0] = "RUNNING"
        return {
            "state": state[0],
            "kind": bundle["compute_kind"],
            "compute_id": bundle["compute_id"],
        }

    def namespaces(self, bundle):
        if state[0] != "RUNNING":
            raise ConnectorError(TransferErrorCode.COMPUTE_NOT_READY, "Stopped")
        if warming[0]:
            warming[0] = False
            raise ConnectorError(TransferErrorCode.COMPUTE_NOT_READY, "SQL warming", retryable=True)
        return original_namespaces(self, bundle)

    monkeypatch.setattr(FakeDatabricksConnector, "test_connection", test_health)
    monkeypatch.setattr(FakeDatabricksConnector, "start_compute", start)
    monkeypatch.setattr(FakeDatabricksConnector, "compute_status", status)
    monkeypatch.setattr(FakeDatabricksConnector, "list_namespaces", namespaces)
    monkeypatch.setattr(live_diagnostics, "_diagnostic_wait", lambda _: None)
    key = "matrix.csv.databricks.create"
    csrf, _, url = _preview_plan(client, case_ids=[key], startup=consent)
    assert starts == []
    suite_id = _launch(client, csrf, url)
    checks = _complete(runtime, suite_id)
    if consent:
        assert len(starts) == 1
        assert checks["databricks.compute"]["status"] == "passed"
        assert checks["databricks.catalog"]["status"] == "passed"
        assert checks[key]["code"] == "matrix_transfer_verified"
    else:
        assert starts == []
        assert checks["databricks.compute"]["code"] == "compute_start_not_authorized"
        assert checks[key]["status"] == "blocked"
    with SessionLocal() as db:
        count = db.query(DatabricksComputeAttempt).count()
        assert count == int(consent)


def test_matrix_uncertain_dataset_provision_never_replays(client, matrix_environment, monkeypatch):
    from app.connectors.errors import ConnectorError, TransferErrorCode
    from app.connectors.fake import FakeFoundryConnector

    runtime, _, _, _, _ = matrix_environment
    calls = []

    def create(self, credentials, *, parent_folder_rid, name):
        calls.append((parent_folder_rid, name))
        raise ConnectorError(TransferErrorCode.PUBLISH_UNCERTAIN, "Unconfirmed synthetic creation")

    monkeypatch.setattr(FakeFoundryConnector, "create_matrix_dataset", create)
    csrf, _, url = _preview_plan(
        client, case_ids=["matrix.csv.postgres.create"], provision=["mss", "mcscop"]
    )
    suite_id = _launch(client, csrf, url)
    checks = _complete(runtime, suite_id)
    assert len(calls) == 1
    assert checks["matrix.provision.mss"]["code"] == "matrix_provision_uncertain"
    assert checks["matrix.provision.mcscop"]["status"] == "blocked"
    assert client.post(url + "/run", data={"csrf_token": csrf}).status_code == 303
    process_pending_diagnostic_run_background(runtime)
    assert len(calls) == 1
    with SessionLocal() as db:
        resource = db.scalar(
            select(LiveDiagnosticResource).where(
                LiveDiagnosticResource.run_id == suite_id,
                LiveDiagnosticResource.resource_kind == "foundry_dataset",
            )
        )
        assert resource is not None and resource.state == "reconciliation_required"


def test_mounted_matrix_plan_is_owner_scoped_and_requires_csrf(
    access_app, matrix_environment, make_user
):
    from contextlib import closing

    from fastapi.testclient import TestClient

    from tests.helpers import ADMIN_PASSWORD, USER_PASSWORD, login_csrf_from

    runtime, _, _, _, _ = matrix_environment
    other = make_user("matrix-other@example.gov", roles=("administrator",))
    regular = make_user("matrix-regular@example.gov", roles=("user",))
    mount = "/content/data-mover"

    def login(client, email, password):
        page = client.get(f"{mount}/login")
        response = client.post(
            f"{mount}/login",
            data={
                "email": email,
                "password": password,
                "next": "/profile",
                "preauth_csrf_token": login_csrf_from(page.text),
            },
        )
        assert response.status_code == 303

    def mounted():
        return TestClient(
            access_app, root_path=mount, follow_redirects=False, client=("127.0.0.1", 50001)
        )

    with closing(mounted()) as owner:
        login(owner, ADMIN_EMAIL, ADMIN_PASSWORD)
        csrf = csrf_from(owner.get(f"{mount}/admin/diagnostics").text)
        response = owner.post(
            f"{mount}/admin/diagnostics/matrix/preview",
            data={
                "selection": "full",
                "case_ids": ["matrix.csv.postgres.create"],
                "submission_key": str(uuid.uuid4()),
                "csrf_token": csrf,
            },
        )
        assert response.status_code == 303 and response.headers["location"].startswith(mount)
        plan_id = parse_qs(urlsplit(response.headers["location"]).query)["matrix_plan_id"][0]
        url = f"{mount}/admin/diagnostics/matrix/plans/{plan_id}"
        assert owner.post(url + "/accept", data={"csrf_token": "bad"}).status_code in {403, 422}
        assert owner.post(url + "/accept", data={"csrf_token": csrf}).status_code == 303
        assert f'action="{url}/run"' in owner.get(response.headers["location"]).text
        for user in (other, regular):
            with closing(mounted()) as denied:
                login(denied, user.email, USER_PASSWORD)
                own_csrf = csrf_from(denied.get(f"{mount}/profile").text)
                assert denied.get(response.headers["location"]).status_code in {403, 404}
                assert denied.post(url + "/run", data={"csrf_token": own_csrf}).status_code in {
                    403,
                    404,
                }
        launched = owner.post(url + "/run", data={"csrf_token": csrf})
        assert launched.status_code == 303 and launched.headers["location"].startswith(mount)
        suite_id = parse_qs(urlsplit(launched.headers["location"]).query)["run_id"][0]
        assert owner.get(f"{mount}/admin/diagnostics/runs/{suite_id}/report").status_code == 409
        _complete(runtime, suite_id)
        assert owner.get(f"{mount}/admin/diagnostics/runs/{suite_id}/report").status_code == 200
        with closing(mounted()) as denied:
            login(denied, other.email, USER_PASSWORD)
            assert (
                denied.get(f"{mount}/admin/diagnostics/runs/{suite_id}/report").status_code == 404
            )


def test_remote_fixture_artifacts_match_catalog() -> None:
    from pathlib import Path

    import polars as pl

    from app.services.diagnostic_matrix_catalog import rows_match
    from app.services.diagnostic_smoke_fixture import CONTENT, EXPECTED

    fixture = Path(__file__).resolve().parents[1] / "artifacts" / "diagnostics"
    assert (fixture / "ld6-synthetic-v1.csv").read_bytes() == CONTENT
    assert rows_match(pl.read_parquet(fixture / "ld6-synthetic-v1.parquet").rows(), EXPECTED)


def test_matrix_selection_validation_and_expired_preview(client, matrix_environment):
    from datetime import timedelta

    from app.models import utcnow

    csrf, plan_id, url = _preview_plan(
        client,
        selection="remote",
        reference="databricks",
        case_ids=["matrix.mss.databricks.create"],
    )
    page = client.get(f"/admin/diagnostics?matrix_plan_id={plan_id}")
    assert page.status_code == 200
    assert "Remote source verification" in page.text
    assert "matrix-source.parquet" in page.text
    invalid = client.post(
        "/admin/diagnostics/matrix/preview",
        data={
            "submission_key": str(uuid.uuid4()),
            "selection": "fanout",
            "case_ids": ["matrix.csv.postgres.append", "matrix.csv.postgres.create"],
            "startup": "true",
            "provision": ["mss"],
            "csrf_token": csrf,
        },
    )
    assert invalid.status_code == 303
    ref = invalid.headers["X-Support-Reference"]
    correction = client.get(invalid.headers["location"])
    assert correction.status_code == 200
    assert "Some selected cases are not available for this coverage option." in correction.text
    assert ref in correction.text
    assert 'id="diagnostic-matrix-setup"' in correction.text
    assert 'id="side-nav"' in correction.text
    assert "/admin/diagnostics?matrix_draft=" in invalid.headers["location"]
    from html.parser import HTMLParser

    class CheckedInputs(HTMLParser):
        checked: set[tuple[str | None, str | None]] = set()

        def handle_starttag(self, tag, attrs):
            data = dict(attrs)
            if tag == "input" and "checked" in data:
                self.checked.add((data.get("name"), data.get("value")))

    parsed = CheckedInputs()
    parsed.feed(correction.text)
    assert ("case_ids", "matrix.csv.postgres.create") in parsed.checked
    assert ("case_ids", "matrix.csv.postgres.append") not in parsed.checked
    assert ("startup", "true") in parsed.checked
    assert ("provision", "mss") in parsed.checked
    with SessionLocal() as db:
        event = db.scalar(
            select(AuditEvent).where(
                AuditEvent.event_type == "error.diagnostic.matrix.preview_rejected"
            )
        )
        assert event is not None
        detail = json.loads(event.detail)
        assert detail["error_code"] == "matrix_subset_invalid"
        assert detail["reference_id"] == ref
        assert detail["exception_type"] == "ValueError"
        plan = db.get(LiveDiagnosticMatrixPlan, plan_id)
        assert plan is not None
        plan.expires_at = utcnow() - timedelta(minutes=1)
        db.commit()
    expired = client.get(f"/admin/diagnostics?matrix_plan_id={plan_id}")
    assert "This plan has expired" in expired.text
    assert client.post(url + "/accept", data={"csrf_token": csrf}).status_code == 409
    assert client.get("/admin/diagnostics?matrix_plan_id=unknown").status_code == 404


def test_matrix_cancellation_between_seed_and_operation_preserves_hold(client, matrix_environment):
    runtime, _, _, _, _ = matrix_environment
    key = "matrix.csv.postgres.append"
    csrf, _, url = _preview_plan(client, case_ids=[key])
    suite_id = _launch(client, csrf, url)
    assert process_pending_diagnostic_run_background(runtime)
    assert process_pending_pipeline_run_background(runtime)
    # Settle just the seed before requesting cancellation of remaining work.
    with runtime.context(), SessionLocal() as db:
        from app.services.live_diagnostics import reconcile_diagnostic_children

        assert reconcile_diagnostic_children(db, runtime.execution_settings)
        seed = db.scalar(
            select(LiveDiagnosticResource).where(
                LiveDiagnosticResource.run_id == suite_id, LiveDiagnosticResource.check_key == key
            )
        )
        assert seed is not None and seed.state == "created" and seed.remote_identity
        resource_id = seed.id
    response = client.post(f"/admin/diagnostics/runs/{suite_id}/cancel", data={"csrf_token": csrf})
    assert response.status_code in {200, 303}
    checks = _complete(runtime, suite_id)
    assert checks[key + ".seed"]["code"] == "matrix_seed_verified"
    assert checks[key]["status"] in {"skipped", "blocked"}
    with SessionLocal() as db:
        resource = db.get(LiveDiagnosticResource, resource_id)
        assert resource is not None and resource.state in {
            "created",
            "cleanup_due",
            "manual_cleanup",
        }
        assert db.query(LiveDiagnosticChild).filter_by(run_id=suite_id).count() == 1
    cleanup = client.post(
        f"/admin/diagnostics/resources/{resource_id}/cleanup", data={"csrf_token": csrf}
    )
    assert cleanup.status_code == 303
    with SessionLocal() as db:
        resource = db.get(LiveDiagnosticResource, resource_id)
        assert resource is not None and resource.state == "removed"


def test_matrix_foundry_target_hold_covers_provider_and_publication_aliases(
    client, matrix_environment
):
    from app.models import LiveDiagnosticPreview
    from app.services.live_diagnostics import (
        diagnostic_resource_identity_for,
        require_diagnostic_target_available,
    )

    _, _, _, _, _ = matrix_environment
    _, plan_id, _ = _preview_plan(client, case_ids=["matrix.csv.mss.replace"])
    with SessionLocal() as db:
        plan = db.get(LiveDiagnosticMatrixPlan, plan_id)
        assert plan is not None
        item = next(
            row
            for row in json.loads(plan.plan_json)["cases"]
            if row["key"] == "matrix.csv.mss.replace"
        )
        preview = db.get(LiveDiagnosticPreview, item["preview_id"])
        assert preview is not None
        locator = {**json.loads(preview.target_locator_json), "publication": "preview_upload"}
        other_slot_identity = diagnostic_resource_identity_for("mcscop", locator, None)
        with pytest.raises(ValueError, match="reserved by an active preview"):
            require_diagnostic_target_available(
                db,
                user_id="another-owner",
                provider="mcscop",
                resource_identity=other_slot_identity,
                legacy_resource_identity=other_slot_identity,
                destination_locator=locator,
            )


def test_matrix_readback_remains_verified_when_cleanup_requires_review(
    client, matrix_environment, monkeypatch
):
    from app.connectors.fake import FakePostgresConnector

    runtime, _, _, _, _ = matrix_environment
    monkeypatch.setattr(
        FakePostgresConnector, "delete_diagnostic_target", lambda *args, **kwargs: False
    )
    csrf, _, url = _preview_plan(client, case_ids=["matrix.csv.postgres.create"])
    suite_id = _launch(client, csrf, url)
    checks = _complete(runtime, suite_id)
    assert checks["matrix.csv.postgres.create"]["status"] == "failed"
    report = client.get(f"/admin/diagnostics/runs/{suite_id}/report")
    assert "Route cases: 1 selected; 1 verified" in report.text
    assert "Diagnostic readback: verified" in report.text
    assert "resource state: reconciliation_required" in report.text
    page = client.get(f"/admin/diagnostics?run_id={suite_id}")
    assert "Route coverage: 1 verified / 1 selected" in page.text


def test_matrix_approval_accounts_for_combined_typed_output():
    from app.services.diagnostic_matrix import _limits

    case = SCENARIOS["matrix.csv.postgres.append"]
    approval = ScratchApproval(
        approval_id="small",
        provider="postgres",
        endpoint_fingerprint="a" * 64,
        namespace={"schema": "scratch"},
        cleanup="automatic",
        write_modes=["create", "append"],
        max_rows=100,
        max_bytes=max(len(case.content()), len(case.content(seed=True))),
    )
    with pytest.raises(ValueError, match="fixture limits"):
        _limits(get_settings(), case, approval, None)


def test_matrix_readback_failure_preserves_known_identity_and_cleans(
    client, matrix_environment, monkeypatch
):
    from app.connectors.errors import ConnectorError, TransferErrorCode
    from app.connectors.fake import FakePostgresConnector

    runtime, _, _, _, _ = matrix_environment

    def readback_failure(*args, **kwargs):
        raise ConnectorError(TransferErrorCode.PERMISSION_DENIED, "Synthetic readback denied")

    monkeypatch.setattr(FakePostgresConnector, "read_matrix_fixture", readback_failure)
    csrf, _, url = _preview_plan(client, case_ids=["matrix.csv.postgres.create"])
    suite_id = _launch(client, csrf, url)
    checks = _complete(runtime, suite_id)
    assert checks["matrix.csv.postgres.create"]["code"] == "transfer_verification_incomplete"
    with SessionLocal() as db:
        resource = db.scalar(
            select(LiveDiagnosticResource).where(LiveDiagnosticResource.run_id == suite_id)
        )
        assert resource is not None and resource.remote_identity
        assert resource.state == "removed"


def test_matrix_stale_provision_is_terminal_even_when_check_was_failed(
    client, matrix_environment, monkeypatch
):
    from app.connectors.errors import ConnectorError, TransferErrorCode
    from app.connectors.fake import FakeFoundryConnector
    from app.services.live_diagnostics import reconcile_stale_diagnostic_runs

    runtime, _, _, _, _ = matrix_environment

    def create(*args, **kwargs):
        raise ConnectorError(TransferErrorCode.PUBLISH_UNCERTAIN, "Unconfirmed creation")

    monkeypatch.setattr(FakeFoundryConnector, "create_matrix_dataset", create)
    csrf, _, url = _preview_plan(
        client, case_ids=["matrix.csv.postgres.create"], provision=["mss", "mcscop"]
    )
    suite_id = _launch(client, csrf, url)
    _complete(runtime, suite_id)
    # Represent the old crash window: resource and failed check committed,
    # but suite completion and pending-case blocking not yet committed.
    with SessionLocal() as db:
        suite = db.get(LiveDiagnosticRun, suite_id)
        assert suite is not None
        suite.status = "queued"
        suite.active_slot = "deployment"
        checks = json.loads(suite.checks_json)
        for item in checks:
            if item["key"] == "matrix.provision.mcscop":
                item.update(status="pending", code=None)
        suite.checks_json = json.dumps(checks)
        db.commit()
        reconcile_stale_diagnostic_runs(db)
        db.refresh(suite)
        assert suite.status == "completed_with_failures"
        assert (
            next(
                item
                for item in json.loads(suite.checks_json)
                if item["key"] == "matrix.provision.mcscop"
            )["status"]
            == "blocked"
        )


def test_matrix_cancel_before_settlement_does_not_read_provider(
    client, matrix_environment, monkeypatch
):
    from app.connectors.fake import FakePostgresConnector

    runtime, _, _, _, _ = matrix_environment
    key = "matrix.csv.postgres.create"
    csrf, _, url = _preview_plan(client, case_ids=[key])
    suite_id = _launch(client, csrf, url)
    assert process_pending_diagnostic_run_background(runtime)
    assert process_pending_pipeline_run_background(runtime)

    def unexpected(*args, **kwargs):
        pytest.fail("Cancellation must prevent new diagnostic readback requests")

    monkeypatch.setattr(FakePostgresConnector, "read_matrix_fixture", unexpected)
    monkeypatch.setattr(FakePostgresConnector, "identify_diagnostic_target", unexpected)
    response = client.post(f"/admin/diagnostics/runs/{suite_id}/cancel", data={"csrf_token": csrf})
    assert response.status_code in {200, 303}
    _complete(runtime, suite_id)
    with SessionLocal() as db:
        child = db.scalar(
            select(LiveDiagnosticChild).where(
                LiveDiagnosticChild.run_id == suite_id, LiveDiagnosticChild.check_key == key
            )
        )
        assert child is not None
        pipeline = db.get(PipelineRun, child.pipeline_run_id)
        assert pipeline is not None
        facts = json.loads(pipeline.verification_json or "{}")
        assert facts["diagnostic_readback_reason"] == "diagnostic_cancelled"
        resource = db.scalar(
            select(LiveDiagnosticResource).where(LiveDiagnosticResource.run_id == suite_id)
        )
        assert resource is not None and resource.state == "reconciliation_required"


def test_matrix_reports_safe_target_preflight_reason(client, matrix_environment, monkeypatch):
    from app.connectors.errors import ConnectorError, TransferErrorCode
    from app.connectors.fake import FakePostgresConnector

    runtime, _, _, _, _ = matrix_environment
    key = "matrix.csv.postgres.create"
    csrf, _, url = _preview_plan(client, case_ids=[key])
    suite_id = _launch(client, csrf, url)

    def denied(*args, **kwargs):
        raise ConnectorError(TransferErrorCode.PERMISSION_DENIED, "RAW_SECRET", sqlstate="42501")

    monkeypatch.setattr(FakePostgresConnector, "preflight_diagnostic_target", denied)
    checks = _complete(runtime, suite_id)
    assert checks[key]["code"] == "matrix_target_preflight_failed"
    report = client.get(f"/admin/diagnostics/runs/{suite_id}/report")
    assert "Preflight stage: namespace; reason: permission_denied; SQLSTATE: 42501" in report.text
    assert "RAW_SECRET" not in report.text
    page = client.get(f"/admin/diagnostics?run_id={suite_id}")
    assert "Preflight stage: namespace; reason: permission_denied" in page.text


def test_matrix_report_projects_latest_databricks_staging_recovery(client, matrix_environment):
    from app.domain.locators import parse_snapshot
    from app.models import DatabricksPublication

    runtime, _, _, _, _ = matrix_environment
    key = "matrix.csv.databricks.create"
    csrf, _, url = _preview_plan(client, case_ids=[key])
    suite_id = _launch(client, csrf, url)
    assert _complete(runtime, suite_id)[key]["status"] == "succeeded"
    with SessionLocal() as db:
        child = db.scalar(
            select(LiveDiagnosticChild).where(
                LiveDiagnosticChild.run_id == suite_id, LiveDiagnosticChild.check_key == key
            )
        )
        assert child is not None
        pipeline = db.get(PipelineRun, child.pipeline_run_id)
        assert pipeline is not None
        target = parse_snapshot(pipeline.definition_snapshot_json).destination
        assert target.kind == "databricks_table"
        publication = db.get(DatabricksPublication, pipeline.id)
        if publication is None:
            publication = DatabricksPublication(
                run_id=pipeline.id,
                user_id=pipeline.user_id,
                workspace_id=target.workspace_id,
                connection_generation=target.connection_generation,
                target_key="a" * 64,
                target_locator_json=target.model_dump_json(),
                write_mode="databricks_create",
                staging_name="demo.staging.test",
            )
            db.add(publication)
        publication.state = "cleanup_pending"
        pipeline_id = pipeline.id
        db.commit()
    report_url = f"/admin/diagnostics/runs/{suite_id}/report"
    assert "Staging cleanup: pending" in client.get(report_url).text
    with SessionLocal() as db:
        publication = db.get(DatabricksPublication, pipeline_id)
        assert publication is not None
        publication.state = "complete"
        db.commit()
    assert "Staging cleanup: confirmed" in client.get(report_url).text


def test_matrix_unexpected_provision_error_is_fenced(client, matrix_environment, monkeypatch):
    from app.connectors.fake import FakeFoundryConnector

    runtime, _, _, _, _ = matrix_environment

    def create(*args, **kwargs):
        raise TimeoutError("Synthetic interruption after possible creation")

    monkeypatch.setattr(FakeFoundryConnector, "create_matrix_dataset", create)
    csrf, _, url = _preview_plan(
        client, case_ids=["matrix.csv.postgres.create"], provision=["mss", "mcscop"]
    )
    suite_id = _launch(client, csrf, url)
    checks = _complete(runtime, suite_id)
    assert checks["matrix.provision.mss"]["code"] == "matrix_provision_uncertain"
    assert checks["matrix.provision.mcscop"]["status"] == "blocked"
    with SessionLocal() as db:
        resource = db.scalar(
            select(LiveDiagnosticResource).where(
                LiveDiagnosticResource.run_id == suite_id,
                LiveDiagnosticResource.resource_kind == "foundry_dataset",
            )
        )
        assert resource is not None and resource.state == "reconciliation_required"


def test_matrix_uses_schema_discovered_from_multiple_foundry_files(
    client, matrix_environment, request_settings_override, monkeypatch
):
    import polars as pl

    from app.connectors.base import TransferBatch
    from app.connectors.registry import destination_writer_for
    from app.domain.catalogs import ColumnSchema, ObjectSchema
    from app.domain.locators import FoundryReplaceFilePolicy, FoundryUploadLocator
    from app.services.diagnostic_smoke_fixture import COLUMNS, EXPECTED

    runtime, settings, creds, sources, _ = matrix_environment
    frame = pl.DataFrame(
        EXPECTED,
        schema=dict(
            zip(
                COLUMNS,
                [pl.Int64, pl.String, pl.Int64, pl.Decimal(5, 2), pl.Boolean, pl.String],
                strict=True,
            )
        ),
        orient="row",
    )
    paths = ["matrix-a.parquet", "matrix-b.parquet"]
    with runtime.context():
        writer = destination_writer_for("mss")
        for name, part in zip(paths, [frame[:3], frame[3:]], strict=True):
            target = FoundryUploadLocator(
                dataset_rid=sources["mss"]["dataset_rid"], branch="master", file_name=name
            )
            schema = ObjectSchema(
                locator=target,
                columns=tuple(
                    ColumnSchema(name, str(dtype)) for name, dtype in part.schema.items()
                ),
            )
            session = writer.prepare_destination(
                creds["mss"], target, schema, FoundryReplaceFilePolicy(), run_id=str(uuid.uuid4())
            )
            writer.write_batch(
                session, TransferBatch(part, part.height, int(part.estimated_size()), 1)
            )
            writer.finalize(session)
    approvals = json.loads(settings.diagnostic_scratch_approvals)
    for approval in approvals:
        if approval["provider"] == "mss":
            selector = {**sources["mss"], "file_paths": paths}
            approval["source_selectors"] = [selector]
            approval["matrix"]["source_fixture"] = selector
    settings = settings.model_copy(update={"diagnostic_scratch_approvals": json.dumps(approvals)})
    request_settings_override(settings)
    monkeypatch.setattr(runtime, "execution_settings", settings)
    key = "matrix.mss.postgres.create"
    csrf, _, url = _preview_plan(client, selection="remote", reference="postgres", case_ids=[key])
    suite_id = _launch(client, csrf, url)
    assert _complete(runtime, suite_id)[key]["code"] == "matrix_transfer_verified"


def test_matrix_rejected_only_case_requires_explicit_coverage_choice(client, matrix_environment):
    csrf, _, _ = _preview_plan(client, case_ids=["matrix.csv.postgres.create"])
    with SessionLocal() as db:
        before = db.query(LiveDiagnosticMatrixPlan).count()
    url = "/admin/diagnostics/matrix/preview"

    def submit(**fields):
        return client.post(
            url,
            data={
                "csrf_token": csrf,
                "submission_key": str(uuid.uuid4()),
                "selection": "fanout",
                **fields,
            },
        )

    invalid = submit(case_scope="subset", case_ids=["matrix.csv.postgres.append"])
    assert invalid.status_code == 303
    correction = client.get(invalid.headers["location"])
    assert 'value="subset" selected' in correction.text
    empty = submit(case_scope="subset")
    assert empty.status_code == 303
    assert "Choose at least one compatible case" in client.get(empty.headers["location"]).text
    with SessionLocal() as db:
        assert db.query(LiveDiagnosticMatrixPlan).count() == before
    full = submit(case_scope="all")
    assert full.status_code == 303
    plan_id = parse_qs(urlsplit(full.headers["location"]).query)["matrix_plan_id"][0]
    with SessionLocal() as db:
        plan = db.get(LiveDiagnosticMatrixPlan, plan_id)
        assert plan is not None
        cases = json.loads(plan.plan_json)["cases"]
        assert (
            sum(c["code"] != "matrix_case_unselected" if "code" in c else True for c in cases) == 4
        )


def test_matrix_correction_draft_is_bounded_owner_bound_and_expiring(monkeypatch):
    from app.ui.diagnostic_matrix_draft import (
        MAX_DRAFT_TOKEN_LENGTH,
        MatrixDraft,
        decode_matrix_draft,
        encode_matrix_draft,
        matrix_draft_path,
    )

    settings = get_settings()
    monkeypatch.setattr("app.ui.diagnostic_matrix_draft.time.time", lambda: 1000)
    draft = MatrixDraft(
        selection="full",
        case_scope="subset",
        case_ids=tuple(SCENARIOS),
        startup=True,
        provision=("mss", "mcscop"),
        error_code="matrix_selection_invalid",
        support_reference="ref-1234567890abcdef",
    )
    token = encode_matrix_draft(draft, user_id="owner-a", settings=settings)
    assert len(token) <= MAX_DRAFT_TOKEN_LENGTH
    assert len(matrix_draft_path(token)) <= 2048
    assert decode_matrix_draft(token, user_id="owner-a", settings=settings) == draft
    for changed, owner in [
        (token, "owner-b"),
        (token[:-1] + "x", "owner-a"),
        ("payload.☃", "owner-a"),
    ]:
        invalid = decode_matrix_draft(changed, user_id=owner, settings=settings)
        assert invalid.error_code == "matrix_draft_unavailable"
        assert invalid.case_scope == "subset"
        assert not invalid.case_ids and not invalid.support_reference
    monkeypatch.setattr("app.ui.diagnostic_matrix_draft.time.time", lambda: 2400)
    assert (
        decode_matrix_draft(token, user_id="owner-a", settings=settings).error_code
        == "matrix_draft_unavailable"
    )
