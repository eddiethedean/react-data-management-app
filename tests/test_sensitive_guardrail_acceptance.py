"""Guardrail acceptance across HTTP review, saved decisions, and the real worker."""

from __future__ import annotations

import json
import logging
import re
from uuid import uuid4

import polars as pl
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.connectors.registry import destination_writer_for, source_reader_for
from app.database import SessionLocal
from app.models import AuditEvent, PipelineDefinition, PipelineRun, PipelineRunEvent, PipelineUpload
from app.services.pipeline_runs import snapshot_from_definition
from app.worker import process_one
from tests.helpers import API, csrf_headers, web_login


@pytest.mark.parametrize("control_character", ["\n", "\r", "\t", "\x7f"])
def test_csv_upload_rejects_control_character_column_names(client, control_character) -> None:
    web_login(client, next_path="/pipeline")
    headers = csrf_headers(client)
    content = f'id,"national{control_character}identifier"\n1,123-45-6789\n'.encode()
    response = client.post(
        f"{API}/uploads/csv",
        headers=headers,
        files={"file": ("unsupported-name.csv", content, "text/csv")},
    )
    assert response.status_code == 422
    assert "control characters" in response.text
    assert "123-45-6789" not in response.text
    with SessionLocal() as db:
        assert db.scalar(select(PipelineUpload)) is None


@pytest.mark.parametrize("numeric_text", ["12345678.00", "12345678.", "12345678.e0", ".12345678e8"])
@pytest.mark.parametrize("mixed_text", [False, True], ids=["decimal-column", "text-column"])
def test_decimal_ssn_requires_review_before_destination_preparation(
    client, demo_connections, monkeypatch, numeric_text, mixed_text
) -> None:
    web_login(client, next_path="/pipeline")
    headers = csrf_headers(client)
    content = f"id,ssn\n1,{numeric_text}\n" + ("2,ordinary\n" if mixed_text else "")
    upload = client.post(
        f"{API}/uploads/csv",
        headers=headers,
        files={"file": ("numeric-ssn.csv", content.encode(), "text/csv")},
    )
    assert upload.status_code == 200
    form = {
        "name": "Decimal SSN guardrail",
        "source_provider": "csv",
        "source_upload_id": upload.json()["id"],
        "source_object": upload.json()["filename"],
        "source_namespace": "uploaded",
        "destination_provider": "postgres",
        "destination_namespace": "public",
        "destination_object": "numeric_ssn_review",
        "write_mode": "append",
    }
    preview = client.post(
        f"{API}/catalog/csv/scan",
        headers=headers,
        json={"locator": upload.json()["locator"], "source_upload_id": upload.json()["id"]},
    )
    assert preview.status_code == 200
    assert preview.json()["items"] == [
        {"detector": "ssn", "source": "Content scan", "column": "ssn", "count": "1"}
    ]
    assert numeric_text not in preview.text
    saved = client.post(f"{API}/pipelines", headers=headers, json=form)
    assert saved.status_code == 200, saved.text
    with SessionLocal() as db:
        pipeline_id = db.scalar(
            select(PipelineDefinition.id).where(PipelineDefinition.name == form["name"])
        )
    assert pipeline_id is not None

    destination = destination_writer_for("postgres")
    monkeypatch.setattr(
        destination,
        "prepare_destination",
        lambda *args, **kwargs: pytest.fail("Unresolved numeric SSN reached destination staging"),
    )
    monkeypatch.setattr("app.worker.destination_writer_for", lambda _provider: destination)
    queued = client.post(
        f"{API}/pipelines/{pipeline_id}/runs",
        headers=headers,
        json={"idempotency_key": str(uuid4())},
    )
    assert queued.status_code == 200, queued.text
    with SessionLocal() as work_db:
        assert process_one(work_db, get_settings(), run_id=queued.json()["run"]["id"])
    with SessionLocal() as db:
        run = db.scalar(
            select(PipelineRun).where(PipelineRun.pipeline_definition_id == pipeline_id)
        )
        assert run is not None
        assert run.status == "blocked"
        assert run.error_code == "sensitive_data_guardrail_blocked"
        assert run.loaded_rows == 0
        review = json.loads(run.guardrail_json or "{}")
        assert review["outcome"] == "blocked"
        assert review["destination_outcome"] == "unchanged"
        assert review["findings"][0]["column"] == "ssn"
        assert numeric_text not in (run.guardrail_json or "")


