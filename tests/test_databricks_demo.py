"""The seeded Databricks demo exercises the real UI and worker without network I/O."""

from __future__ import annotations

from dataclasses import replace

import polars as pl
import pytest

from app.config import get_settings
from app.connectors.base import AbortResult, TransferBatch
from app.connectors.errors import ConnectorError, TransferErrorCode
from app.connectors.fake_databricks import DemoDatabricksBackend, FakeDatabricksConnector
from app.connectors.locators import DatabricksAppendPolicy, DatabricksCreatePolicy
from app.services.demo import DEMO_CONNECTION_CREDENTIALS
from app.services.secret_catalog import SECRET_PROVIDER_MAP
from app.services.secrets import _validate_credentials

CREDENTIALS = DEMO_CONNECTION_CREDENTIALS["databricks"]


def test_delta_emulator_is_atomic_workspace_scoped_and_shared_across_instances() -> None:
    backend = DemoDatabricksBackend()
    source = FakeDatabricksConnector(backend)
    writer = FakeDatabricksConnector(backend)
    health = source.test_connection(CREDENTIALS)
    assert health.runtime_status == "RUNNING"
    assert "Emulated connection only" in health.message
    namespace = source.list_namespaces(CREDENTIALS)[0].name
    locator = source.list_objects(CREDENTIALS, namespace).items[0].locator
    schema = source.inspect_object(CREDENTIALS, locator)
    schema = replace(
        schema, columns=(replace(schema.columns[0], nullable=False), *schema.columns[1:])
    )
    target = locator.model_copy(update={"table": "new_delta", "object_id": ""})
    batches = list(source.extract(CREDENTIALS, locator, batch_rows=1, batch_bytes=1000))
    assert [batch.row_count for batch in batches] == [1, 1, 1]
    session = writer.prepare_destination(
        CREDENTIALS, target, schema, DatabricksCreatePolicy(), run_id="create"
    )
    for batch in batches:
        writer.write_batch(session, batch)
    with pytest.raises(ConnectorError):
        source.inspect_object(CREDENTIALS, target)
    assert writer.finalize(session).rows == 3
    assert source.count_rows(CREDENTIALS, target) == 3
    assert source.inspect_object(CREDENTIALS, target).columns[0].nullable is False
    with pytest.raises(ConnectorError) as stale_identity:
        source.inspect_object(CREDENTIALS, target.model_copy(update={"object_id": "stale-table"}))
    assert stale_identity.value.code == TransferErrorCode.SCHEMA_DRIFT
    with pytest.raises(ConnectorError) as conflict:
        writer.prepare_destination(
            CREDENTIALS, target, schema, DatabricksCreatePolicy(), run_id="duplicate"
        )
    assert conflict.value.code == TransferErrorCode.DESTINATION_CONFLICT
    session = writer.prepare_destination(
        CREDENTIALS, target, schema, DatabricksAppendPolicy(), run_id="abort"
    )
    writer.write_batch(session, batches[0])
    assert writer.abort(session) == AbortResult.ROLLED_BACK
    assert source.count_rows(CREDENTIALS, target) == 3

    with pytest.raises(ConnectorError) as other_workspace:
        source.inspect_object(
            {**CREDENTIALS, "workspace_url": "https://other.demo.invalid"}, target
        )
    assert other_workspace.value.code == TransferErrorCode.SCHEMA_DRIFT
    invalid = pl.DataFrame({"unexpected": [1]})
    session = writer.prepare_destination(
        CREDENTIALS, target, schema, DatabricksAppendPolicy(), run_id="drift"
    )
    with pytest.raises(ConnectorError):
        writer.write_batch(session, TransferBatch(invalid, 1, int(invalid.estimated_size()), 1))
    writer.abort(session)
    assert source.count_rows(CREDENTIALS, target) == 3


def test_reserved_demo_workspace_does_not_bypass_real_host_approval(access_app) -> None:
    settings = get_settings().model_copy(update={"pipeline_allowed_https_hosts": ""})
    provider = SECRET_PROVIDER_MAP["databricks"]
    assert (
        _validate_credentials(provider, CREDENTIALS, settings=settings)["workspace_url"]
        == CREDENTIALS["workspace_url"]
    )
    for mode, workspace in (
        ("real", CREDENTIALS["workspace_url"]),
        ("demo", "https://unapproved.demo.invalid"),
    ):
        with pytest.raises(ValueError, match="not approved"):
            _validate_credentials(
                provider,
                {**CREDENTIALS, "workspace_url": workspace},
                settings=settings.model_copy(update={"data_mover_mode": mode}),
            )
