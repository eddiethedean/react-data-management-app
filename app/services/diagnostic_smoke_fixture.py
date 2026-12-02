"""The immutable, application-owned CSV smoke source and expected typed result."""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import asdict
from decimal import Decimal

from sqlalchemy.orm import Session

from app.domain.locators import CsvUploadLocator, PostgresReplacePolicy, PostgresTableLocator
from app.models import LiveDiagnosticPreview, LiveDiagnosticRun, PipelineDefinition, PipelineUpload
from app.services.csv_uploads import inspect_csv

SCENARIO = "csv-smoke-v1"
CHECK = "diagnostic.transfer.csv_postgres_smoke"
SUITE = "csv-postgres-smoke-v1"
FIXTURE = {"fixture_id": "ld3-synthetic-v1", "version": "1"}
FILENAME = "diagnostic-smoke-v1.csv"
CONTENT = (
    b"id,label,units,amount,active,note\n"
    b"1,alpha,10,12.50,true,sample\n"
    b"2,beta,0,0.00,false,\n"
    b"3,gamma,-3,-7.25,true,sample\n"
    b"4,delta,7,100.01,false,checked\n"
    b"5,epsilon,42,19.90,true,\n"
    b"6,zeta,1,0.05,false,checked\n"
)
CHECKSUM = hashlib.sha256(CONTENT).hexdigest()
COLUMNS = ("id", "label", "units", "amount", "active", "note")
EXPECTED = (
    (1, "alpha", 10, Decimal("12.50"), True, "sample"),
    (2, "beta", 0, Decimal("0.00"), False, None),
    (3, "gamma", -3, Decimal("-7.25"), True, "sample"),
    (4, "delta", 7, Decimal("100.01"), False, "checked"),
    (5, "epsilon", 42, Decimal("19.90"), True, None),
    (6, "zeta", 1, Decimal("0.05"), False, "checked"),
)
MANIFEST = {"sha256": CHECKSUM, "rows": len(EXPECTED), "bytes": len(CONTENT)}
PROFILE_TYPES = ("integer", "text", "integer", "decimal", "boolean", "text")


def manifest_matches(bindings: dict) -> bool:
    return (
        bindings.get("source_locator") == FIXTURE and bindings.get("fixture_manifest") == MANIFEST
    )


def source_id(suite_id: str) -> str:
    return str(uuid.uuid5(uuid.UUID(suite_id), "diagnostic-smoke-upload-v1"))


def definition_id(suite_id: str) -> str:
    return str(uuid.uuid5(uuid.UUID(suite_id), "diagnostic-smoke-definition-v1"))


def fixture_locator(suite_id: str) -> CsvUploadLocator:
    return CsvUploadLocator(upload_id=source_id(suite_id), checksum_sha256=CHECKSUM)


def fixture_policy() -> PostgresReplacePolicy:
    return PostgresReplacePolicy(primary_key_columns=["id"])


def _profile() -> tuple[object, str]:
    inspected = inspect_csv(FILENAME, CONTENT)
    if (
        tuple(column.name for column in inspected.columns) != COLUMNS
        or tuple(column.inferred_type for column in inspected.columns) != PROFILE_TYPES
        or inspected.columns[3].decimal_precision != 5
        or inspected.columns[3].decimal_scale != 2
        or inspected.row_count != len(EXPECTED)
    ):
        raise ValueError("The smoke fixture schema could not be verified.")
    profile = json.dumps(
        {
            "delimiter": inspected.delimiter,
            "quote_char": inspected.quote_char,
            "skip_initial_space": inspected.skip_initial_space,
            "columns": [asdict(column) for column in inspected.columns],
        },
        separators=(",", ":"),
    )
    return inspected, profile


def validate_upload(
    db: Session, *, suite_id: str, user_id: str, locator: CsvUploadLocator
) -> PipelineUpload:
    if locator != fixture_locator(suite_id):
        raise ValueError("The executable CSV locator does not match the approved smoke fixture.")
    upload = db.get(PipelineUpload, locator.upload_id)
    _, profile = _profile()
    if (
        upload is None
        or upload.user_id != user_id
        or upload.storage_key != f"diagnostic-smoke:{suite_id}"
        or upload.filename != FILENAME
        or upload.checksum_sha256 != CHECKSUM
        or upload.content != CONTENT
        or upload.row_count != len(EXPECTED)
        or upload.size_bytes != len(CONTENT)
        or upload.column_count != len(COLUMNS)
        or upload.columns_json != profile
    ):
        raise ValueError("The stored smoke fixture does not match its approved manifest.")
    return upload


