"""Owner-scoped connector catalog access coverage."""

from __future__ import annotations

import hashlib
import json
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from app.config import Settings
from app.connectors.base import ColumnSchema, ProviderCapabilities, RemoteNamespace
from app.connectors.errors import ConnectorError, TransferErrorCode
from app.connectors.locators import FoundryDatasetFilesLocator, postgres_table
from app.database import SessionLocal
from app.infrastructure.persistence.catalog_cache import SqlAlchemyCatalogCache
from app.models import PipelineCatalogCache, User, utcnow
from app.services import catalogs, secrets
from app.services.secrets import delete_user_secret, store_user_credentials


def test_databricks_catalog_rejects_replacement_during_credential_resolution(
    access_app,
    demo_connections,
) -> None:
    from app.config import get_settings
    from app.services.demo import DEMO_CONNECTION_CREDENTIALS

    settings = get_settings()
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == "admin@example.gov"))
        assert user is not None

        def resolve(**_kwargs):
            bundle = secrets.decrypt_user_credentials_for_run(
                db, settings, user=user, provider="databricks"
            )
            with SessionLocal() as replacement_db:
                owner = replacement_db.get(User, user.id)
                assert owner is not None
                store_user_credentials(
                    replacement_db,
                    settings,
                    user=owner,
                    provider="databricks",
                    credentials={
                        **DEMO_CONNECTION_CREDENTIALS["databricks"],
                        "token": "replacement-demo-token",
                    },
                )
            return bundle

        browser = Mock()
        catalog = catalogs.UserCatalog(
            db,
            settings,
            user,
            cache_enabled=False,
            credential_resolver=resolve,
            browser_resolver=lambda _provider: browser,
        )
        with pytest.raises(ConnectorError) as error:
            catalog.list_namespaces("databricks")
        assert error.value.code == TransferErrorCode.CREDENTIALS_STALE
        browser.list_namespaces.assert_not_called()


@pytest.mark.parametrize(
    ("provider", "mode", "bundle", "namespace"),
    [
        ("postgres", "real", {"host": "postgres.internal", "username": "owner"}, "public"),
        (
            "mss",
            "demo",
            {"endpoint": "https://mss.demo.invalid", "token": "demo-token", "branch": "release"},
            "operations",
        ),
    ],
)
def test_catalog_resolves_owner_once_and_caches_namespaces(
    make_user, provider, mode, bundle, namespace
) -> None:
    from app.config import get_settings

    user = make_user("owner@example.gov")
    settings = get_settings().model_copy(
        update={"data_mover_mode": mode, "pipeline_catalog_ttl_seconds": 300}
    )
    resolutions = []
    requests = []

    def resolve(*, user_id, provider, purpose):
        resolutions.append((user_id, provider, purpose))
        return bundle

    class Browser:
        capabilities = ProviderCapabilities(
            provider=provider,
            label="Test",
            technology="test",
            mark="T",
            source=True,
            destination=False,
            object_model="table",
            write_modes=(),
            namespaces_label="Schema",
            objects_label="Table",
        )

        def list_objects(self, credentials, namespace, cursor=None):
            pytest.fail("Listing namespaces should not fetch objects")

        def list_namespaces(self, credentials):
            requests.append(credentials)
            return [RemoteNamespace(name=namespace, display_name=namespace, kind="schema")]

    with SessionLocal() as db:
        catalog = catalogs.UserCatalog(
            db, settings, user, browser_resolver=lambda _: Browser(), credential_resolver=resolve
        )
        assert [item.name for item in catalog.list_namespaces(provider)] == [namespace]
        if provider == "mss":
            assert catalog.default_branch(provider) == "release"
    with SessionLocal() as db:
        cached = catalogs.UserCatalog(
            db, settings, user, browser_resolver=lambda _: Browser(), credential_resolver=resolve
        )
        assert [item.name for item in cached.list_namespaces(provider)] == [namespace]
    assert resolutions == [(user.id, provider, "catalog")]
    assert requests == [bundle]


