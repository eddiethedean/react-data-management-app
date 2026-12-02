# Data Mover: Copy a sanitized support report

Jira story [CDO-5047](https://idstjira.socom.mil/jira/browse/CDO-5047) · Story **LD-4** ·
Epic [CDO-5030](https://idstjira.socom.mil/jira/browse/CDO-5030) ·
[Issue export](../../artifacts/jira/data-mover-live-diagnostics-issues.csv)

## User story

As an administrator, I want to review and share a sanitized plain-text diagnostic report
so developers who cannot reach NIPR Posit Connect can help troubleshoot the deployment.

## Before sharing a report

1. Open **Connections** and save your own provider connections.
2. Open **Admin → Diagnostics**, select **Run connection checks**, and wait for the run to
   finish. You can leave the page and return to the same owned run in **Recent diagnostic runs**.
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
The first live verified scratch transfer is delivered in LD-5; LD-4 does not launch any transfer
or start compute.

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
- [LD-4 implementation plan](../plans/live-deployment-diagnostics.md#data-mover-copy-a-sanitized-support-report-ld-4)
- [Troubleshooting](../troubleshooting.md)
