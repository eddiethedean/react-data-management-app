# Run deployment diagnostics

Administrators use **Diagnostics** to test readiness, verify approved synthetic transfers, and
share sanitized results. Connect and Workbench run suites through the same app process and database.
Only one suite can be active in a deployment at a time.

## Check readiness

1. Save and test your own provider connections in **Connections**.
2. Open **Diagnostics** and choose **Start readiness suite**. The suite checks the application
   database, transfer storage, schema, and provider access. Review the cost notice first. A saved
   Databricks connection that permits startup can start stopped compute and incur charges.
3. Open the suite by name in **Recent runs** to see its results. Check the outcome of each provider
   separately and correct missing permissions or settings before running again.

## Verify the CSV to PostgreSQL smoke transfer

Ask the deployment operator to set up an [approved PostgreSQL scratch destination](../configuration.md#configure-the-postgresql-smoke-transfer).
The approval must point to a dedicated schema on a separate endpoint from the application database.
The role must be able to create, write, inspect, read, and clean up its own scratch table according
to the approved policy. Use an existing dedicated test schema.

1. In **Diagnostics**, under **Preview one synthetic transfer**, choose an **Approved destination**
   and select **Create preview**.
2. Review the generated table name, fixture, limits, cleanup policy, and permission checks. Choose
   **Accept preview**, then **Run CSV to PostgreSQL smoke transfer** before the preview expires.
   The preview and acceptance steps are read-only. Launch creates a uniquely named scratch table
   from six built-in synthetic rows.
3. Reopen the suite from **Recent runs**. Wait for the suite to finish and check the child
   transfer, exact typed readback, and cleanup status independently. Expected and observed row
   counts should both be six, and the values and schema must match.
4. Resolve any outstanding resource hold before another attempt. Create a fresh preview for a
   new run.

A completed write can still have **Verification mismatch** or **Verification incomplete**. The
suite records the reason and the disposition of the scratch table.

## Verify routes and write policies

Set up the [route matrix approvals](../configuration.md#configure-route-and-write-mode-diagnostics)
and prepare the exact synthetic fixtures. Use dedicated test namespaces, separate source and
destination grants, and only the approved write modes. Foundry destinations also need the exact
synthetic sibling file and any separate parent-folder permission for provisioning. Databricks
destinations need approved staging and compute.

In **Diagnostics**, find **Plan synthetic routes and write modes**.

| Coverage | What it checks |
| --- | --- |
| **CSV fan-out** | Representative routes from the built-in CSV to the available destinations. |
| **Remote source verification** | Approved remote sources against the selected **Reference destination**. |
| **Full route and write mode coverage** | The route and policy matrix. Choose **Only checked cases** to limit the run. |

1. Select coverage and case scope. Grant Databricks startup or Foundry dataset creation consent
   only for resources approved for this run. Databricks startup may incur charges.
2. Select **Preview route plan**. Review the generated targets, limits, cleanup, and any blocked
   cases. The preview binds choices; provider preflight occurs at launch.
3. Select **Accept route plan**, then **Run accepted route matrix** before it expires. Open the
   suite from **Recent runs** to watch the persisted results.
4. Check seed verification, final readback, and cleanup for every selected case. A failed seed
   blocks its write. If publication is uncertain, review the recorded target before any new run.

### Prepare the remote source fixtures

Use the [synthetic CSV](../../artifacts/diagnostics/ld6-synthetic-v1.csv) or the
[typed Parquet fixture](../../artifacts/diagnostics/ld6-synthetic-v1.parquet). Place the fixture in
the exact approved table or file before running the suite. Keep column order, values, decimal
scale, and nulls unchanged.

| Column | Type |
| --- | --- |
| `id` | BIGINT, unique keys 1–6 |
| `label` | Text |
| `units` | BIGINT |
| `amount` | DECIMAL(5,2) |
| `active` | Boolean |
| `note` | Nullable text |

### Expected readback

| Policy | Expected result |
| --- | --- |
| PostgreSQL create or replace | Six fixture rows. Replace removes the seeded rows under the selected replacement policy. |
| PostgreSQL append | Eight rows, including the two seed rows. |
| PostgreSQL upsert | Seven rows. The selected key policy determines whether conflicting seed values are kept or updated. |
| MSS or MCS-COP replacement | Six typed rows in the generated Parquet file, with the approved sibling file unchanged. |
| Databricks create or replace | Six fixture rows, with the correct Delta version and staging evidence. |
| Databricks append | Eight rows, including the two seed rows. |

Use the recorded schema and value checks as well as the count. Review provider-specific cleanup
for every generated object.

## Resolve cleanup and reconciliation

1. Reopen the finished suite. In **Tracked resources and reconciliation holds**, read the exact
   target, recorded state, and cleanup outcome. Wait for the suite to settle before taking action.
2. Use **Retry safe PostgreSQL cleanup** if offered. It requires the same approval, saved credential
   revision, and confirmed resource identity. For manual cleanup, coordinate with the deployment
   operator and verify the exact target in the provider before removing it. For Foundry, preserve
   the source and sibling. For Databricks, check the target and private staging separately.
3. Open the linked transfer if destination impact is uncertain. Follow the
   [pipeline reconciliation procedure](pipeline-worker.md#reconciliation-review). If the owner is
   unavailable, a deployment operator can find the linked PostgreSQL or Foundry run and record its
   review [from the CLI](pipeline-worker.md#when-the-run-owner-is-unavailable). The scratch resource
   remains held until the separate cleanup procedure confirms its disposition.
4. The diagnostic owner can use **Confirm cleanup or absence** after verifying the target and
   completing any required cleanup or confirming its absence. If the owner is unavailable, a
   deployment operator can record the same confirmation from the CLI. Refresh the suite to confirm
   settlement, then create a new preview for any new attempt.

### Confirm manual cleanup as a deployment operator

Use `python -m app list-reconciliation-runs --run-id "$RUN_ID"` to find the resource ID under
`cleanup_holds` for a linked PostgreSQL or Foundry run. Use the diagnostic suite's tracked resource
ID when it is already known. Wait for the suite and any linked transfer to finish, then record
any required transfer reconciliation.

Inspect the exact scratch resource using the provider's tools. Complete the required cleanup or
verify the resource is absent, and check that no diagnostic operation is still using it. Leave
the hold in place if the resource identity or cleanup outcome is uncertain. Then run:

```bash
python -m app confirm-diagnostic-cleanup --resource-id "$RESOURCE_ID" --cleanup-confirmed
```

The command records the confirmation and releases that resource's hold in the application
database. It rejects confirmation while an automatic cleanup attempt holds the resource lock.
If an attempt was interrupted and the lock was released, the resource can still show
`cleaning`. After verifying its provider state and completing any required cleanup, run the
same confirmation command. The audit entry
`diagnostic.resource.cleanup_confirmed` includes the diagnostic suite and resource IDs, owner,
previous state, and the operator's effective OS account and UID.

## Share a support report

Open a finished suite and review its **Sanitized support report**. Select **Copy report** or
**Download report**; if clipboard access fails, select the report text and copy it manually.
Share it through the approved support channel. The report includes the run reference, mode, build,
timing, check outcomes, and linked verification and cleanup evidence. Use the reference to find
the matching [diagnostic events](../diagnostics-event-dictionary.md) in the deployment.