def test_demo_catalog_cache_reset_is_committed(make_user) -> None:
    from app.config import get_settings

    user = make_user("owner@example.gov")
    with SessionLocal() as db:
        cache = SqlAlchemyCatalogCache(db, get_settings(), user)
        cache.put("postgres", "public", {"items": []})
        cache.put("mss", "operations", {"items": []})
        assert catalogs.clear_demo_catalog_cache(db) == 2
    with SessionLocal() as db:
        assert db.scalar(select(PipelineCatalogCache)) is None
        assert catalogs.clear_demo_catalog_cache(db) == 0


def test_catalog_rejects_disabled_optional_metadata_before_decrypting() -> None:
    db = Mock()
    inspector = Mock()
    inspector.capabilities = ProviderCapabilities(
        provider="provider",
        label="Provider",
        technology="test",
        mark="TST",
        source=True,
        destination=False,
        object_model="object",
        write_modes=(),
        namespaces_label="Namespace",
        objects_label="Object",
        schema_inspection=False,
        exact_row_counts=False,
    )
    access = catalogs.UserCatalog(
        db,
        cast(Settings, SimpleNamespace(is_demo_mode=False, pipeline_catalog_ttl_seconds=300)),
        cast(User, SimpleNamespace(id="user-1")),
        schema_resolver=lambda _provider: inspector,
    )

    with pytest.raises(ConnectorError, match="schema inspection"):
        access.inspect_object("provider", postgres_table("public", "events"))
    db.scalar.assert_not_called()


@pytest.mark.parametrize("mutated", [True, False], ids=["mutated", "invalid"])
def test_catalog_rejects_unsafe_locator_before_resolving_dependencies(mutated) -> None:
    def unexpected(*args, **kwargs):
        pytest.fail("Unsafe locator reached a provider dependency")

    access = catalogs.UserCatalog(
        Mock(),
        cast(Settings, SimpleNamespace(is_demo_mode=False, pipeline_catalog_ttl_seconds=300)),
        cast(User, SimpleNamespace(id="user-1")),
        schema_resolver=unexpected,
        credential_resolver=unexpected,
    )
    locator = postgres_table("public", "events")
    locator.table = "invalid table name"
    with pytest.raises(ValueError):
        access.inspect_object("provider", locator if mutated else cast(Any, "not-a-locator"))


def test_catalog_cache_is_scoped_expiring_and_invalidated_by_real_credentials(
    access_app, make_user
) -> None:
    del access_app
    from app.config import get_settings

    user_two = make_user("catalog-owner@example.gov")
    settings = get_settings()
    credentials = {
        "host": "db.example.internal",
        "port": "5432",
        "database": "analytics",
        "username": "catalog-user",
        "password": "catalog-secret",
        "sslmode": "require",
    }

    with SessionLocal() as db:
        user_one = db.scalar(select(User).where(User.email == "admin@example.gov"))
        assert user_one is not None
        store_user_credentials(
            db,
            settings,
            user=user_one,
            provider="postgres",
            credentials=credentials,
        )
        cache_one = SqlAlchemyCatalogCache(db, settings, user_one)
        cache_two = SqlAlchemyCatalogCache(db, settings, user_two)

        cache_one.put("postgres", "public", {"items": [{"name": "owner-one"}]})
        cache_one.put("postgres", "analytics", {"items": [{"name": "namespace-one"}]})
        cache_one.put("mss", "public", {"items": [{"name": "mss-one"}]})
        cache_two.put("postgres", "public", {"items": [{"name": "owner-two"}]})

        assert cache_one.get("postgres", "public") == {"items": [{"name": "owner-one"}]}
        assert cache_one.get("postgres", "analytics") == {"items": [{"name": "namespace-one"}]}
        assert cache_one.get("mss", "public") == {"items": [{"name": "mss-one"}]}
        assert cache_two.get("postgres", "public") == {"items": [{"name": "owner-two"}]}
        stored = db.scalar(
            select(PipelineCatalogCache).where(
                PipelineCatalogCache.user_id == user_one.id,
                PipelineCatalogCache.provider == "postgres",
                PipelineCatalogCache.namespace == "public",
            )
        )
        assert stored is not None
        assert "catalog-secret" not in stored.payload_json
        assert "db.example.internal" not in stored.payload_json

        stored.expires_at = utcnow() - timedelta(seconds=1)
        db.commit()
        assert cache_one.get("postgres", "public") is None
        assert cache_one.get("postgres", "analytics") == {"items": [{"name": "namespace-one"}]}

        cache_one.put("postgres", "public", {"items": [{"name": "before-replace"}]})
        cache_one.put("mss", "public", {"items": [{"name": "keep-mss"}]})
        store_user_credentials(
            db,
            settings,
            user=user_one,
            provider="postgres",
            credentials={**credentials, "database": "replacement"},
        )
        assert cache_one.get("postgres", "public") is None
        assert cache_one.get("postgres", "analytics") is None
        assert cache_one.get("mss", "public") == {"items": [{"name": "keep-mss"}]}

        cache_one.put("postgres", "public", {"items": [{"name": "before-delete"}]})
        assert delete_user_secret(db, user=user_one, provider="postgres") is True
        assert cache_one.get("postgres", "public") is None
        assert cache_two.get("postgres", "public") == {"items": [{"name": "owner-two"}]}