@pytest.mark.parametrize("resolved_columns", [(), ("ssn",), ("ssn", "alternate")])
def test_saved_content_decisions_protect_every_batch_and_keep_review_value_free(
    client, demo_connections, monkeypatch, caplog, resolved_columns
) -> None:
    web_login(client, next_path="/pipeline")
    headers = csrf_headers(client)
    # The first batch is clean. The only matches occur in the final batch, so
    # inspecting a sample or writing while scanning would violate this test.
    raw_ssn = "123-45-6789"
    raw_alternate = "234-56-7890"
    rows = ["1,,public", *(f"{row},ordinary,public" for row in range(2, 1001))]
    rows.extend([f"1001,{raw_ssn},{raw_alternate}", f"1002,{raw_ssn},"])
    content = ("id,ssn,alternate\n" + "\n".join(rows) + "\n").encode()
    upload = client.post(
        f"{API}/uploads/csv",
        headers=headers,
        files={"file": ("guardrail-acceptance.csv", content, "text/csv")},
    )
    assert upload.status_code == 200
    upload_id = upload.json()["id"]
    form = {
        "name": "Late-batch guardrail acceptance",
        "source_provider": "csv",
        "source_upload_id": upload_id,
        "source_object": upload.json()["filename"],
        "source_namespace": "uploaded",
        "destination_provider": "postgres",
        "destination_namespace": "public",
        "destination_object": "guardrail_acceptance",
        "write_mode": "append",
    }
    preview = client.post(
        f"{API}/catalog/csv/scan",
        headers=headers,
        json={"locator": upload.json()["locator"], "source_upload_id": upload.json()["id"]},
    )
    assert preview.status_code == 200
    findings = preview.json()["items"]
    assert {(item["column"], item["count"]) for item in findings} == {
        ("ssn", "2"),
        ("alternate", "1"),
    }
    assert all(item["detector"] == "ssn" for item in findings)
    assert raw_ssn not in preview.text and raw_alternate not in preview.text

    source_key = upload.json()["guardrail_source_key"]
    selected = {"ssn": "hash", "alternate": "remove"}
    saved = client.post(
        f"{API}/pipelines",
        headers=headers,
        json={
            **form,
            "guardrail_source_key": source_key,
            "guardrail_actions": [
                {
                    "detector": "ssn",
                    "column": column,
                    "action": selected[column],
                    "source_key": source_key,
                }
                for column in resolved_columns
            ],
        },
    )
    assert saved.status_code == 200, saved.text
    with SessionLocal() as db:
        pipeline = db.scalar(
            select(PipelineDefinition).where(PipelineDefinition.name == form["name"])
        )
        assert pipeline is not None
        snapshot = snapshot_from_definition(pipeline)
        assert {(action.column, action.action) for action in snapshot.guardrail_actions} == {
            (column, selected[column]) for column in resolved_columns
        }
        assert json.loads(pipeline.guardrail_actions_json) == [
            action.model_dump(mode="json") for action in snapshot.guardrail_actions
        ]
        pipeline_id = pipeline.id

    source = source_reader_for("csv")
    destination = destination_writer_for("postgres")
    original_extract = source.extract
    original_prepare = destination.prepare_destination
    original_write = destination.write_batch
    scan_finished = False
    scanned_batches: list[int] = []
    output: list[pl.DataFrame] = []
    prepared_schemas = []

    def record_extract(*args, **kwargs):
        nonlocal scan_finished
        # Providers may emit batches below the requested ceiling. Keep this
        # case independent of the runtime's captured default batch size.
        kwargs["batch_rows"] = 1000
        for batch in original_extract(*args, **kwargs):
            scanned_batches.append(batch.row_count)
            yield batch
        scan_finished = True

    def record_prepare(*args, **kwargs):
        assert scan_finished and scanned_batches == [1000, 2]
        prepared_schemas.append(args[2])
        return original_prepare(*args, **kwargs)

    def record_write(session, batch):
        assert scan_finished
        output.append(batch.frame)
        return original_write(session, batch)

    monkeypatch.setattr(source, "extract", record_extract)
    monkeypatch.setattr(destination, "prepare_destination", record_prepare)
    monkeypatch.setattr(destination, "write_batch", record_write)
    monkeypatch.setattr("app.worker.source_reader_for", lambda _provider: source)
    monkeypatch.setattr("app.worker.destination_writer_for", lambda _provider: destination)
    settings = get_settings()
    with caplog.at_level(logging.INFO):
        queued = client.post(
            f"{API}/pipelines/{pipeline_id}/runs",
            headers=headers,
            json={"idempotency_key": str(uuid4())},
        )
        assert queued.status_code == 200, queued.text
        with SessionLocal() as work_db:
            assert process_one(work_db, get_settings(), run_id=queued.json()["run"]["id"])

    with SessionLocal() as db:
        run = db.scalar(
            select(PipelineRun).where(PipelineRun.pipeline_definition_id == pipeline_id)
        )
        assert run is not None
        run_id = run.id
        review = json.loads(run.guardrail_json or "{}")
        assert run.pipeline_definition_id == pipeline_id
        assert json.loads(run.definition_snapshot_json)["guardrail_actions"] == [
            action.model_dump(mode="json") for action in snapshot.guardrail_actions
        ]
        assert review["scan_complete"] is True
        assert review["scanned_rows"] == 1002
        assert {(item["column"], item["count"]) for item in review["findings"]} == {
            ("ssn", 2),
            ("alternate", 1),
        }
        if len(resolved_columns) == 2:
            assert run.status == "succeeded"
            assert review["outcome"] == "applied"
            assert review["destination_outcome"] == "committed"
            assert all(item["outcome"] == "applied" for item in review["findings"])
            assert len(output) == 2
            assert [column.name for column in prepared_schemas[0].columns] == ["id", "ssn"]
            transferred = pl.concat(output)
            assert transferred.columns == ["id", "ssn"]
            assert transferred["id"].to_list() == list(range(1, 1003))
            assert transferred["ssn"].null_count() == 1
            assert all(
                re.fullmatch(r"[0-9a-f]{64}", value) for value in transferred["ssn"].drop_nulls()
            )
            assert transferred["ssn"][-1] == transferred["ssn"][-2]
            assert transferred["ssn"][1] == transferred["ssn"][999]
            source_columns = json.loads(run.source_manifest_json or "{}")["schema"]["columns"]
            assert [column["name"] for column in source_columns] == ["id", "ssn", "alternate"]
        else:
            assert run.status == "blocked"
            assert run.error_code == "sensitive_data_guardrail_blocked"
            assert review["outcome"] == "blocked"
            assert review["destination_outcome"] == "unchanged"
            assert {
                item["column"]
                for item in review["findings"]
                if item["outcome"] == "review_required"
            } == {"ssn", "alternate"} - set(resolved_columns)
            assert not prepared_schemas and not output
            assert run.loaded_rows == 0
        events = db.scalars(select(PipelineRunEvent).where(PipelineRunEvent.run_id == run_id)).all()
        audits = db.scalars(
            select(AuditEvent).where(AuditEvent.event_type.like("pipeline.run.%"))
        ).all()
        assert events and audits
        diagnostics = "\n".join(
            [
                run.guardrail_json or "",
                run.error_summary or "",
                caplog.text,
                *(event.message for event in events),
                *(event.detail for event in audits),
            ]
        )
        assert raw_ssn not in diagnostics and raw_alternate not in diagnostics
        assert (
            settings.api_token_key_ring[settings.api_token_active_key_id].hex() not in diagnostics
        )
