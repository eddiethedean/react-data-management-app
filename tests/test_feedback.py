from __future__ import annotations

import ast
import json
import logging
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.api import _run_dto
from app.application.feedback import (
    account_failure,
    auth_failure,
    connection_failure,
    pipeline_failure,
    preflight_failure,
)
from app.connectors.errors import ConnectorError, TransferErrorCode
from app.connectors.redaction import redact_mapping, redact_text
from app.domain.feedback import DataImpact, FeedbackAction, FeedbackCode
from app.logging_config import _EVENT_OUTCOMES, _EVENT_REQUIRED_FIELDS, SafeFormatter
from app.models import PipelineRun
from app.ui.presenters.feedback import connection_outcome, run_data_impact, run_outcome


@pytest.mark.parametrize(
    ("function", "reason", "code", "guidance"),
    [
        (auth_failure, "invalid", FeedbackCode.AUTH_INVALID, "credentials"),
        (account_failure, "link_expired", FeedbackCode.AUTH_LINK_INVALID, "link"),
        (account_failure, "password_mismatch", FeedbackCode.AUTH_INVALID, "same password"),
    ],
)
def test_account_failures_offer_safe_retry_guidance(function, reason, code, guidance) -> None:
    outcome = function(reason=reason, reference_id="req-123")
    assert outcome.code == code
    assert outcome.action == FeedbackAction.RETRY
    assert guidance in outcome.message.casefold()
    assert "token" not in outcome.message.casefold()
    assert outcome.reference_id == "req-123"


def test_pipeline_feedback_requires_reconciliation_after_uncertain_publish() -> None:
    outcome = pipeline_failure(
        ConnectorError(
            TransferErrorCode.PUBLISH_UNCERTAIN,
            "private provider detail",
        ),
        reference_id="run-123",
    )

    assert outcome.action == FeedbackAction.RECONCILE
    assert outcome.data_impact == DataImpact.UNCERTAIN
    assert outcome.reference_id == "run-123"
    assert "private provider detail" not in outcome.message
    assert outcome.code == TransferErrorCode.PUBLISH_UNCERTAIN


@pytest.mark.parametrize("code", list(TransferErrorCode))
def test_pipeline_feedback_covers_every_transfer_code_with_safe_action(code) -> None:
    outcome = pipeline_failure(code=code, reference_id="run-123")

    if code == TransferErrorCode.DIAGNOSTIC_FIXTURE_MISMATCH:
        assert outcome.code == FeedbackCode.INTERNAL_ERROR
        assert outcome.action == FeedbackAction.CONTACT_ADMIN
        assert not outcome.retryable
    else:
        assert outcome.code == code
    if code == TransferErrorCode.CANCELLED_BY_USER:
        assert outcome.action == FeedbackAction.NONE
        assert outcome.data_impact == DataImpact.UNCHANGED
    else:
        assert outcome.action_label
    assert outcome.title
    assert outcome.message
    assert outcome.reference_id == "run-123"
    if code in {
        TransferErrorCode.PARTIAL_WRITE,
        TransferErrorCode.PUBLISH_UNCERTAIN,
        TransferErrorCode.WORKER_LOST,
        TransferErrorCode.VERIFICATION_FAILED,
    }:
        assert outcome.action == FeedbackAction.RECONCILE
        assert outcome.data_impact == DataImpact.UNCERTAIN


@pytest.mark.parametrize(
    ("reason", "code", "action", "retryable", "detail"),
    [
        (
            "internal_error",
            FeedbackCode.CONNECTION_INVALID,
            FeedbackAction.CONTACT_ADMIN,
            False,
            "administrator",
        ),
        (
            "future_connection_failure",
            FeedbackCode.CONNECTION_INVALID,
            FeedbackAction.CONTACT_ADMIN,
            False,
            "administrator",
        ),
        (
            "connection_authentication_failed",
            FeedbackCode.CONNECTION_AUTHENTICATION_FAILED,
            FeedbackAction.RECONFIGURE,
            False,
            "rejected",
        ),
        (
            TransferErrorCode.CONNECTION_TIMEOUT,
            FeedbackCode.CONNECTION_TIMEOUT,
            FeedbackAction.RETRY,
            True,
            "",
        ),
    ],
)
def test_connection_failure_returns_safe_recovery_guidance(
    reason, code, action, retryable, detail
) -> None:
    outcome = connection_failure(reason, reference_id="req-123", message="provider detail")
    assert outcome.code == code
    assert outcome.action == action
    assert outcome.retryable is retryable
    assert outcome.reference_id == "req-123"
    assert "provider detail" not in outcome.message
    if detail:
        assert detail in f"{outcome.title} {outcome.message}".casefold()


