"""Value-free guardrail parsing and detection helpers."""

from __future__ import annotations

import json
from decimal import Decimal

import polars as pl
import pytest

from app.domain.pipelines.guardrails import (
    GuardrailAction,
    SsnScan,
    action_lookup,
    configured_marker_values,
    contains_supported_ssn,
    guardrail_scan_matches_source,
    guardrail_source_key,
    matching_metadata_markers,
    normalize_marker,
    parse_guardrail_action_values,
    parse_guardrail_scan_result,
)


def _scan(*frames: pl.DataFrame, ignored_columns: tuple[str, ...] = ()) -> SsnScan:
    scan = SsnScan(b"test-key", ignored_columns=ignored_columns)
    for frame in frames:
        scan.add(frame)
    return scan


def scan_ssn_frame(frame: pl.DataFrame, *, ignored_columns: tuple[str, ...] = ()):
    findings = _scan(frame, ignored_columns=ignored_columns).findings()
    return {finding["column"]: finding["count"] for finding in findings}


def _review_key(*values: list[object]) -> object:
    return _scan(*(pl.DataFrame({"id": batch}) for batch in values)).findings()[0]["review_key"]


def test_review_key_follows_the_matched_values_and_not_their_order_or_batches() -> None:
    reviewed = _review_key([123456789, 234567890, 12345678])
    assert reviewed == _review_key([12345678], [234567890, 123456789])
    assert reviewed == _review_key(["234567890", "note", "012345678", "123456789"])
    assert reviewed != _review_key([123456789, 234567891, 12345678])
    assert reviewed != _review_key([123456789, 234567890, 12345678, 234567890])
    assert "123456789" not in str(reviewed)


def test_a_full_match_in_another_batch_makes_short_values_count() -> None:
    frames = [pl.DataFrame({"id": [12345678]}), pl.DataFrame({"id": [123456789]})]
    assert [finding["count"] for finding in _scan(*frames).findings()] == [2]


def test_guardrail_actions_preserve_identifiers_and_reject_blank_or_control_names() -> None:
    action = GuardrailAction(detector="ssn", column=" ssn ", action="hash")
    assert action.column == " ssn "
    for invalid_name in (" ", "\n\t", "ssn\nname", "ssn\x7f"):
        with pytest.raises(ValueError):
            GuardrailAction(detector="ssn", column=invalid_name, action="hash")


def test_review_parsing_keeps_distinct_column_identifiers() -> None:
    values = [json.dumps(["ssn", "ssn", "hash"]), json.dumps(["ssn", " ssn ", "remove"])]
    parsed = parse_guardrail_action_values(values)
    assert action_lookup(parsed) == {("ssn", "ssn"): "hash", ("ssn", " ssn "): "remove"}
    findings = parse_guardrail_scan_result(
        json.dumps(
            [
                {"detector": "ssn", "column": "ssn", "count": 1},
                {"detector": "ssn", "column": " ssn ", "count": 2},
            ]
        )
    )
    assert [finding["column"] for finding in findings] == ["ssn", " ssn "]
    assert [finding["count"] for finding in findings] == [1, 2]


def test_source_keys_and_action_values_are_bound_to_current_source() -> None:
    first = guardrail_source_key("MSS", "dataset", "file.parquet")
    second = guardrail_source_key("mss", "dataset", "file.parquet")
    csv_key = guardrail_source_key("csv", upload_id="upload-1")
    assert first == second
    assert csv_key != guardrail_source_key("csv", upload_id="upload-2")

    encoded = json.dumps(["ssn", "ssn", "hash", first])
    assert parse_guardrail_action_values([encoded], expected_source_key=first) == [
        GuardrailAction(detector="ssn", column="ssn", action="hash")
    ]
    assert parse_guardrail_action_values([encoded], expected_source_key="another-source") == []


@pytest.mark.parametrize(
    "values",
    [
        ["not-json"],
        [json.dumps(["unknown", "ssn", "hash"])],
        [json.dumps(["ssn", "ssn", "hash"]), json.dumps(["ssn", "ssn", "remove"])],
    ],
    ids=["malformed", "unknown-detector", "conflict"],
)
def test_invalid_review_actions_are_rejected(values) -> None:
    with pytest.raises(ValueError):
        parse_guardrail_action_values(values)


def test_source_bound_scan_results_validate_and_deduplicate_findings() -> None:
    key = "source-key"
    payload = json.dumps(
        {
            "source_key": key,
            "findings": [
                {"detector": "ssn", "column": "ssn", "count": 2},
                {"detector": "ssn", "column": "ssn", "count": 9},
            ],
        }
    )
    assert guardrail_scan_matches_source(payload, key)
    parsed = parse_guardrail_scan_result(payload, expected_source_key=key)
    assert parsed == [{"detector": "ssn", "source": "Content scan", "column": "ssn", "count": 2}]
    assert parse_guardrail_scan_result(payload, expected_source_key="other") == []
    assert not guardrail_scan_matches_source("invalid", key)


@pytest.mark.parametrize(
    "value",
    [
        "invalid",
        json.dumps([{"detector": "pii", "column": "ssn", "count": 1}]),
        json.dumps([{"detector": "ssn", "column": "ssn", "count": 0}]),
    ],
    ids=["malformed", "unknown-detector", "zero-count"],
)
def test_invalid_scan_results_are_rejected(value) -> None:
    with pytest.raises(ValueError):
        parse_guardrail_scan_result(value)


