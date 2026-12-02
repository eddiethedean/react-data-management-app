# Data Mover: Run and verify the CSV to PostgreSQL smoke transfer

Jira [CDO-5054](https://idstjira.socom.mil/jira/browse/CDO-5054) (LD-5) ·
[Diagnostics epic](live-deployment-diagnostics-epic.md) ·
[Implementation plan](../plans/live-deployment-diagnostics.md#data-mover-run-and-verify-the-csv-to-postgresql-smoke-transfer-ld-5)

## Why run this check?

A working connection does not prove that the pipeline can create a table, transfer data,
or preserve its values. This smoke test exercises the normal CSV and PostgreSQL pipeline
from the deployment with your own saved PostgreSQL connection. It uses only six built-in,
synthetic rows, never customer data or an uploaded file. It creates one uniquely named
table in an operator-approved existing scratch schema; it does not replace an existing table.

## Before you start

- Ask the deployment operator to configure a PostgreSQL scratch approval for your
  saved connection and a dedicated, existing scratch schema. See
  [diagnostic scratch approvals](../configuration.md#diagnostic-scratch-approvals).
- Open **Connections**, save and test your PostgreSQL destination, and ask the deployment
  operator to confirm the [PostgreSQL smoke transfer settings](../configuration.md#configure-the-postgresql-smoke-transfer),
  including the writer, private transfer storage and approved row/byte limits.
- The database role needs access to connect, USAGE and CREATE in the approved scratch
  schema, and permission to write, inspect, read and remove its own newly created
  tables. Automatic cleanup removes only a confirmed created scratch table; manual
  cleanup requires an authorized operator to remove it and record the disposition.
  Do not use the application database or an operational/production data schema.

## Run the smoke test

1. Open **Admin → Diagnostics**. Under **Preview an approved diagnostic target**,
   use the **Approved destination** selector to choose your PostgreSQL approval, then choose
   **Create preview**. If the page instead shows **Approved diagnostic scratch connections**
   with no mapping configured, ask the deployment operator to configure one before proceeding.
2. Review the fixed fixture, generated table, new-table-only write intent, limits, cleanup
   policy and read-only permission checks. Fix any blocked prerequisites and create a
   fresh preview when settings or saved credentials change. The deployment also rechecks
   that the destination is not its application database before writing or removing a table.
3. Choose **Accept this preview**. This does not write to PostgreSQL.
   The preview expires 15 minutes after creation; accept and launch it before the displayed
   expiry. If it expires before launch, create and accept a fresh preview.
4. Explicitly choose **Run CSV to PostgreSQL smoke transfer**. The app will queue one
   suite and its normal pipeline worker. A duplicate click opens the same suite.
   Only one diagnostic suite can be active in the deployment at a time; if the deployment is
   busy, wait for the existing suite to finish and use a current preview.
   **Run connection checks** is still available separately and does not launch this transfer.
   Once launched, the scratch target stays reserved throughout the active run, even if the
   original preview expires.
5. Watch the readiness checks, child run and its stages. You may close the page and
   reopen the suite from **Recent diagnostic runs**. If you cancel, the app requests
   cancellation of the existing child, rather than starting another transfer.
6. Wait for the diagnostic suite (not just the pipeline child) to finish. Review the readback
   and cleanup outcomes independently. Open the linked pipeline run for in-deployment details;
   if a hold remains, follow the [cleanup and reconciliation procedure](#resolve-cleanup-and-reconciliation).
   A new attempt requires a new preview, not replaying the old scratch target.

The following captures are from the isolated desktop demo, not NIPR.

[Accepted preview and launch (dark)](../screenshots/diagnostic-smoke-preview-dark.png)

![Completed smoke transfer with verified readback and removed scratch table](../screenshots/diagnostic-smoke-result-light.png)

[Dark result](../screenshots/diagnostic-smoke-result-dark.png) ·
[Capture metadata](../screenshots/diagnostic-smoke-capture.json).

## Understand the result

| Outcome | Meaning |
| --- | --- |
| Verified with cleanup removed | All six expected typed rows, keys and schema matched; the approved automatic cleanup confirmed removal. |
| Verification mismatch | The pipeline may have succeeded, but rows were missing or extra, keys or values differed, or the schema did not match. Matching counts by themselves are insufficient. |
| Verification incomplete | The exact comparison could not finish, for example because read access was unavailable, the deployment readback limit was reached, or saved evidence was inconsistent. A successful write is not proof of readback. |
| Manual cleanup | The approved policy leaves the confirmed scratch table for an authorized operator to remove. A hold remains visible. |
| Cleanup or reconciliation required | Creation, identity, or cleanup could not be confirmed. Inspect the recorded resource and pipeline before resolving the hold. |
| Blocked or cancelled | A prerequisite or cancellation prevented completion. Review the measured destination impact; do not assume no change if publication was uncertain. |

The fixture covers unique integer keys, text, signed integers, fixed-scale decimals,
booleans and nullable notes. The application reads back the actual table under fixed limits
(including a stricter deployment-wide byte limit) and compares typed values independently
of order. It keeps transfer status, readback and cleanup separate; a verified result requires
consistent count, schema and value evidence. After a restart, diagnostics use the existing child
and stored evidence; they never automatically repeat a published write. Retained diagnostic
pipeline history remains restricted to its administrator owner even after the suite expires.

## Resolve cleanup and reconciliation

1. Reopen the finished suite in **Recent diagnostic runs**. The **Destination review**
   section appears when a scratch resource remains unresolved. Read the exact target,
   resource state and cleanup status there. While the suite is active, wait for settlement;
   the manual cleanup/release actions are intentionally unavailable.
2. If the approved policy is automatic and **Retry safe PostgreSQL cleanup** is shown,
   use it to retry cleanup of the confirmed resource. This action is offered only for
   eligible states (for example, interrupted cleanup). It still requires the current
   approval, saved credential revision and matching resource identity. Refresh the outcome.
   A changed approval or credential, uncertain identity, or reconciliation-required
   state may prevent this action; do not try to bypass those checks.
3. If manual cleanup was approved or safe retry cannot settle the resource, coordinate
   with the authorized deployment operator. Inspect the *exact* recorded scratch target
   and its publication evidence in the provider, and complete any required cleanup or
   confirm that the target is absent. Do not remove an unverified or unrelated object.
   If its identity or disposition cannot be established, leave the hold outstanding.
4. If the linked pipeline has an outstanding reconciliation requirement, follow
   **Review diagnostic child run**. Inspect its destination impact and evidence with the
   operator, then choose **Record reconciliation review** only after inspection. See the
   [pipeline reconciliation runbook](../runbooks/pipeline-worker.md#reconciliation-review).
   This records the review; it does not delete the scratch table or retry the transfer.
5. After confirming cleanup or absence and completing any required child reconciliation,
   return to **Destination review**, check the confirmation that you verified the exact
   target and completed cleanup or confirmed its absence, and select
   **Confirm cleanup and release target**. This records the operator's disposition and
   releases the hold; it is not itself a delete operation.
6. Reopen or refresh the suite and verify that the cleanup evidence is settled. A historical
   mismatch, gap or failed write remains part of the recorded outcome even if a later cleanup
   succeeds. Create a new preview for a new attempt. Never rerun the old diagnostic child.

## Share the result

From a completed run choose **Copy report** or **Download report**. Review the exact text
before sharing it through an approved support channel. The report includes the suite and
linked child references, application/mode, fixture ID/version, known stage and reason codes,
measured/expected counts, verification and cleanup status, and safe mismatch or limit reasons.
It excludes credentials, database and table names, object identities, raw rows and provider
messages. See the [synthetic smoke report example](live-deployment-diagnostics-support-report.md#csv-to-postgresql-smoke-report-example)
and [readback reason guide](../troubleshooting.md#diagnostic-smoke-readback-or-cleanup-incomplete).

## Acceptance and boundaries

CDO-5054 implements only the fixed CSV-to-new-PostgreSQL-table smoke case. Other route
directions and existing-table write policies are available through the [LD-6 route matrix](live-deployment-diagnostics-route-and-write-mode-coverage.md); the full data integrity matrix remains planned
in later stories. Local demo and disposable real PostgreSQL test results are development
evidence, not proof of NIPR reachability. An authorized NIPR Posit Connect operator must
run this approved scenario, reopen its results, confirm cleanup and share the sanitized
report to complete live acceptance. Record unavailable access or permission as pending.
