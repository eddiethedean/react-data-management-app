# Data Mover: Expand route and write mode coverage

Jira story [CDO-5058](https://idstjira.socom.mil/jira/browse/CDO-5058) · Story **LD-6** · [Diagnostics epic](live-deployment-diagnostics-epic.md) ·
[Implementation plan](../plans/live-deployment-diagnostics.md#data-mover-expand-route-and-write-mode-coverage-ld-6)

## Why run route diagnostics?

A successful connection check or one CSV-to-PostgreSQL smoke transfer does not establish that
every direction or write policy works on Posit Connect. Route diagnostics exercise the normal
pipeline with your saved connections and a fixed synthetic fixture in the deployment.
They compare the resulting data independently and track each scratch resource's disposition.
The support report helps developers distinguish destination permissions, source fixture drift,
write-policy behavior, compute readiness, verification and cleanup without NIPR access.

## Before you start

1. Save and test your connections in **Connections** and run **Admin → Diagnostics → Run
   connection checks**. A connection check is separate from a route transfer.
2. Ask the deployment operator to configure the [route matrix approvals](../configuration.md#configure-route-and-write-mode-diagnostics).
   These must identify exact approved endpoints, scratch schemas or datasets, applicable
   write modes, and row/byte budgets. Configure remote source fixtures separately from
   destinations. Never approve a production object or the Data Mover application database.
3. Prepare the [synthetic remote fixture](#prepare-the-remote-source-fixtures) for each
   remote source you want to test. For Foundry destinations, prepare a distinct, unchanged
   sibling fixture in each approved scratch dataset and branch. For Databricks, a dedicated
   approved staging namespace, ready approved compute, and the existing provider gates
   are also required.
4. Decide whether you permit this specific run to start approved stopped Databricks compute
   and whether you want optional Foundry dataset creation. These choices can incur provider
   costs or leave resources for manual cleanup. No compute is stopped by Data Mover.

## Choose coverage

| Coverage | What it attempts |
| --- | --- |
| **CSV fan-out** | One representative route from the built-in CSV to PostgreSQL create, MSS and MCS-COP committed file replace, and Databricks create. |
| **Remote source verification** | Each of PostgreSQL, MSS, MCS-COP, and Databricks as an independently approved synthetic source to the explicitly selected reference destination, using its representative policy. No other sink is substituted. |
| **Full route and write mode coverage** | All 20 directed pairs and 55 defined route/write-policy cases before capability, credential and approval checks. Use the optional case subset to diagnose specific policies within the deadline. |

CSV is source-only. The matrix includes same-provider directions, but source and generated
destination must be different objects. It shows why unavailable routes are blocked or
disabled; cases outside your selection are marked as such. Optional MSS and MCS-COP
dataset creation cases are separate from the 55 route cases.

## Preview, accept and run

1. Open **Admin → Diagnostics → Route and write mode diagnostics**. Choose the coverage
   option, a reference destination if applicable, and optionally a smaller case subset.
   The browser shows only compatible cases for the chosen coverage and reference destination;
   switching coverage clears incompatible selections. Choose **All compatible cases** or
   **Only checked cases** explicitly. If a chosen subset becomes empty, select a compatible
   case or explicitly switch to all cases before previewing again. A rejected selection
   returns to Diagnostics with the compatible draft, an inline correction message, and a
   support reference.
   Select **Allow starting approved stopped Databricks compute for this plan** only if
   authorized. Choose either separate dataset creation checkbox only if the operator has
   approved the specific parent folder.
2. Select **Preview route matrix**. Under **Review route plan**, inspect the bound and
   unavailable cases, generated targets, seed requirements, row and byte limits, cleanup
   and startup consent. Bound means that the saved connection and operator mapping match;
   exact provider/fixture preflight is still required at launch. Preview does not write,
   seed, create a dataset or start compute.
3. Select **Accept route plan**. This is still non-mutating. The plan expires 20 minutes
   after preview; if connections, approval or gates change, create and accept a new plan.
4. Select **Run accepted route matrix**. The app uses the normal queue and runs one child
   phase at a time. Repeat submissions open the original suite. There can be only one
   active diagnostic suite in the deployment.
5. Review progress. When Databricks is stopped and both the plan and saved connection
   allow start under the deployment's verified startup contract, the app reports
   **starting**, waits for compute and SQL catalog availability, and only then checks the
   approved target/staging and runs the pipeline. Stopped or failed compute without
   authorization blocks dependent cases; unrelated cases can proceed.
6. Reopen the original suite from **Recent diagnostic runs** even after a refresh or
   restart. Each seeded policy must first create and verify its own synthetic baseline.
   If the seed does not verify, that write is blocked, not passed. The suite's 30-minute
   deadline is not extended for full coverage. Re-preview a smaller subset for remaining
   cases. Cancel to stop new work and request cancellation of an active child;
   review any resource holds before running again.

The following desktop captures show an isolated demo selection: PostgreSQL append is bound
and MSS replace is blocked because there is no matching scratch approval. They do not depict
NIPR or live provider access.

![Accepted route plan showing the selected and unavailable cases](../screenshots/diagnostic-matrix-preview-dark.png)

[Light plan](../screenshots/diagnostic-matrix-preview-light.png) ·
[Capture metadata](../screenshots/diagnostic-matrix-capture.json).

## What is verified?

Each policy gets a new generated scratch target, never an existing operational table or
file. The canonical input contains six rows. Readback checks the independently specified
expected schema and typed values, not just the pipeline's success status or total rows.

| Destination policy | Expected final data |
| --- | --- |
| PostgreSQL create | Six canonical rows in a newly created table. |
| PostgreSQL append | Eight rows: six canonical rows plus two disjoint seed rows. |
| PostgreSQL upsert (update) | Seven rows: conflicting keys updated, four new keys inserted, and one nonconflicting seed row retained. |
| PostgreSQL upsert (ignore) | Seven rows: original conflicting seed values retained, four new keys inserted, and one nonconflicting seed row retained. |
| PostgreSQL compatible replace | Six canonical rows; obsolete seed rows absent and the existing compatible key/schema retained. |
| PostgreSQL recreate schema | Six canonical rows and the expected key/schema; deliberately incompatible obsolete seed column removed. Requires explicit recreate approval. |
| MSS and MCS-COP committed file replace | Six canonical rows in the exact generated Parquet path; the independent approved sibling file is byte-for-byte unchanged. A legacy preview upload does not qualify. |
| Databricks create | Six canonical rows in a new Delta table. |
| Databricks append | Eight rows, including both unchanged disjoint seed rows. |
| Databricks replace | Six canonical rows, with obsolete seed rows removed. |

Optional Foundry dataset creation verifies the provider creation receipt for an independently
approved parent folder and generated name. The parent receipt is reported as unavailable if
the provider does not return it; a contradictory or ambiguous receipt requires reconciliation.
Diagnostic dataset receipts are not saved as ordinary pipeline destinations.

## Prepare the remote source fixtures

Download the same versioned, entirely synthetic fixture used by the built-in CSV:

- [ld6-synthetic-v1.csv](../../artifacts/diagnostics/ld6-synthetic-v1.csv)
- [ld6-synthetic-v1.parquet](../../artifacts/diagnostics/ld6-synthetic-v1.parquet), with the
  exact integer, string, fixed-scale decimal, boolean and nullable text schema.

Use your organization's approved data-loading workflow to prepare each fixture **outside**
the diagnostic suite, in a dedicated test-only object. Do not point an approval at data with
a similar schema or at a wildcard selection. The suite does not create or update source
fixtures. The values, including nulls and decimal scale, must match exactly.

| Column (in this order) | Required type | Notes |
| --- | --- | --- |
| id | signed 64-bit integer (BIGINT) | Unique keys 1–6; use a primary key for PostgreSQL if possible. |
| label | text/string | |
| units | signed 64-bit integer (BIGINT) | Includes zero and a negative value. |
| amount | fixed-scale DECIMAL(5,2) / NUMERIC(5,2) | Do not infer floating point. |
| active | boolean | |
| note | nullable text/string | Empty CSV fields must become null, not empty strings. |

For PostgreSQL and Databricks, import the fixture into an existing, approved dedicated
test table with those types. For MSS and MCS-COP, use the Parquet file in the exact
approved dataset, branch and source path. For each Foundry destination also place a
separate synthetic sibling Parquet file in the approved scratch destination dataset/branch.
Use a different path from the source fixture. The operator must record both exact selectors
in the approval manifest. The saved connection needs access to read the approved fixture.
Approval limits must cover the complete typed fixture, including the retained rows in
append and upsert cases, and the encoded diagnostic Parquet file for Foundry destinations.
The actual extracted data is checked before the normal worker starts destination loading;
a changed source or source permission error cannot authorize a new scratch write.

## Review outcomes and resolve resource holds

A passed child alone is not a passed route. Look for **verified** readback, expected versus
observed rows, schema/value comparison, and the independent resource state. A failed seed
blocks its corresponding route. A missing receipt or uncertain publication stops further
mutating cases and retains the exact scratch obligation for review, even across a
supervisor restart. If publication identity is confirmed but a subsequent readback fails,
the route remains unverified; the report records why, and the target retains its cleanup
obligation. Cancellation or expiry stops new diagnostic readback requests.

- **PostgreSQL:** identity-checked automatic cleanup is available with that approval.
  Otherwise remove the confirmed scratch object manually. If a later phase is blocked while
  its seed remains, the seed still requires cleanup. Use **Retry safe PostgreSQL cleanup**
  when offered after the suite has finished.
- **MSS and MCS-COP:** cleanup of generated files and datasets is manual. Never delete
  the existing source or sibling. Review the exact path or dataset receipt; verify it
  against the approved parent/branch before removal. If the receipt is ambiguous, contact
  the operator rather than guessing which resource was created.
- **Databricks:** the normal publication workflow tracks private staging cleanup; that
  does not remove the diagnostic Delta target. Review both staging status and the
  manual target cleanup obligation. A later support report reflects the durable staging
  recovery status. Recovery does not start compute on behalf of an expired diagnostic
  plan; if the staging namespace changed, recovery remains pending rather than deleting
  from the new namespace. Do not stop compute or remove unrelated tables.
- For uncertain publication, open the verified child run from the terminal run and record
  reconciliation review according to the [worker runbook](../runbooks/pipeline-worker.md#reconciliation-review).
  Only after the authorized operator has verified and completed cleanup (or confirmed
  absence) may they select **Confirm cleanup and release target**.

Foundry and Databricks checks revalidate their exact scratch identities at their normal
provider publication boundaries. The deployment operator must reserve these dedicated
scratch namespaces for diagnostic use; the provider's ordinary publication contract is
not a general lock against external writers. Never allow unrelated jobs to target these
names or reuse generated scratch paths.

![Demo case results showing the verified seed, eight-row append and unavailable MSS case](../screenshots/diagnostic-matrix-checks-light.png)

[Dark checks](../screenshots/diagnostic-matrix-checks-dark.png).

## Share the report

After the suite finishes, **Support report** shows the canonical sanitized plain-text
version. Copy or download it through the [support report workflow](live-deployment-diagnostics-support-report.md).
It identifies route and seed phases, build, suite/fixture version, live/demo mode, check
outcomes, safe child references, readback facts, optional dataset receipts (without RID),
staging and target cleanup. A blocked target preflight identifies the failed stage and
a safe reason code when available. It omits actual endpoint names, credentials, source or target
locators, raw provider messages and fixture rows. Share through the approved support channel.

[Light support report](../screenshots/diagnostic-matrix-result-light.png) ·
[Dark support report](../screenshots/diagnostic-matrix-result-dark.png).

## Acceptance evidence

The catalog and tests exercise all 55 route/policy cases in the isolated demo, including
independent provider slots and optional creation. All six PostgreSQL policies are also
exercised against disposable PostgreSQL, with independently checked typed readback and
identity-conditional cleanup. Isolated provider transport tests supplement these results.
A demo, emulator or transport result is **not** proof that a real live route works on the
NIPR deployment. Record actual selected case/phase outcomes, any unexecuted cases, and
cleanup separately; NIPR live acceptance is pending until an authorized operator runs the
approved matrix on Posit Connect.