def test_marker_matching_and_ssn_detection_handle_supported_forms_only() -> None:
    configured = configured_marker_values(" PII, sensitive;PHI\nCUI ")
    assert configured == frozenset({"pii", "sensitive", "phi", "cui"})
    assert normalize_marker("P.H.I.") == "phi"
    assert matching_metadata_markers(
        {"customMetadata": [{"key": "PII", "value": "yes"}, {"sensitive": True}]},
        configured,
    ) == ("pii", "sensitive")
    assert matching_metadata_markers({"pii": False}, configured) == ()

    assert contains_supported_ssn("123-45-6789")
    assert contains_supported_ssn("123 45 6789")
    assert contains_supported_ssn("123456789")
    assert not contains_supported_ssn("000-12-3456")
    assert not contains_supported_ssn("666-12-3456")
    assert not contains_supported_ssn("123-00-4567")
    assert not contains_supported_ssn("123-45-0000")
    assert not contains_supported_ssn(True)
    assert not contains_supported_ssn(None)


def test_scan_frame_counts_matches_without_returning_ignored_columns() -> None:
    frame = pl.DataFrame(
        {
            "ssn": ["123-45-6789", None, "not an ssn"],
            "tagged": ["123456789", "987654321", None],
        }
    )
    assert scan_ssn_frame(frame, ignored_columns=("tagged",)) == {"ssn": 1}
    assert scan_ssn_frame(frame) == {"ssn": 1, "tagged": 1}


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (12345678, True),
        (12345678.0, True),
        (Decimal("12345678.00"), True),
        (Decimal("1.2345678E+7"), True),
        ("12345678.00", True),
        ("1.2345678E+7", True),
        ("12345678.", True),
        ("12345678.e0", True),
        (".12345678e8", True),
        ("+.12345678E+8", True),
        ("１２３４５６７８.00", True),
        ("١٢٣٤٥٦٧٨.00", True),
        (12345678.5, False),
        (Decimal("12345678.01"), False),
        ("123456789.01", False),
        (".12345678901e9", False),
        ("-12345678.e0", False),
        ("-123456789.00", False),
        ("1E+999999999999999999999", False),
        (-123456789, False),
        (1234567890, False),
        (float("nan"), False),
        (float("inf"), False),
        (float("-inf"), False),
        (Decimal("NaN"), False),
        (Decimal("sNaN"), False),
        (Decimal("Infinity"), False),
        (Decimal("1E+1000"), False),
        (Decimal("666123456.00"), False),
        (Decimal("123004567.00"), False),
        (Decimal("123450000.00"), False),
    ],
)
def test_numeric_ssn_detection_requires_valid_integral_digits(value, expected) -> None:
    assert contains_supported_ssn(value) is expected


def test_scan_frame_detects_leading_zero_ssns_in_float_and_decimal_columns() -> None:
    frame = pl.DataFrame(
        {
            "Employee_SSN": [12345678.0, None, 12345678.5],
            # A full nine-digit match elsewhere in the column also makes short values count.
            "decimal": [Decimal("12345678.00"), Decimal("123456789.00"), Decimal("12345678.01")],
        }
    )
    assert scan_ssn_frame(frame) == {"Employee_SSN": 1, "decimal": 2}


def test_scan_frame_ignores_short_numeric_ids() -> None:
    frame = pl.DataFrame(
        {
            "order_id": [1234567, 12345678],
            "loaded_on": [20251222, 20251223],
            "text_id": ["1234567", "12345678"],
        }
    )
    assert scan_ssn_frame(frame) == {}


@pytest.mark.parametrize("value", ["012345678", "012345678.0", "+012345678", " 001234567 "])
def test_scan_frame_finds_intact_ssn_text_with_leading_zeros(value: str) -> None:
    assert scan_ssn_frame(pl.DataFrame({"reference": [value, "n/a"]})) == {"reference": 1}
    assert scan_ssn_frame(pl.DataFrame({"reference": ["000001234", "12345678"]})) == {}


def test_only_content_findings_can_be_kept_as_not_sensitive() -> None:
    kept = GuardrailAction(detector="ssn", column="id", action="keep", review_key="a" * 64)
    assert kept.action == "keep"
    with pytest.raises(ValueError, match="Review the source again"):
        GuardrailAction(detector="ssn", column="id", action="keep")
    for detector in ("foundry_metadata", "databricks_metadata"):
        with pytest.raises(ValueError, match="Only a content-scan finding"):
            GuardrailAction(detector=detector, column="id", action="keep", review_key="a" * 64)


def test_action_lookup_keys_detector_and_column() -> None:
    action = GuardrailAction(detector="foundry_metadata", column="email", action="remove")
    assert action_lookup([action]) == {("foundry_metadata", "email"): "remove"}


def test_api_guardrail_identity_uses_selected_locator_over_stale_form_values() -> None:
    from app.api import _expected_guardrail_source_key
    from app.domain.locators import postgres_table

    key = _expected_guardrail_source_key(
        "postgres", postgres_table("public", "events"), namespace="old", object_name="other"
    )
    assert key == guardrail_source_key("postgres", "public", "events")
    assert key != guardrail_source_key("postgres", "old", "other")
    assert _expected_guardrail_source_key(
        "csv", None, upload_id="new"
    ) != _expected_guardrail_source_key("csv", None, upload_id="old")