@pytest.mark.parametrize(
    ("arguments", "message", "action_label"),
    [
        (
            {"operation": "pipeline_csv_inspection", "reason": "Duplicate header"},
            "must be unique",
            "Review route",
        ),
        (
            {
                "operation": "pipeline_csv_inspection",
                "reason": "CSV column names must not contain control characters.",
            },
            "control characters",
            "Review route",
        ),
        (
            {"operation": "pipeline_csv_inspection", "reason": "parse error"},
            "could not be inspected",
            "Review route",
        ),
        (
            {"operation": "pipeline_dataset_create", "reason": "Permission denied"},
            "cannot create a dataset",
            "Review connection",
        ),
        (
            {"operation": "pipeline_dataset_create", "reason": "Enter a valid Foundry folder RID."},
            "valid Foundry folder RID",
            "Review connection",
        ),
        (
            {"operation": "pipeline_dataset_create", "reason": "timeout"},
            "could not be created",
            "Review connection",
        ),
        (
            {"reason": "Record reconciliation review before retrying."},
            "record reconciliation review",
            "Review destination",
        ),
        (
            {"reason": "Cannot store the CSV decimal without rounding."},
            "all CSV decimal places",
            "Review route",
        ),
        (
            {"reason": "Cannot store the source decimal without rounding."},
            "all source decimal places",
            "Review route",
        ),
        (
            {"reason": "Cannot safely store the selected decimal cast."},
            "different cast type",
            "Review route",
        ),
        (
            {"reason": "That saved pipeline's destination writer is not enabled."},
            "destination",
            "Review route",
        ),
        ({"reason": "The writer is not enabled."}, "not enabled for writes", "Review route"),
        ({"reason": "Unsupported provider"}, "route is not supported", "Review route"),
        ({"reason": "A pipeline is required."}, "Select or save a pipeline", "Review route"),
        (
            {"reason": "Choose a destination different from the source object."},
            "different from the source",
            "Review route",
        ),
        ({"reason": "Missing credential"}, "Configure and validate", "Review connection"),
        ({"reason": "The upload is missing."}, "Upload and inspect it again", "Review source"),
        ({"reason": "Source not found"}, "source object is not available", "Review source"),
        (
            {"reason": "Destination not found"},
            "destination object is not available",
            "Review destination",
        ),
        ({"reason": "Upsert needs a unique key"}, "write policy is not valid", "Review route"),
        ({"reason_code": "source_permission_denied"}, "cannot read", "Review connection"),
        (
            {"reason_code": "sensitive_data_guardrail_blocked"},
            "table-level sensitivity marking",
            "Review source",
        ),
        ({"reason_code": "source_limit_exceeded"}, "source limit", "Review source"),
        ({"reason_code": "run_timeout"}, "exceeded its time limit", "Review source"),
        (
            {"reason_code": "destination_permission_denied"},
            "cannot prepare the selected write target",
            "Review connection",
        ),
        ({"reason_code": "invalid_upsert_key"}, "no longer matches", "Review route"),
        ({"reason_code": "destination_schema_incompatible"}, "not compatible", "Review route"),
        ({"reason_code": "destination_precision"}, "precision and scale", "Review destination"),
        ({"reason_code": "unsupported_conversion"}, "cannot be transferred safely", "Review route"),
        ({}, "route is not ready to run", "Review route"),
    ],
)
def test_preflight_feedback_gives_guidance_for_each_reason(
    arguments, message: str, action_label: str
) -> None:
    outcome = preflight_failure(**arguments, reference_id="preflight-ref")

    assert outcome.code == FeedbackCode.PIPELINE_PREFLIGHT_INVALID
    assert message in outcome.message
    assert outcome.action_label == action_label
    if action_label == "Review route":
        assert outcome.action == FeedbackAction.RECONFIGURE
    assert outcome.reference_id == "preflight-ref"


