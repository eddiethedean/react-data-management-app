# Data Mover: Live deployment diagnostics on Posit Connect

Jira epic [CDO-5030](https://idstjira.socom.mil/jira/browse/CDO-5030) · [Issue export](../../artifacts/jira/data-mover-live-diagnostics-issues.csv) · [Implementation plan](../plans/live-deployment-diagnostics.md)

## Why this epic matters

Developers can test Data Mover on a Mac and in GitHub CI, but those environments do not have the
same routes, credentials, and provider access as the Posit Connect deployment. A successful local
test therefore cannot tell an administrator whether Connect can reach the organization's live
data sources.

This epic gives administrators a way to check readiness from the deployed app and share useful,
safe results with developers who may not have access to the same network.

## User outcome

As a Posit Connect administrator, I want to run diagnostics from the deployment using my saved
connections so I can see which parts are ready, identify what needs attention, and send developers
a useful report without exposing credentials or customer data.

At the end of the epic, administrators can check deployment readiness, run a representative
synthetic transfer, verify what arrived at its destination, and review coverage across supported
routes and write modes. Results show transfer, verification, and cleanup outcomes separately.

## What administrators will be able to do

- Run checks from Posit Connect, where the app uses the deployment's network access and the
  administrator's own saved connections.
- See whether the app, its private transfer storage, and each configured provider are ready.
- Tell a missing connection, disabled feature, access problem, and provider failure apart.
- Review the results later and share a plain text report with developers.
- Leave a run in progress across a page refresh or app restart without creating duplicate work.
- Cancel an active run and see which checks or transfers completed, stopped, or need review.
- Keep a destination protected from another diagnostic or pipeline run when a transfer may have
  changed data but its outcome is not yet known.
- Test approved synthetic data in approved scratch locations across supported routes and write
  modes, verifying what arrived and reviewing cleanup separately.

## Story pages

| Issue | User benefit | Guide |
| --- | --- | --- |
| [CDO-5031](https://idstjira.socom.mil/jira/browse/CDO-5031) | Check saved connections from the deployment and understand readiness results. | [Admin access and live connection checks](live-deployment-diagnostics-admin-access-and-live-connection-checks.md) |
| [CDO-5037](https://idstjira.socom.mil/jira/browse/CDO-5037) (LD-2) | Return to a diagnostic run after a refresh or restart without duplicating work. | [Durable diagnostic execution](live-deployment-diagnostics-durable-execution.md) |
| [CDO-5042](https://idstjira.socom.mil/jira/browse/CDO-5042) (LD-3) | Keep diagnostic writes within operator-approved fixtures and scratch locations. | [Approve and isolate scratch resources](live-deployment-diagnostics-scratch-resources.md) |
| [CDO-5047](https://idstjira.socom.mil/jira/browse/CDO-5047) (LD-4) | Copy or download a safe report that developers can use to troubleshoot. | [Copy a sanitized support report](live-deployment-diagnostics-support-report.md) |
| [CDO-5054](https://idstjira.socom.mil/jira/browse/CDO-5054) (LD-5) | Run one approved synthetic CSV-to-PostgreSQL transfer, verify the exact destination values, and review cleanup separately. | [Run and verify the CSV to PostgreSQL smoke transfer](live-deployment-diagnostics-postgresql-smoke-transfer.md) |
| [CDO-5058](https://idstjira.socom.mil/jira/browse/CDO-5058) (LD-6) | Check supported provider directions and write modes. | [Expand route and write mode coverage](live-deployment-diagnostics-route-and-write-mode-coverage.md). |
| LD-7 | Catch data mismatches and confirm sensitive-data guardrails behave as expected. | Integrity and guardrail checks are planned in the [implementation plan](../plans/live-deployment-diagnostics.md#data-mover-verify-data-integrity-and-guardrail-behavior-ld-7). |
| LD-8 | Follow a clear operator guide and see which live checks have been completed. | Release and operating guidance is planned in the [implementation plan](../plans/live-deployment-diagnostics.md#data-mover-verify-release-behavior-and-document-operations-ld-8). |

## What the current experience checks

The current Diagnostics page lets an administrator run readiness checks for the deployed app,
saved connections, and provider catalogs. It records each result, keeps history the administrator
can reopen, and offers a visible, versioned support report for clipboard copy, manual selection or plain-text download. The supervisor resumes runs
after a page refresh or app restart and tracks an isolated synthetic child transfer through the
normal pipeline queue. It can request cancellation of an active child and retains an uncertain
destination hold for review. With LD-5, an administrator can explicitly launch an accepted
PostgreSQL preview, transfer six synthetic rows to a new scratch table, read them back exactly,
and review or settle cleanup. It does not test against production tables or customer data.
LD-6 adds the route matrix with explicit coverage selection, exact synthetic source fixtures,
independent seed and policy verification, and approved cleanup or reconciliation. Actual NIPR
Connect operator acceptance is still pending.

Connection readiness checks do not write to provider data. Databricks compute starts only when
the saved connection permits automatic startup and the deployment has verified its startup
contract. The CSV-to-PostgreSQL smoke transfer and the route matrix are available with operator approval.
The matrix additionally requires explicit per-plan Databricks start consent.

## Safety and expectations

- Diagnostics run from the deployed app and use the signed-in administrator's saved credentials.
- Readiness checks do not write to provider data. Databricks compute startup follows the saved connection's
  automatic startup permission and the deployment's verified startup contract. Later transfer
  checks are limited to operator-approved synthetic fixtures and scratch locations.
- If a transfer result is uncertain, the affected destination stays protected until an administrator
  reviews the outcome. The protection follows the configured destination, so another administrator
  using the same database cannot accidentally retry against it.
- Reports are intended for developer troubleshooting. They do not include credentials, raw source
  values, or customer data.
- A passing connection check shows what the deployment could reach at that time. It does not by
  itself prove that a future transfer can write, verify every row, or clean up every destination.

## Desired/expected result

An administrator can use the Posit Connect app to check live deployment readiness, test supported
data paths safely with synthetic records, understand what passed or needs attention, and share a
sanitized report that helps developers troubleshoot without access to NIPR.
