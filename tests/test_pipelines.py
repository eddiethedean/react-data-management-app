"""Saved pipeline definitions and demo workspace coverage."""

from __future__ import annotations

import json

from sqlalchemy import select

from app.connectors.locators import (
    FoundryDatasetFilesLocator,
    FoundryUploadLocator,
    PostgresUpsertPolicy,
    parse_locator,
    parse_write_policy,
)
from app.database import SessionLocal
from app.models import (
    AuditEvent,
    PipelineDefinition,
)
from app.services.csv_uploads import inspect_csv
from tests.helpers import API, csrf_headers, web_login

MSS_DATASET = "ri.foundry.main.dataset.demo-operations"
MSS_RAW_DATASET = "ri.foundry.main.dataset.demo-raw"
MSS_FILE = "mission_orders.parquet"
MSS_DEST_DATASET = "ri.foundry.main.dataset.demo-destination"
FOUNDRY_FOLDER = "ri.compass.main.folder.11111111-1111-1111-1111-111111111111"


def test_pipeline_can_be_saved_and_loaded_later(client, demo_connections) -> None:
    web_login(client, next_path="/pipeline")
    saved = client.post(
        f"{API}/pipelines",
        headers=csrf_headers(client),
        json={
            "name": "Mission orders to warehouse",
            "source_provider": "mss",
            "source_namespace": MSS_DATASET,
            "source_object": MSS_FILE,
            "destination_provider": "postgres",
            "destination_namespace": "public",
            "destination_object": "mission_orders",
            "write_mode": "append",
        },
    )

    assert saved.status_code == 200
    with SessionLocal() as db:
        pipeline = db.scalar(
            select(PipelineDefinition).where(
                PipelineDefinition.name == "Mission orders to warehouse"
            )
        )
        assert pipeline is not None
        assert pipeline.source_provider == "mss"
        assert pipeline.destination_provider == "postgres"
        assert pipeline.source_table == MSS_FILE
        assert pipeline.destination_schema == "public"
        assert pipeline.destination_table == "mission_orders"
        assert pipeline.destination_create is False
        event = db.scalar(
            select(AuditEvent).where(
                AuditEvent.event_type == "pipeline.created",
                AuditEvent.actor_user_id == pipeline.user_id,
            )
        )
        assert event is not None
        assert event.request_id
        assert event.source_ip == "127.0.0.1"

    reloaded = client.get(f"{API}/pipelines")
    assert reloaded.status_code == 200
    route = next(item for item in reloaded.json()["items"] if item["id"] == pipeline.id)
    assert route["name"] == "Mission orders to warehouse"
    assert route["source_locator"]["dataset_rid"] == MSS_DATASET


def test_pipeline_dataset_creation_validates_parent_folder(client, demo_connections) -> None:
    web_login(client, next_path="/pipeline")

    response = client.post(
        f"{API}/foundry/datasets",
        headers=csrf_headers(client),
        json={
            "provider": "mss",
            "parent_folder_rid": "not-a-folder",
            "name": "Invalid destination",
        },
    )

    assert response.status_code == 422
    assert "valid Foundry folder RID" in response.text


def test_saved_pipeline_can_copy_within_the_same_system(client, demo_connections) -> None:
    web_login(client, next_path="/pipeline")
    response = client.post(
        f"{API}/pipelines",
        headers=csrf_headers(client),
        json={
            "name": "Foundry dataset copy",
            "source_provider": "mss",
            "source_namespace": MSS_DATASET,
            "source_object": MSS_FILE,
            "destination_provider": "mss",
            "destination_namespace": MSS_DATASET,
            "destination_object": "readiness_rollup.parquet",
            "write_mode": "replace",
        },
    )

    assert response.status_code == 200
    with SessionLocal() as db:
        pipeline = db.scalar(
            select(PipelineDefinition).where(PipelineDefinition.name == "Foundry dataset copy")
        )
        assert pipeline is not None
        assert pipeline.source_provider == "mss"
        assert pipeline.destination_provider == "mss"


def test_pipeline_rejects_a_postgres_route_to_the_same_table(client, demo_connections) -> None:
    web_login(client, next_path="/pipeline")
    response = client.post(
        f"{API}/pipelines",
        headers=csrf_headers(client),
        json={
            "name": "Unsafe self append",
            "source_provider": "postgres",
            "source_namespace": "public",
            "source_object": "readiness_events",
            "destination_provider": "postgres",
            "destination_namespace": "public",
            "destination_object": "readiness_events",
            "write_mode": "append",
        },
    )

    assert response.status_code == 422
    assert "different from the source object" in response.text