def test_dataset_creation_feedback_warns_when_connection_changes_mid_request() -> None:
    outcome = preflight_failure(
        reason=(
            "The saved connection changed while the dataset was being created. The remote "
            "dataset may exist, but it was not added to this account."
        ),
        operation="pipeline_dataset_create",
        reference_id="dataset-generation-test",
    )

    assert "remote dataset may exist" in outcome.message.casefold()
    assert "check foundry before retrying" in outcome.message.casefold()


def test_safe_formatter_redacts_sensitive_message_and_emits_json() -> None:
    record = logging.LogRecord(
        "test",
        logging.ERROR,
        __file__,
        1,
        "request failed password=super-secret",
        (),
        None,
    )
    record.request_id = "req-123"
    record.event = "auth.login.failed"
    record.error_code = "auth_invalid"

    rendered = SafeFormatter(json_mode=True).format(record)
    payload = json.loads(rendered)

    assert payload["request_id"] == "req-123"
    assert payload["event"] == "auth.login.failed"
    assert "super-secret" not in rendered
    assert "[redacted]" in rendered


def test_safe_formatter_recursively_redacts_structured_diagnostic_values() -> None:
    record = logging.LogRecord("test", logging.ERROR, __file__, 1, "event", (), None)
    record.event = "pipeline.run.failed"
    record.cause = {
        "password": "CANARY_PASSWORD",
        "nested": [{"private_key": "CANARY_KEY"}],
    }

    rendered = SafeFormatter(json_mode=True).format(record)

    assert "CANARY_PASSWORD" not in rendered
    assert "CANARY_KEY" not in rendered
    assert json.loads(rendered)["cause"] == {
        "password": "[redacted]",
        "nested": [{"private_key": "[redacted]"}],
    }


def test_log_event_redacts_nested_diagnostic_values_before_formatting(caplog) -> None:
    from app.logging_config import log_event

    logger = logging.getLogger("structured-feedback-test")
    with caplog.at_level(logging.INFO):
        log_event(
            logger,
            "pipeline.run.failed",
            outcome="failed",
            reference_id="ref-1",
            run_id="run-1",
            user_id="user-1",
            attempt=1,
            operation="transfer",
            stage="verify",
            error_code="internal_error",
            retryable=False,
            data_impact="uncertain",
            cause={"password": "CANARY_PASSWORD", "nested": [{"token": "CANARY_TOKEN"}]},
        )

    rendered = SafeFormatter(json_mode=True).format(caplog.records[-1])

    assert "CANARY_PASSWORD" not in rendered
    assert "CANARY_TOKEN" not in rendered


def test_redaction_covers_api_keys_dsn_variants_and_nested_sequences() -> None:
    rendered = redact_text(
        "api_key=CANARY_API access_key=CANARY_ACCESS "
        "mongodb://user:CANARY_MONGO@host/db "
        "mysql://user:CANARY_MYSQL@host/db "
        "https://user:CANARY_URL@host/?api_key=CANARY_QUERY"
    )
    for canary in (
        "CANARY_API",
        "CANARY_ACCESS",
        "CANARY_MONGO",
        "CANARY_MYSQL",
        "CANARY_URL",
        "CANARY_QUERY",
    ):
        assert canary not in rendered
    mapped = redact_mapping({"api_key": "CANARY_API", "nested": [{"private_key": "CANARY_KEY"}]})
    assert mapped["api_key"] == "[redacted]"
    assert mapped["nested"][0]["private_key"] == "[redacted]"


def test_redaction_removes_basic_auth_and_header_values() -> None:
    rendered = redact_text(
        "Authorization: Basic dXNlcjpwYXNz\n"
        "Proxy-Authorization: Basic cHJveHk6cGFzcw==\n"
        "X-Api-Key: CANARY_KEY"
    )

    assert "dXNlcjpwYXNz" not in rendered
    assert "cHJveHk6cGFzcw==" not in rendered
    assert "CANARY_KEY" not in rendered
    assert rendered.count("[redacted]") == 3


