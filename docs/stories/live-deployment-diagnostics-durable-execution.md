# Data Mover: Durable diagnostic execution

Jira story [CDO-5037](https://idstjira.socom.mil/jira/browse/CDO-5037) · Story **LD-2** · Epic [CDO-5030](https://idstjira.socom.mil/jira/browse/CDO-5030) · [Issue export](../../artifacts/jira/data-mover-live-diagnostics-issues.csv)

## User story

As a Posit Connect administrator, I want a diagnostic run to keep its progress if I leave the
page or the app restarts, so I can return to the same results without starting duplicate work.

## What this story provides

The Diagnostics page saves each run and its check results as the app works. The app supervisor
starts queued runs and continues them after a browser refresh or app restart. Only one diagnostic
suite runs at a time across the deployment, so two administrators cannot accidentally start
overlapping suites.

Open the run from the Diagnostics history to see its latest status. Repeating a start request for
the same submission returns the existing run. If a check was interrupted before it finished, the
app can resume it while the run is still within its time limit. Results already recorded remain
available.

## Pipeline transfer checks

For LD-2, the transfer lifecycle is exercised with isolated synthetic fixtures. The suite queues
the child through the regular pipeline service and tracks its run across restarts without
submitting duplicate work. Transfer completion and data verification are reported as separate
outcomes. Live administrator transfers against configured source and destination connections are
later LD-3 and LD-5 work; this story does not provide those live smoke tests.

You can cancel an active suite. The app stops admitting new checks and requests cancellation of
any queued or active child transfer. It waits for an in-flight enqueue to settle before marking
the suite finished, so a child that was just queued remains visible and can be cancelled or
reconciled.

If a transfer may have changed its destination but the final outcome is unknown, Data Mover marks
the destination for review and blocks another run against that same configured destination,
including a run started by another administrator. The connection identity used for this decision
is stored as a non-secret fingerprint. If the destination connection changes after a pipeline run
is queued, the worker stops that run before writing to a different database.

## What you will see

- A run remains in history while work is queued, running, waiting for a transfer, or being
  reconciled.
- Completed checks keep their recorded results; interrupted eligible checks can resume.
- A child transfer appears once in the run history, even if the app restarts during dispatch.
- Cancellation and transfer outcomes remain visible in the report.
- A destination with an uncertain transfer outcome stays protected until its outcome is reviewed.

## Safety and limits

- Readiness checks do not write to provider data. LD-2 transfer lifecycle coverage uses isolated
  synthetic fixtures. Live writes use approved scratch destinations and are defined by the later
  scratch resource and smoke transfer stories.
- Diagnostic history is retained for 30 days by default. Unresolved destination holds and linked
  pipeline evidence are kept until an administrator has reviewed the pipeline outcome, verified
  the provider resource, and marked any required cleanup complete. The administrator must check
  the provider directly before releasing a hold. The run page provides a confirmation action that
  releases the hold only after the linked pipeline run's reconciliation review is recorded.
- Cancelling a suite requests cancellation of its child pipeline. A transfer that may already have
  committed can still require destination reconciliation.
- Reports exclude credentials and raw source values.

## Expected result

An administrator can leave and reopen a diagnostic run without losing completed results or
creating duplicate work. If a transfer is in flight or has an uncertain outcome, the suite keeps
the transfer and destination status visible until it is safe to finish or requires review.

## Related pages

- [Epic overview](live-deployment-diagnostics-epic.md)
- [Admin access and live connection checks](live-deployment-diagnostics-admin-access-and-live-connection-checks.md)
- [Durable diagnostic execution implementation plan](../plans/live-deployment-diagnostics.md#data-mover-durable-diagnostic-execution-cdo-5037--ld-2)
