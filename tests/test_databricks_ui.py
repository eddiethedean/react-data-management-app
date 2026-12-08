"""HTTP regressions found while exercising the Databricks browser workflow."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from app.config import get_settings
from app.connectors.base import (
    CatalogPage,
    RemoteNamespace,
    RemoteObject,
)
from app.connectors.databricks import DatabricksConnector
from app.connectors.errors import ConnectorError, TransferErrorCode
from app.connectors.locators import (
    DatabricksCreatePolicy,
    DatabricksTableLocator,
    DefinitionSnapshot,
    databricks_workspace_id,
    postgres_table,
)
from app.database import SessionLocal
from app.infrastructure.persistence.catalog_cache import SqlAlchemyCatalogCache
from app.models import PipelineRun
from app.services import transfer_engine

WORKSPACE = "https://dbc-ui.cloud.databricks.com"
WORKSPACE_ID = databricks_workspace_id(WORKSPACE)
NAMESPACE = json.dumps([WORKSPACE_ID, "main", "analytics"], separators=(",", ":"))


def test_delta_publication_refreshes_only_the_owners_affected_catalog(
    access_app, make_user
) -> None:
    owner = make_user("catalog.owner@example.gov")
    other = make_user("catalog.other@example.gov")
    locator = DatabricksTableLocator(
        workspace_id=WORKSPACE_ID, catalog="main", schema="分析", table="new_delta_table"
    )
    namespace = json.dumps(
        [WORKSPACE_ID, "main", "分析"], ensure_ascii=False, separators=(",", ":")
    )
    stale_listing = {"items": []}
    with SessionLocal() as db:
        cache = SqlAlchemyCatalogCache(db, get_settings(), owner)
        other_cache = SqlAlchemyCatalogCache(db, get_settings(), other)
        cache.put("databricks", namespace, stale_listing)
        cache.put("databricks", "another-schema", stale_listing)
        cache.put("postgres", namespace, stale_listing)
        other_cache.put("databricks", namespace, stale_listing)
        transfer_engine._refresh_published_destination_cache(
            db,
            PipelineRun(user_id=owner.id),
            DefinitionSnapshot(
                name="Created Delta table",
                source_provider="postgres",
                destination_provider="databricks",
                source=postgres_table("public", "orders"),
                destination=locator,
                write_policy=DatabricksCreatePolicy(),
            ),
        )
        assert cache.get("databricks", namespace) is None
        assert cache.get("databricks", "another-schema") == stale_listing
        assert cache.get("postgres", namespace) == stale_listing
        assert other_cache.get("databricks", namespace) == stale_listing


class _UnavailableMetadata:
    capabilities = replace(DatabricksConnector.capabilities, writer_enabled=True)

    def list_namespaces(self, credentials):
        return [RemoteNamespace(NAMESPACE, "main · analytics")]

    def list_objects(self, credentials, namespace, cursor=None):
        return CatalogPage(
            items=(
                RemoteObject(
                    "orders",
                    "orders",
                    DatabricksTableLocator(
                        workspace_id=WORKSPACE_ID,
                        catalog="main",
                        schema="analytics",
                        table="orders",
                    ),
                ),
            )
        )

    def inspect_object(self, credentials, locator):
        raise ConnectorError(
            TransferErrorCode.METADATA_INCOMPLETE,
            "Databricks metadata coverage could not be verified.",
            retryable=False,
        )

    def count_rows(self, credentials, locator):
        pytest.fail("An unverified source must not be counted or scanned")
