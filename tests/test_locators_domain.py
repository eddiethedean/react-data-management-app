"""Saved locators and write policies must fail closed on unsafe input."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from app.domain.locators import (
    databricks_workspace_id,
    normalize_foundry_source_paths,
    parse_locator,
    parse_write_policy,
)

RID = "ri.foundry.main.dataset.example"
UPLOAD_ID = "00000000-0000-4000-8000-000000000000"
POSTGRES = {"kind": "postgres_table", "schema": "public", "table": "events"}
FILES = {"kind": "foundry_dataset_files", "dataset_rid": RID, "branch": "master"}
UPLOAD = {
    "kind": "foundry_upload",
    "dataset_rid": RID,
    "branch": "master",
    "file_name": "events.parquet",
}
CSV = {"kind": "csv_upload", "upload_id": UPLOAD_ID, "checksum_sha256": "a" * 64}
DATABRICKS = {
    "kind": "databricks_table",
    "workspace_id": "a" * 64,
    "catalog": "main",
    "schema": "ops",
    "table": "events",
}


@pytest.mark.parametrize(
    "payload",
    [POSTGRES, FILES, {**FILES, "file_paths": ["part-000.parquet"]}, UPLOAD, CSV, DATABRICKS],
)
def test_valid_locators_are_accepted(payload: dict[str, Any]) -> None:
    locator = parse_locator(payload)
    assert locator.kind == payload["kind"]
    serialized = locator.model_dump(mode="json", by_alias=True)
    for field, value in payload.items():
        assert serialized[field] == value


@pytest.mark.parametrize(
    ("payload", "changes", "message"),
    [
        (POSTGRES, {"schema": "public;drop"}, "unquoted letters"),
        (FILES, {"dataset_rid": "not-a-rid"}, "valid Foundry dataset RID"),
        (FILES, {"file_paths": ["../secret.parquet"]}, "relative and URL-safe"),
        (POSTGRES, {"table": 'events"; DROP TABLE users'}, "unquoted letters"),
        (FILES, {"dataset_rid": "../dataset"}, "valid Foundry dataset RID"),
        (FILES, {"file_paths": []}, "at least one dataset file"),
        (FILES, {"file_paths": ["/etc/passwd"]}, "relative and URL-safe"),
        (FILES, {"file_paths": ["ok.csv", "a/../../b.csv"]}, "relative and URL-safe"),
        (FILES, {"file_paths": ["a?b.csv"]}, "relative and URL-safe"),
        (UPLOAD, {"dataset_rid": "dataset"}, "valid Foundry dataset RID"),
        (UPLOAD, {"file_name": "nested/events.parquet"}, "single relative path segment"),
        (UPLOAD, {"file_name": "events.csv"}, ".parquet filename"),
        (CSV, {"upload_id": "1"}, "upload id is invalid"),
        (CSV, {"checksum_sha256": "Z" * 64}, "checksum is invalid"),
        (DATABRICKS, {"table": "   "}, "must not be empty"),
        (DATABRICKS, {"catalog": "main\n"}, "control characters"),
        (DATABRICKS, {"object_id": "id\x7f"}, "identity metadata is invalid"),
        (DATABRICKS, {"schema_fingerprint": "abc"}, "fingerprint is invalid"),
    ],
)
def test_unsafe_locators_are_rejected(
    payload: dict[str, Any], changes: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        parse_locator({**payload, **changes})


@pytest.mark.parametrize("kind", ["postgres_append", "postgres_replace"])
@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"primary_key_columns": ["id; --"]}, "valid PostgreSQL identifiers"),
        ({"auto_increment_primary_key": "row id"}, "must be a PostgreSQL identifier"),
        (
            {"primary_key_columns": ["id"], "auto_increment_primary_key": "row_id"},
            "not both",
        ),
        ({"primary_key_columns": ["id", "id"]}, "cannot be repeated"),
        ({"column_type_overrides": {"": "text"}}, "between 1 and 256"),
        ({"column_type_overrides": {"id": "uuid"}}, "supported column cast type"),
    ],
)
def test_invalid_postgres_key_choices_are_rejected(
    kind: str, changes: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        parse_write_policy({"kind": kind, **changes})


@pytest.mark.parametrize(
    ("columns", "message"),
    [(["id; --"], "valid PostgreSQL identifiers"), (["id", "id"], "cannot be repeated")],
)
def test_invalid_upsert_keys_are_rejected(columns: list[str], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        parse_write_policy({"kind": "postgres_upsert", "conflict_columns": columns})


def test_foundry_source_paths_are_normalized() -> None:
    assert normalize_foundry_source_paths(" a.csv,\nb.csv, a.csv") == ["a.csv", "b.csv"]
    assert normalize_foundry_source_paths("a.csv, ALL_SUPPORTED") == "all_supported"
    assert normalize_foundry_source_paths(" , ") == "all_supported"


def test_workspace_id_uses_only_the_canonical_host() -> None:
    expected = databricks_workspace_id("https://adb-1.example.net")
    assert databricks_workspace_id("https://ADB-1.example.net./path?o=1") == expected
    with pytest.raises(ValueError, match="valid Databricks workspace URL"):
        databricks_workspace_id("not a url")