def test_redaction_covers_compound_secret_keys_and_quoted_values() -> None:
    rendered = redact_text(
        'access_token=ACCESS refresh_token=REFRESH password="alpha beta" Cookie: session=COOKIE'
    )
    mapped = redact_mapping(
        {
            "access_token": "ACCESS",
            "refresh_token": "REFRESH",
            "session_cookie": "COOKIE",
            "api_token": "API_TOKEN",
        }
    )

    for canary in ("ACCESS", "REFRESH", "alpha beta", "COOKIE"):
        assert canary not in rendered
    assert all(value == "[redacted]" for value in mapped.values())


def test_redaction_covers_compound_secret_text_values() -> None:
    rendered = redact_text(
        'secret_token=CANARY_SECRET private_token="CANARY_PRIVATE" '
        "api_secret: CANARY_API credential_token=CANARY_CREDENTIAL "
        '"secret_token": "CANARY_JSON"'
    )

    for canary in (
        "CANARY_SECRET",
        "CANARY_PRIVATE",
        "CANARY_API",
        "CANARY_CREDENTIAL",
        "CANARY_JSON",
    ):
        assert canary not in rendered


@pytest.mark.parametrize(
    ("column", "facts", "stage", "expected"),
    [
        (None, {"data_impact": "uncertain"}, "loading", DataImpact.UNCERTAIN),
        (DataImpact.UNCERTAIN, {"data_impact": "unchanged"}, "transfer", DataImpact.UNCERTAIN),
        (None, {}, "failed", DataImpact.UNCERTAIN),
        (None, {"data_impact": "unchanged"}, "failed", DataImpact.UNCHANGED),
    ],
)
def test_failed_run_keeps_persisted_and_legacy_safety_evidence_separate(
    column, facts, stage, expected
) -> None:
    run = PipelineRun(
        status="failed",
        stage=stage,
        loaded_rows=0,
        data_impact=column,
        verification_json=json.dumps(facts),
    )
    assert run_data_impact(run) == expected
    dto = _run_dto(run)
    assert dto["data_impact"] == (column or "")
    assert dto["verification"] == facts
    assert dto["loaded_rows"] == "0"


def test_unknown_pipeline_feedback_fails_closed_to_reconciliation() -> None:
    outcome = pipeline_failure(
        code="future_provider_failure",
        reference_id="run-unknown",
        data_impact=DataImpact.UNCHANGED,
    )

    assert outcome.action == FeedbackAction.CONTACT_ADMIN
    assert outcome.retryable is False
    assert outcome.code == FeedbackCode.INTERNAL_ERROR
    assert outcome.reference_id == "run-unknown"
    assert outcome.data_impact == DataImpact.UNCERTAIN


@pytest.mark.parametrize(
    ("retryable", "impact", "action"),
    [
        (None, DataImpact.NOT_APPLICABLE, FeedbackAction.RETRY),
        (False, DataImpact.UNCHANGED, FeedbackAction.CONTACT_ADMIN),
        (True, DataImpact.UNCERTAIN, FeedbackAction.RECONCILE),
    ],
)
def test_timeout_guidance_respects_durable_safety_facts(retryable, impact, action) -> None:
    outcome = pipeline_failure(
        code=TransferErrorCode.RUN_TIMEOUT,
        reference_id="run-timeout",
        retryable=retryable,
        data_impact=impact,
    )
    assert outcome.action == action
    assert outcome.retryable is (action == FeedbackAction.RETRY)
    assert outcome.reference_id == "run-timeout"


def test_connection_health_incomplete_after_a_test_shows_provider_guidance() -> None:
    outcome = connection_outcome(
        SimpleNamespace(
            validation_status="untested",
            validation_code="connection_test_incomplete",
            validation_reference="connection-123",
            validation_message="Provide a default dataset RID to verify access.",
            validated_at="2026-09-22T00:00:00",
        )
    )

    assert outcome is not None
    assert outcome.code == "connection_test_incomplete"
    assert "default dataset RID" in outcome.message
    assert outcome.action == FeedbackAction.RECONFIGURE
    assert outcome.reference_id == "connection-123"
    assert connection_outcome(None) is None