def test_cached_foundry_schema_refreshes_markings_without_extending_cache_lifetime(
    access_app, make_user
) -> None:
    del access_app
    from app.config import get_settings

    settings = get_settings()
    locator = FoundryDatasetFilesLocator(
        dataset_rid="ri.foundry.main.dataset.example",
        branch="master",
        file_paths=["source.parquet"],
    )
    cache_key = "schema:" + hashlib.sha256(locator.model_dump_json().encode()).hexdigest()
    now = utcnow()
    expires_at = now + timedelta(seconds=90)

    class Inspector:
        capabilities = SimpleNamespace(schema_inspection=True)

        def inspect_sensitivity_metadata(self, credentials, selected_locator):
            assert selected_locator == locator
            return (), {"ssn": ("pii",)}

        def inspect_object(self, credentials, selected_locator):
            raise AssertionError("The cached schema should be reused")

    with SessionLocal() as db:
        user = make_user("foundry-cache-refresh@example.gov")
        cached = PipelineCatalogCache(
            id="foundry-schema-cache",
            user_id=user.id,
            provider="mss",
            namespace=cache_key,
            payload_json=json.dumps(
                {
                    "columns": [
                        {
                            "name": "ssn",
                            "data_type": "String",
                            "nullable": True,
                            "example": "SYNTHETIC-SSN",
                            "sensitivity_markers": [],
                        }
                    ]
                }
            ),
            fetched_at=now,
            expires_at=expires_at,
        )
        db.add(cached)
        db.commit()
        access = catalogs.UserCatalog(
            db,
            settings,
            user,
            cache=SqlAlchemyCatalogCache(db, settings, user),
            schema_resolver=lambda _provider: cast(Any, Inspector()),
            credential_resolver=lambda **_kwargs: {"endpoint": "https://foundry.invalid"},
        )

        refreshed = access.inspect_object("mss", locator)
        db.refresh(cached)

        assert refreshed.columns == (
            ColumnSchema(name="ssn", data_type="String", example="", sensitivity_markers=("pii",)),
        )
        assert refreshed.column_sensitivity_markers == (("ssn", ("pii",)),)
        assert cached.expires_at == expires_at
        assert cached.fetched_at == now
        assert "SYNTHETIC-SSN" not in cached.payload_json


def test_foundry_content_preview_refreshes_table_gate_before_source_extraction(
    monkeypatch,
) -> None:
    locator = FoundryDatasetFilesLocator(
        dataset_rid="ri.foundry.main.dataset.example",
        branch="master",
        file_paths=["source.parquet"],
    )

    class Inspector:
        def inspect_sensitivity_metadata(self, credentials, selected_locator):
            return ("pii",), {}

    monkeypatch.setattr(
        catalogs,
        "source_reader_for",
        lambda _provider: pytest.fail("A table-marked source must not be opened for scanning"),
    )
    access = catalogs.UserCatalog(
        Mock(),
        cast(Settings, SimpleNamespace(pipeline_batch_rows=10)),
        cast(User, SimpleNamespace(id="catalog-owner")),
        schema_resolver=lambda _provider: cast(Any, Inspector()),
        credential_resolver=lambda **_kwargs: {"endpoint": "https://foundry.invalid"},
    )

    with pytest.raises(ConnectorError) as error:
        access.scan_sensitive_content("mss", locator)

    assert error.value.code == TransferErrorCode.SENSITIVE_DATA_GUARDRAIL_BLOCKED
