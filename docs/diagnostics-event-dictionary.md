# Diagnostics event dictionary

Data Mover emits two projections of an operation: safe user feedback in the browser and an
allowlisted structured event for operators. Set `LOG_FORMAT=json` for ingestion and use
`LOG_LEVEL=INFO` in normal production operation. The application redacts rendered messages,
rejects malformed correlation fields before they reach the formatter, and validates that every
event is registered with an allowed outcome and its required fields. Missing fields do not receive
placeholder values.

## Event contract

| Event | Level | Required fields | Optional fields | Traceback |
|---|---|---|---|---|
| `http.request.completed` | INFO or ERROR by response status | `event`, `outcome`, `request_id`, `reference_id`, `method`, `path`, `status`, `duration_ms` | `user_id`, `run_id`, `error_code`, `exception_type`, `validation_error_count`, `validation_error_types`, `validation_missing_fields` | No |
| `http.request.failed` | ERROR | `event`, `outcome`, `request_id`, `reference_id`, `method`, `path`, `status`, `duration_ms`, `exception_type`, `traceback` | `run_id` | Yes, redacted |
| `pipeline.run.unexpected_failure` | ERROR | `event`, `outcome`, `reference_id`, `run_id`, `user_id`, `operation`, `exception_type`, `traceback` | None | Yes, redacted |
| `auth.login.rejected` | ERROR | `event`, `outcome`, `error_code`, `reference_id`, `operation`, `exception_type` | `user_id` | No |
| `auth.login.completed` | INFO | `event`, `outcome`, `reference_id`, `user_id`, `operation` | None | No |
| `auth.federated.rejected` | ERROR | `event`, `outcome`, `error_code`, `reference_id`, `operation`, `exception_type` | `user_id` | No |
| `auth.federated.completed` | INFO | `event`, `outcome`, `reference_id`, `user_id`, `operation` | None | No |
| `auth.registration.rejected` | ERROR | `event`, `outcome`, `error_code`, `reference_id`, `operation`, `exception_type` | `user_id` | No |
| `auth.registration_verification.rejected` | ERROR | `event`, `outcome`, `error_code`, `reference_id`, `operation`, `exception_type` | `user_id` | No |
| `auth.invitation.rejected` | ERROR | `event`, `outcome`, `error_code`, `reference_id`, `operation`, `exception_type` | `user_id` | No |
| `auth.password_reset.rejected` | ERROR | `event`, `outcome`, `error_code`, `reference_id`, `operation`, `exception_type` | `user_id` | No |
| `security.rate_limited` | ERROR | `event`, `outcome`, `error_code`, `reference_id`, `operation`, `retryable`, `retry_after_seconds`, `limit_dimension` | `user_id` | No |
| `connection.test.completed` | INFO | `event`, `outcome`, `reference_id`, `provider`, `operation`, `duration_ms` | `user_id` | No |
| `connection.test.failed` | ERROR | `event`, `outcome`, `error_code`, `reference_id`, `provider`, `operation`, `retryable`, `duration_ms` | `http_status`, `provider_correlation_id`, `sqlstate`, `exception_type`, `traceback`, `user_id` | Unexpected traces are redacted |
| `diagnostic.matrix.preview_rejected` | ERROR | `event`, `outcome`, `reference_id`, `error_code`, `exception_type`, `operation` | `user_id`, `http_status` | No |
| `diagnostic.check.failed` | ERROR | `event`, `outcome`, `reference_id`, `run_id`, `user_id`, `provider`, `operation`, `stage`, `error_code`, `exception_type` | `http_status`, `sqlstate`, `provider_correlation_id`, `traceback` | Redacted when available |
| `email.delivery.failed` | ERROR | `event`, `outcome`, `reference_id`, `operation`, `error_code`, `attempt`, `retryable`, `exception_type` | `smtp_status`, `traceback` | Redacted when available |
| `connection.save.failed` | ERROR | `event`, `outcome`, `error_code`, `reference_id`, `provider`, `operation`, `exception_type` | `user_id` | No |
| `connection.save_test.failed` | ERROR | `event`, `outcome`, `error_code`, `reference_id`, `provider`, `operation`, `exception_type` | `user_id` | No |
| `pipeline.preflight.rejected` | ERROR | `event`, `outcome`, `error_code`, `reference_id`, `operation`, `reason_code` | None | No |
| `pipeline.run.queued` | INFO | `event`, `outcome`, `reference_id`, `run_id`, `pipeline_id`, `user_id`, `attempt`, `operation`, `stage` | `provider` | No |
| `pipeline.run.blocked` | WARNING | `event`, `outcome`, `error_code`, `reference_id`, `run_id`, `user_id`, `attempt`, `operation`, `stage`, `data_impact`, `run_status`, `source_provider`, `destination_provider`, `finding_count` | `pipeline_id` | No |
| `pipeline.run.completed` | INFO | `event`, `outcome`, `reference_id`, `run_id`, `user_id`, `attempt`, `operation`, `stage`, `data_impact` | `pipeline_id`, `provider`, `duration_ms`, `run_status`, timestamps, source and destination providers, row and byte counts, verification details, reconciliation state | No |
| `pipeline.run.failed` | ERROR or WARNING when uncertain | `event`, `outcome`, `error_code`, `reference_id`, `run_id`, `user_id`, `attempt`, `operation`, `stage`, `retryable`, `data_impact` | `pipeline_id`, `provider`, `duration_ms`, `cause`, `run_status`, timestamps, source and destination providers, row and byte counts, verification details, reconciliation state, `provider_correlation_id`, `http_status`, `sqlstate`, `exception_type` | No |
| `pipeline.run.cancelled` | INFO or WARNING when uncertain | `event`, `outcome`, `reference_id`, `run_id`, `attempt`, `operation`, `stage`, `data_impact` | `pipeline_id`, `user_id`, `provider`, `duration_ms`, `cause` | No |
| `pipeline.lease.heartbeat_failed` | ERROR | `event`, `outcome`, `error_code`, `reference_id`, `run_id`, `operation`, `exception_type`, `traceback` | `user_id` | Yes, redacted |
| `feedback.mapping.unknown` | ERROR | `event`, `outcome`, `error_code`, `reference_id`, `operation` | `run_id` | No |