def test_pipeline_rejects_a_foundry_route_to_the_same_file(client, demo_connections) -> None:
    web_login(client, next_path="/pipeline")
    response = client.post(
        f"{API}/pipelines",
        headers=csrf_headers(client),
        json={
            "name": "Unsafe Foundry overwrite",
            "source_provider": "mss",
            "source_namespace": MSS_DATASET,
            "source_object": MSS_FILE,
            "destination_provider": "mss",
            "destination_namespace": MSS_DATASET,
            "destination_object": MSS_FILE,
            "write_mode": "replace",
        },
    )

    assert response.status_code == 422
    assert "different from the source object" in response.text


def test_pipeline_persists_long_multi_file_source_labels(client, demo_connections) -> None:
    web_login(client, next_path="/pipeline")
    source_files = ", ".join(
        [
            "daily_readiness_events_2026_09_15.parquet",
            "daily_readiness_events_2026_09_14.parquet",
            "daily_readiness_events_2026_09_13.parquet",
        ]
    )
    response = client.post(
        f"{API}/pipelines",
        headers=csrf_headers(client),
        json={
            "name": "Long multi-file source",
            "source_provider": "mss",
            "source_namespace": MSS_DATASET,
            "source_object": source_files,
            "destination_provider": "postgres",
            "destination_namespace": "public",
            "destination_object": "readiness_events",
            "write_mode": "replace",
        },
    )

    assert response.status_code == 200
    with SessionLocal() as db:
        pipeline = db.scalar(
            select(PipelineDefinition).where(PipelineDefinition.name == "Long multi-file source")
        )
        assert pipeline is not None
        assert pipeline.source_table == source_files


def test_pipeline_save_rejects_connections_that_are_not_setup(client) -> None:
    web_login(client, next_path="/pipeline")
    response = client.post(
        f"{API}/pipelines",
        headers=csrf_headers(client),
        json={
            "name": "Forged unavailable route",
            "source_provider": "mss",
            "source_namespace": MSS_DATASET,
            "source_object": MSS_FILE,
            "destination_provider": "postgres",
            "destination_namespace": "public",
            "destination_object": "readiness_events",
            "write_mode": "upsert",
        },
    )

    assert response.status_code == 422
    assert "Configure and validate the selected source connection" in response.text


def test_pipeline_can_be_saved_with_postgres_destination(client, demo_connections) -> None:
    web_login(client, next_path="/pipeline")
    response = client.post(
        f"{API}/pipelines",
        headers=csrf_headers(client),
        json={
            "name": "Readiness warehouse load",
            "source_provider": "mss",
            "source_namespace": MSS_DATASET,
            "source_object": MSS_FILE,
            "destination_provider": "postgres",
            "destination_namespace": "public",
            "destination_object": "readiness_events",
            "write_mode": "upsert",
        },
    )

    assert response.status_code == 200
    with SessionLocal() as db:
        pipeline = db.scalar(
            select(PipelineDefinition).where(PipelineDefinition.name == "Readiness warehouse load")
        )
        assert pipeline is not None
        assert pipeline.destination_provider == "postgres"
        assert pipeline.definition_version == 5
        policy = parse_write_policy(json.loads(pipeline.write_policy_json))
        assert isinstance(policy, PostgresUpsertPolicy)
        assert policy.conflict_columns == ["event_id"]


