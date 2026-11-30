# Data Mover: Approve and isolate diagnostic scratch resources

Jira story [CDO-5042](https://idstjira.socom.mil/jira/browse/CDO-5042) · Story **LD-3** ·
Epic [CDO-5030](https://idstjira.socom.mil/jira/browse/CDO-5030) ·
[Issue export](../../artifacts/jira/data-mover-live-diagnostics-issues.csv)

## User story

As a deployment operator, I want diagnostic transfers limited to approved synthetic fixtures
and scratch locations, so administrators can preview a safe destination without choosing an
arbitrary production resource.

## What the operator configures

The operator installs a versioned `DIAGNOSTIC_SCRATCH_APPROVALS` mapping for each approved
provider endpoint and dedicated scratch namespace. A mapping sets which source fixtures and
write modes are allowed, row and byte limits, and whether cleanup is automatic or requires
manual review. The setting is empty by default. See [configuration guidance](../configuration.md#diagnostic-scratch-approvals)
for the manifest shape.

Saved credentials remain in the administrator's Connections settings. The app matches a
mapping against the non-secret endpoint identity of that administrator's saved connection.
It stores only internal references to the credential slot and its revision in the preview.
An approval cannot enable a disabled provider or bypass its existing writer, metadata,
publication, or compute-start controls.

## What an administrator sees

From **Admin → Diagnostics**, an administrator can select an operator-approved mapping and
preview the built-in synthetic CSV scenario. The app checks the saved destination connection,
approved namespace, and generated target before allowing acceptance. For PostgreSQL it also
checks schema visibility plus USAGE and CREATE permissions without creating an object. For Databricks it reports
the selected compute state and checks the namespace only when compute is already SQL-ready;
previewing never starts compute. Foundry and Databricks write permission is reported as untested
until a transfer attempts the approved write.

The preview shows the exact source and destination, the row and byte limits, write mode,
provider staging location, cleanup policy, compute selection where applicable, and each
read-only check result. An unavailable namespace, occupied target, failed permission check, or
unready Databricks compute prevents acceptance. Previewing does not write data or start compute.

The preview is tied to the administrator, exact approval, fixture, generated target, request,
and saved credential revisions. Accepting a preview reserves that target for 15 minutes until
it is attached to a diagnostic suite. Repeating the same submission returns the same preview;
reusing its submission key with different inputs is rejected. If the mapping or saved connection
changes, or the preview expires before dispatch, the administrator must create a new preview.
A preview from another administrator cannot be opened or accepted.

LD-3 establishes this approval and preview process. The first live transfer and destination
readback are delivered in [LD-5](../plans/live-deployment-diagnostics.md#data-mover-run-and-verify-the-csv-to-postgresql-smoke-transfer-ld-5).
Until then, accepting a preview does not launch a transfer.

## Resource tracking and recovery

Before a future scenario creates a target or staging resource, it records the intended
resource and the approval binding. The ledger records whether creation was confirmed, whether
the provider identity was verified, and whether cleanup succeeded, failed, needs manual
action, or needs reconciliation. A target is not removed when its identity or publication
outcome is uncertain. Those obligations and linked pipeline evidence remain available after
ordinary diagnostic history expires.

Only resources created and tracked for the diagnostic scenario are eligible for cleanup.
PostgreSQL cleanup is automatic when the relation OID captured by the committed transfer still
matches the recorded target. If cleanup is interrupted, an administrator can retry this
identity-checked cleanup from the resource review. Other
providers require manual cleanup because the app does not currently have a safe
identity-conditional delete operation for them. An uncertain result keeps the target protected
until review resolves the obligation. The resource review shows the exact target location; an
administrator can release a hold after verifying that the target is absent or cleanup is done.

## Acceptance

- A missing or invalid operator mapping blocks the affected preview while read-only connection
  diagnostics remain available.
- A selected mapping matches the saved connection endpoint and constrains the destination to
  its approved namespace.
- A preview describes its synthetic source, allocated target, limits, staging and cleanup
  policies, selected compute, and read-only check results; it performs no write or compute startup.
- CSRF protection, administrator authorization, owner scoping, expiry, retries and credential
  revision checks apply to preview creation and acceptance.
- A change to the role, approval, credential slot or credential revision prevents a stale
  preview from being accepted.
- Resource lifecycle evidence records confirmed identity, performs PostgreSQL cleanup only
  after an OID check, and preserves uncertain or manual cleanup for reconciliation and retention.
- Existing readiness diagnostics and ordinary pipeline execution continue to use their
  established behavior.

## Expected result

An administrator can review and accept a diagnostic target that the deployment operator
approved in advance. The target is unique to the preview, remains inside its approved
namespace, and cannot be used after its approval or saved connection changes. Cleanup
obligations remain visible until they are resolved.

## Related pages

- [Diagnostics epic](live-deployment-diagnostics-epic.md)
- [Admin access and live connection checks](live-deployment-diagnostics-admin-access-and-live-connection-checks.md)
- [Durable diagnostic execution](live-deployment-diagnostics-durable-execution.md)
- [LD-3 implementation plan](../plans/live-deployment-diagnostics.md#data-mover-approve-and-isolate-scratch-resources-ld-3)