def test_log_event_rejects_untrusted_correlation_formats(caplog) -> None:
    logger = logging.getLogger("feedback-test")

    from app.logging_config import log_event

    with caplog.at_level(logging.INFO):
        with pytest.raises(ValueError, match="Unknown structured diagnostic event"):
            log_event(logger, "test.invalid.fields", outcome="failed")
        log_event(
            logger,
            "connection.test.failed",
            outcome="failed",
            error_code="internal_error",
            reference_id="not safe\nvalue",
            provider="postgres",
            operation="test_connection",
            retryable=False,
            duration_ms=1,
            provider_correlation_id="provider-secret/with spaces",
            sqlstate="1234",
        )

    record = caplog.records[-1]
    assert record.reference_id == "[invalid]"
    assert record.provider_correlation_id == "[invalid]"
    assert record.sqlstate == "[invalid]"


@pytest.mark.parametrize(
    "fields",
    [
        {"event": "pipeline.run.failed", "outcome": "uncertain"},
        {
            "event": "connection.test.failed",
            "outcome": "failed",
            "error_code": "connection_timeout",
            "reference_id": "ref-1",
            "provider": "postgres",
            "operation": "test_connection",
            "http_status": 504,
            "duration_ms": 123,
            "retry_after_seconds": 5,
        },
    ],
    ids=["minimal", "diagnostics"],
)
def test_text_and_json_log_fields_agree(fields) -> None:
    record = logging.LogRecord("test", logging.WARNING, __file__, 1, "event", (), None)
    record.request_id = "req-1"
    for key, value in fields.items():
        setattr(record, key, value)
    rendered = SafeFormatter(json_mode=False).format(record)
    payload = json.loads(SafeFormatter(json_mode=True).format(record))
    for key, value in fields.items():
        assert payload[key] == value
        assert f"{key}={value}" in rendered


def test_diagnostic_contract_rejects_missing_duration_and_assigns_level(caplog) -> None:
    logger = logging.getLogger("feedback-contract-test")

    with caplog.at_level(logging.INFO):
        from app.logging_config import log_event

        with pytest.raises(ValueError, match="duration_ms"):
            log_event(
                logger,
                "connection.test.failed",
                outcome="failed",
                error_code="internal_error",
                reference_id="ref-1",
                provider="postgres",
                operation="test_connection",
                retryable=False,
            )
        log_event(
            logger,
            "connection.test.failed",
            outcome="failed",
            error_code="internal_error",
            reference_id="ref-1",
            provider="postgres",
            operation="test_connection",
            retryable=False,
            duration_ms=25,
        )
        log_event(
            logger,
            "connection.test.completed",
            outcome="incomplete",
            reference_id="ref-2",
            provider="mss",
            operation="test_connection",
            duration_ms=40,
        )

    failed, incomplete = caplog.records[-2:]
    assert failed.duration_ms == 25
    assert incomplete.levelno == logging.INFO


def test_diagnostic_event_registry_matches_application_and_documentation() -> None:
    root = Path(__file__).resolve().parents[1]
    registered = set(_EVENT_REQUIRED_FIELDS)
    assert registered == set(_EVENT_OUTCOMES)

    dictionary = (root / "docs/diagnostics-event-dictionary.md").read_text()
    documented = {
        match.group(1)
        for match in re.finditer(r"^\| `([a-z][a-z0-9_.]+)` \|", dictionary, re.MULTILINE)
    }
    assert documented == registered

    emitted: set[str] = set()
    for path in (root / "app").rglob("*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "log_event"
                and len(node.args) > 1
                and isinstance(node.args[1], ast.Constant)
                and isinstance(node.args[1].value, str)
            ):
                emitted.add(node.args[1].value)
    assert emitted == registered


@pytest.mark.parametrize(
    ("facts", "impact", "title"),
    [
        ({"verification_level": "local_manifest"}, DataImpact.CHANGED, "Transfer completed."),
        ({}, DataImpact.CHANGED, "Transfer completed."),
        (
            {"verification_level": "exact"},
            DataImpact.VERIFIED,
            "Transfer completed and was verified.",
        ),
    ],
)
def test_success_claims_exact_verification_only_with_evidence(facts, impact, title) -> None:
    run = PipelineRun(
        id="run-123", status="succeeded", verification_json=json.dumps(facts), data_impact=None
    )
    dto = _run_dto(run)
    assert dto["verification"] == facts
    assert dto["data_impact"] == ""
    outcome = run_outcome(run)
    assert outcome is not None
    assert outcome.reference_id == dto["id"]
    assert outcome.title == title
    assert outcome.data_impact == impact
    if impact != DataImpact.VERIFIED:
        assert "exact destination comparison" in outcome.message