def test_pipeline_save_uses_connected_foundry_branches(
    client, demo_connections, monkeypatch
) -> None:
    monkeypatch.setattr(
        "app.services.catalogs.UserCatalog.default_branch",
        lambda _self, provider: "release" if provider in {"mss", "mcscop"} else "",
    )
    web_login(client, next_path="/pipeline")
    source_saved = client.post(
        f"{API}/pipelines",
        headers=csrf_headers(client),
        json={
            "name": "Release branch source",
            "source_provider": "mss",
            "source_namespace": MSS_DATASET,
            "source_object": MSS_FILE,
            "destination_provider": "postgres",
            "destination_namespace": "public",
            "destination_object": "mission_orders",
            "write_mode": "append",
        },
    )
    assert source_saved.status_code == 200

    destination_saved = client.post(
        f"{API}/pipelines",
        headers=csrf_headers(client),
        json={
            "name": "Release branch destination",
            "source_provider": "postgres",
            "source_namespace": "public",
            "source_object": "mission_orders",
            "destination_provider": "mss",
            "destination_namespace": MSS_DEST_DATASET,
            "destination_object": "readiness_rollup.parquet",
            "write_mode": "replace",
        },
    )
    assert destination_saved.status_code == 200

    with SessionLocal() as db:
        source_pipeline = db.scalar(
            select(PipelineDefinition).where(PipelineDefinition.name == "Release branch source")
        )
        destination_pipeline = db.scalar(
            select(PipelineDefinition).where(
                PipelineDefinition.name == "Release branch destination"
            )
        )
        assert source_pipeline is not None and destination_pipeline is not None
        source_locator = parse_locator(json.loads(source_pipeline.source_locator_json))
        destination_locator = parse_locator(
            json.loads(destination_pipeline.destination_locator_json)
        )
        assert isinstance(source_locator, FoundryDatasetFilesLocator)
        assert isinstance(destination_locator, FoundryUploadLocator)
        assert source_locator.branch == "release"
        assert destination_locator.branch == "release"


def test_pipeline_can_move_between_mss_and_postgres(client, demo_connections) -> None:
    web_login(client, next_path="/pipeline")
    response = client.post(
        f"{API}/pipelines",
        headers=csrf_headers(client),
        json={
            "name": "Document readiness export",
            "source_provider": "mss",
            "source_namespace": MSS_DATASET,
            "source_object": MSS_FILE,
            "destination_provider": "postgres",
            "destination_namespace": "staging",
            "destination_object": "readiness_events_stage",
            "write_mode": "append",
        },
    )

    assert response.status_code == 200
    with SessionLocal() as db:
        pipeline = db.scalar(
            select(PipelineDefinition).where(PipelineDefinition.name == "Document readiness export")
        )
        assert pipeline is not None
        assert pipeline.source_provider == "mss"
        assert pipeline.destination_provider == "postgres"


def test_pipeline_can_create_a_named_destination_table(client, demo_connections) -> None:
    web_login(client, next_path="/pipeline")
    response = client.post(
        f"{API}/pipelines",
        headers=csrf_headers(client),
        json={
            "name": "Create reporting table",
            "source_provider": "mss",
            "source_namespace": MSS_DATASET,
            "source_object": MSS_FILE,
            "destination_provider": "postgres",
            "destination_namespace": "reporting",
            "destination_object": "__new__",
            "destination_table_new": "mission_objects_daily",
            "write_mode": "replace",
        },
    )

    assert response.status_code == 200
    with SessionLocal() as db:
        pipeline = db.scalar(
            select(PipelineDefinition).where(PipelineDefinition.name == "Create reporting table")
        )
        assert pipeline is not None
        assert pipeline.destination_create is True
        assert pipeline.destination_schema == "reporting"
        assert pipeline.destination_table == "mission_objects_daily"

    refreshed = client.get(f"{API}/pipelines")
    assert "mission_objects_daily" in refreshed.text
    assert "Create reporting table" in refreshed.text


def test_csv_inference_detects_headers_and_conservative_types() -> None:
    inspection = inspect_csv(
        "readiness.csv",
        (
            b"event_id,ready,score,service_date,observed_at,notes,unused\n"
            b"101,true,98.5,2026-08-12,2026-08-12T14:30:00Z,nominal,\n"
            b"102,false,87,2026-08-13,2026-08-13T09:15:00Z,review,\n"
        ),
    )

    assert inspection.row_count == 2
    assert [column.name for column in inspection.columns] == [
        "event_id",
        "ready",
        "score",
        "service_date",
        "observed_at",
        "notes",
        "unused",
    ]
    assert [column.inferred_type for column in inspection.columns] == [
        "integer",
        "boolean",
        "decimal",
        "date",
        "datetime",
        "text",
        "empty",
    ]


def test_remote_pipeline_save_still_requires_source_location(client, demo_connections) -> None:
    web_login(client, next_path="/pipeline")
    response = client.post(
        f"{API}/pipelines",
        headers=csrf_headers(client),
        json={
            "name": "Missing source object",
            "source_provider": "postgres",
            "destination_provider": "mss",
            "destination_namespace": MSS_DATASET,
            "destination_object": "orders.parquet",
            "write_mode": "replace",
        },
    )
    assert response.status_code == 422
