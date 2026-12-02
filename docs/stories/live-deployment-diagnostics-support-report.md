# Data Mover: Copy a sanitized support report

Jira story [CDO-5047](https://idstjira.socom.mil/jira/browse/CDO-5047) · Story **LD-4** ·
Epic [CDO-5030](https://idstjira.socom.mil/jira/browse/CDO-5030) ·
[Issue export](../../artifacts/jira/data-mover-live-diagnostics-issues.csv)

## User story

As an administrator, I want to review and share a sanitized plain-text diagnostic report
so developers who cannot reach NIPR Posit Connect can help troubleshoot the deployment.

## Before sharing a report

1. Open **Connections** and save your own provider connections.
2. Open **Admin → Diagnostics** and select **Run connection checks** or launch the approved
   [CSV-to-PostgreSQL smoke transfer](live-deployment-diagnostics-postgresql-smoke-transfer.md).
   Wait for the suite to finish. You can leave the page and return to the same owned run in
   **Recent diagnostic runs**.
3. Review the result and any outstanding cleanup or reconciliation. A cancelled or interrupted
   run also becomes reportable when it reaches its terminal state.
4. Under **Support report**, read the visible, readonly text. Check the build, mode, result,
   fixed reason codes and run reference.
5. Choose **Copy report** to put the exact text on the clipboard. If clipboard access is
   unavailable, the application selects the report text for manual copying. You can also
   select the text without JavaScript, or choose **Download report** to save the same content
   in `data-mover-readiness-report.txt`.

Share only the reviewed report via the deployment's approved support channel. Data Mover does
not send the report to another system or person. Never add credentials, provider URLs, object
names, row data, screenshots of sensitive resource details or raw logs to it.

The following is an actual synthetic demo capture from December 2, 2026. The readonly
report includes additional check and cleanup details below the initial visible text.

![Support report preview in the light desktop theme](../screenshots/diagnostic-support-report-light.png)

[Dark desktop capture](../screenshots/diagnostic-support-report-dark.png) ·
[Capture metadata](../screenshots/diagnostic-support-report-capture.json).

## What the report tells you

Version `report-v1` records the original application build, suite version, live/demo mode,
app-generated run reference and UTC timing. Each recognized check lists its status, fixed reason
code, safe explanatory message, stage, timing and available structured protocol facts.
The report records named deployment gate values from the suite's submission, not current
environment settings. Read-only readiness results identify missing credentials, disabled
features, blocked prerequisites and failures separately. Databricks checks include the
recorded compute kind, initial and latest observed states, and startup outcome, including
when compute was already ready or could not be started.

When a diagnostic child run is recorded, the report also shows its verified linked reference,
route, status and stage, measured counts when available, verification outcome, destination
impact and reconciliation state. When a child fails, the report includes the fixed failure
code, last safe stage, retry eligibility and recorded HTTP or SQLSTATE facts when available.
While the suite is active, its checks display linked pipeline progress; the report itself
becomes available only after the suite finishes. An associated synthetic fixture is labeled only when it is linked to the
run. A successful pipeline transfer does not by itself prove that destination readback succeeded.
Cleanup state and outstanding target holds are described separately; exact provider resource
locations and identities remain visible only inside the authorized deployment UI.

Unrecognized, malformed or older evidence is represented by fixed unknown/unavailable values;
absence of a measured count is not treated as zero. Readiness-only runs explicitly show that no
linked diagnostic transfer was executed. If a dispatch or transfer attempt is recorded but its
child evidence is missing, the report marks the fixture, reconciliation total and any missing
cleanup evidence as unavailable or unknown instead of claiming no transfer or no outstanding
work. Cleanup totals cover all tracked resources even if the displayed detail is limited.
LD-5 (CDO-5054) now produces report evidence for the approved six-row CSV-to-PostgreSQL
smoke transfer. Reading, copying or downloading either kind of report does not launch
a transfer, test a connection or start compute.

Example (synthetic, abbreviated):

```text
Data Mover deployment readiness report
Report format: report-v1
Run reference: 2e80b463-ecfd-4cbe-957d-191dfae40d94
Application version: 011226.1
Suite version: readiness-v1
Fixture: not applicable (no linked transfer)
Mode: demo
Run status: completed_with_gaps
Results: 1 passed, 1 missing

Checks:
- Application database [deployment.database]: passed (code: database_accessible)
- PostgreSQL connection [postgres.connection]: missing (code: credentials_not_configured)

Diagnostic child outcomes:
No verified linked diagnostic transfers.
Unreviewed child reconciliations: 0

Cleanup and reconciliation:
Cleanup evidence: no tracked resources (not applicable)
```

## CSV-to-PostgreSQL smoke report example

The following invented, abbreviated demo report illustrates a successful pipeline write
whose independent readback detected a value mismatch. No provider names beyond the
registered provider type, raw values or object identities are included. This is an example
of expected report structure, not NIPR acceptance evidence.

```text
Data Mover deployment readiness report
Report format: report-v1
Run reference: 4f366bfb-15d3-4650-9855-bd5ab5c43a12
Application version: 021226.0
Suite version: csv-postgres-smoke-v1
Fixture: ld3-synthetic-v1 (version 1)
Mode: demo
Run status: completed_with_failures
Results: 5 passed, 1 failed

Checks:
- CSV to PostgreSQL smoke transfer [diagnostic.transfer.csv_postgres_smoke]: failed (code: transfer_verification_mismatch)

Diagnostic child outcomes:
- Child run reference: 6062f968-2164-4ae3-9eba-76dee09e50c1 (status: succeeded; destination impact: verified; verification: unverified)
  Scenario: csv-smoke-v1; fixture: ld3-synthetic-v1 (version 1)
  Source rows: 6; loaded rows: 6; expected rows: 6; observed destination rows: 6
  Diagnostic readback: mismatch; schema match: true; values match: false
  Readback reason: readback_value_mismatch
Unreviewed child reconciliations: 0

Cleanup and reconciliation:
Cleanup resources: 1; unresolved holds: 0
- diagnostic.transfer.csv_postgres_smoke; provider: postgres; resource state: removed; cleanup: removed; policy: automatic
```

The final suite status reflects the failed diagnostic verification even though the child
succeeded and cleanup completed. The child's destination impact of `verified` describes the
normal pipeline's own count-based reconciliation, not the independent typed smoke readback.
With a fully verified six-row result, the readback line
instead reports `verified` with matching schema and values. If manual cleanup remains
outstanding, the cleanup section records the hold separately. See the
[readback reason guide](../troubleshooting.md#diagnostic-smoke-readback-or-cleanup-incomplete)
for how to interpret mismatch, overflow, limit and incomplete evidence codes, and the
[cleanup workflow](live-deployment-diagnostics-postgresql-smoke-transfer.md#resolve-cleanup-and-reconciliation)
for resolving holds inside the deployment.

## Help developers locate the evidence

The owning administrator can follow **Review diagnostic child run** links when linked
pipeline execution evidence exists. These links are available inside the deployment only
and are not copied or downloaded. Other administrators and regular users cannot access
your report or its diagnostic child through these controls.

Give support the app-generated suite reference, the affected check code and its stage, and
the linked child-run reference if present. An authorized operator can use the reference in
**Admin → Audit log** or search the deployment logs by `run_id` and `reference_id`.
See the [event dictionary](../diagnostics-event-dictionary.md#support-searches).

Reopening a run after cleanup or reconciliation can show newer persisted results. Copy and
download return the same exact text for unchanged evidence; refresh and review the preview
again after an operator changes resource status.

## Acceptance

- Completed, failed, gap, cancelled and interrupted runs show a versioned readable report;
  active runs show progress until the report is available.
- Preview, copy, manual selection and download match for unchanged evidence, including with
  clipboard denial or without JavaScript.
- Sensitive submitted or provider data does not enter the report. Safe references still
  identify the corresponding run and check in the deployment.
- Child verification, destination impact and cleanup/reconciliation remain independent.
- The owner and active administrator role are required for report access and linked child
  navigation. Reading or exporting a report does not test connections, start compute,
  use saved credentials or run transfers.

Local synthetic demonstrations and regression tests validate the workflow. Actual operator
acceptance of report sharing on NIPR Posit Connect remains separate.

## Related pages

- [Diagnostics epic](live-deployment-diagnostics-epic.md)
- [Durable diagnostic execution](live-deployment-diagnostics-durable-execution.md)
- [Approve and isolate scratch resources](live-deployment-diagnostics-scratch-resources.md)
- [Run and verify the CSV to PostgreSQL smoke transfer (LD-5)](live-deployment-diagnostics-postgresql-smoke-transfer.md)
- [LD-4 implementation plan](../plans/live-deployment-diagnostics.md#data-mover-copy-a-sanitized-support-report-ld-4)
- [Troubleshooting](../troubleshooting.md)


## Route matrix evidence (LD-6)

A route matrix report identifies the fixed suite version, every selected and unselected
case, seed and operation child references, independent readback and expected/observed rows.
It also distinguishes Foundry sibling preservation and dataset parent receipt evidence,
Databricks staging settlement, and diagnostic target cleanup. Use the
[LD-6 route matrix guide](live-deployment-diagnostics-route-and-write-mode-coverage.md)
to interpret these outcomes. Provider locations, fixture contents, credentials, raw
responses and resource receipts remain internal; the copied report includes only
allowlisted outcome facts.