`pipeline.run.blocked` has the outcome `blocked`. Its payload records a safe finding count and
run/provider identifiers; it never includes matched source values. The event is emitted inside the
blocked-run transaction, which commits the blocked status, findings, and audit entry after the
structured event passes validation.

## Support searches

The [LD-4 support report](stories/live-deployment-diagnostics-support-report.md) is a
separate `report-v1` projection of persisted diagnostic evidence. It includes the
app-generated suite reference used as both `run_id` and `reference_id` on
`diagnostic.check.failed`, the fixed check/stage and error code, and available recognized
HTTP status and SQLSTATE. Those protocol facts are captured separately at check completion;
raw messages, upstream correlation IDs, tracebacks, user identifiers, locators, and
resource/credential bindings remain in deployment-only evidence and are not exported.
Verified child references correlate to the normal pipeline run events, including
`pipeline.run.failed`. For child failures, the report includes the stable failure code,
last safe stage, retry eligibility, and available structured protocol facts persisted at
failure time. Do not paste the internal structured log itself into a support report.

Search the structured stream by the value shown to the user:

```text
reference_id="<request-or-connection-reference>"
run_id="<run-reference>"
error_code="<stable-code>"
provider="<provider-name>"
data_impact="uncertain"
```

The browser-visible support reference is generated by the server and is separate from the optional
upstream `X-Request-ID` correlation value. References do not encode an email address, database key,
credential, trust decision, or sequential record number. Retain logs according to the deployment's approved
operational retention policy and restrict access to operators who need troubleshooting data.

Terminal pipeline audit entries include the account ID, run and pipeline IDs, attempt, timestamps,
duration, stage, source and destination provider names, row and byte totals, verification counts,
data impact, retry and reconciliation state, and redacted failure diagnostics. They omit connection
locators, schemas, row contents, and credentials.

## Transfer presentation and demo evidence

The live monitor's source/destination cards, stage percentage, loading packets, and terminal icons
project persisted run facts. Packet movement does not emit a separate transfer event or prove
that a remote destination committed. Use `pipeline.run.completed`, `pipeline.run.failed`,
`pipeline.run.cancelled`, the run review, and `data_impact` for operational evidence.

The [desktop screenshots](screenshots/README.md) use synthetic local providers, including Databricks.
A successful demo run or its audit event proves the local workflow only. Live Databricks startup,
metadata visibility, and publication/recovery require the separate [provider acceptance evidence](providers/databricks.md).