def materialize(
    db: Session, run: LiveDiagnosticRun, preview: LiveDiagnosticPreview
) -> PipelineDefinition:
    """Create deterministic, suite-owned artifacts in one transaction, or validate existing ones."""
    bindings = json.loads(preview.bindings_json)
    if (
        not manifest_matches(bindings)
        or preview.accepted_suite_id != run.id
        or preview.user_id != run.user_id
    ):
        raise ValueError("The smoke preview is not bound to this suite.")
    locator = fixture_locator(run.id)
    upload = db.get(PipelineUpload, locator.upload_id)
    if upload is None:
        _, profile = _profile()
        upload = PipelineUpload(
            id=locator.upload_id,
            user_id=run.user_id,
            filename=FILENAME,
            storage_key=f"diagnostic-smoke:{run.id}",
            content_type="text/csv",
            size_bytes=len(CONTENT),
            row_count=len(EXPECTED),
            column_count=len(COLUMNS),
            checksum_sha256=CHECKSUM,
            content=CONTENT,
            columns_json=profile,
        )
        db.add(upload)
        db.flush()
    validate_upload(db, suite_id=run.id, user_id=run.user_id, locator=locator)
    target = PostgresTableLocator.model_validate_json(preview.target_locator_json)
    policy = fixture_policy()
    definition = db.get(PipelineDefinition, definition_id(run.id))
    fields = dict(
        user_id=run.user_id,
        name="Diagnostic CSV to PostgreSQL smoke transfer",
        source_provider="csv",
        source_dataset="",
        source_table=FILENAME,
        source_upload_id=upload.id,
        destination_provider="postgres",
        destination_schema=target.schema_name,
        destination_table=target.table,
        destination_create=True,
        write_mode="replace",
        definition_version=5,
        source_locator_json=locator.model_dump_json(by_alias=True),
        destination_locator_json=target.model_dump_json(by_alias=True),
        write_policy_json=policy.model_dump_json(),
        diagnostic_suite_id=run.id,
        diagnostic_check_key=CHECK,
    )
    if definition is None:
        definition = PipelineDefinition(id=definition_id(run.id), **fields)
        db.add(definition)
        db.flush()
    elif any(getattr(definition, key) != val for key, val in fields.items()):
        raise ValueError("The generated smoke definition changed.")
    if json.loads(definition.guardrail_actions_json or "[]") != []:
        raise ValueError("The smoke fixture cannot be modified by a guardrail action.")
    db.commit()
    db.refresh(definition)
    return definition


def rows_match(rows: list[tuple]) -> bool:
    """Compare typed values without accepting bool/int or Decimal/float coercions."""
    if len(rows) != len(EXPECTED) or any(len(row) != len(COLUMNS) for row in rows):
        return False
    by_id = {row[0]: row for row in rows if type(row[0]) is int}
    if len(by_id) != len(EXPECTED):
        return False
    return all(
        target[0] in by_id
        and all(
            type(actual) is type(expected)
            and actual == expected
            and (
                not isinstance(actual, Decimal)
                or (
                    isinstance(expected, Decimal)
                    and actual.as_tuple().exponent == expected.as_tuple().exponent
                )
            )
            for actual, expected in zip(by_id[target[0]], target, strict=True)
        )
        for target in EXPECTED
    )


READBACK_REASONS = frozenset(
    {
        "readback_schema_mismatch",
        "readback_extra_rows",
        "readback_missing_rows",
        "readback_key_mismatch",
        "readback_value_mismatch",
        "readback_byte_limit_exceeded",
        "readback_evidence_inconsistent",
    }
)


def readback_state(facts: dict) -> str:
    """Treat a verified label as a claim that must agree with all persisted evidence."""
    state = facts.get("diagnostic_readback_state")
    if state == "verified":
        return (
            "verified"
            if (
                facts.get("diagnostic_readback_verified") is True
                and type(facts.get("diagnostic_expected_rows")) is int
                and facts["diagnostic_expected_rows"] == len(EXPECTED)
                and type(facts.get("diagnostic_observed_rows")) is int
                and facts["diagnostic_observed_rows"] == len(EXPECTED)
                and facts.get("diagnostic_schema_match") is True
                and facts.get("diagnostic_values_match") is True
                and facts.get("diagnostic_row_overflow", False) is False
            )
            else "incomplete"
        )
    return (
        state
        if isinstance(state, str) and state in {"mismatch", "incomplete", "not_attempted"}
        else "unknown"
    )


def mismatch_reason(rows: list[tuple]) -> str | None:
    """Return a fixed category, never the observed keys or values."""
    if rows_match(rows):
        return None
    if len(rows) < len(EXPECTED):
        return "readback_missing_rows"
    if len(rows) > len(EXPECTED):
        return "readback_extra_rows"
    actual_keys = {row[0] for row in rows if row and type(row[0]) is int}
    if actual_keys != {row[0] for row in EXPECTED}:
        return "readback_key_mismatch"
    return "readback_value_mismatch"
