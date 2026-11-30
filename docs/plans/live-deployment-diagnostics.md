# Data Mover: Live deployment diagnostics implementation plan

Add an **Admin → Diagnostics** page on NIPR Posit Connect. Administrators run checks against
their configured live connections, verify synthetic transfers through the normal pipeline, and
copy a sanitized report for developers who cannot access the deployment.

[Jira epic and task estimates](../stories/live-deployment-diagnostics-epic.md) ·
[Issue CSV](../../artifacts/jira/data-mover-live-diagnostics-issues.csv)

## Current sprint

**Sprint goal** Live Connection Diagnostics on Posit Connect

**Sprint scope** CDO-5031 and CDO-5037 (LD-2), nine tasks totaling **27h 15m** of the **100-hour** epic budget.

The sprint demo starts one connection suite from the mounted Connect UI. The administrator can
see deployment readiness and the results for their saved connections, leave the page, and reopen
the same results after an app restart. The durable runner also exercises child dispatch,
cancellation, and recovery in an isolated integration fixture. Live diagnostic writes open with
the approved scratch setup and smoke scenario in LD-3 and LD-5. The copyable report comes in LD-4.

| Order | Jira tasks | Implementation and evidence |
| --- | --- | --- |
| 1. Persist a suite | LD-2-T01 | Extend the current schema while preserving existing history. Add versioned checks, dispatch intent, child links, and scratch recovery state. Keep generated definitions out of ordinary authoring and launch paths. |
| 2. Start and advance checks | LD-1-T01, LD-2-T02 | Use the existing mounted Diagnostics entry and owner-scoped views. Have the app supervisor claim and advance durable work. Enforce one active suite per deployment in the database. |
| 3. Run the read-only checks | LD-1-T02, LD-1-T03 | Check build, schema revision, app database, and a temporary spool file. Test the owner's saved connections and browse through existing services. Show credentials missing, provider disabled, and compute not ready as distinct outcomes. Use read-only management and SQL checks for Databricks without requesting startup. |
| 4. Show progress and history | LD-1-T04 | Render status from persisted checks on the mounted page. Keep provider, stage, outcome, and support reference visible. If the app database is unavailable, show an immediate service error because it cannot store a suite in that state. |
| 5. Link child runs and recover | LD-2-T03, LD-2-T04, LD-2-T05 | Exercise a stable per-check enqueue token, child progress, cancellation, lease recovery, and retention holds in an isolated fixture. Verify that interruption after enqueue does not create a second child, and that uncertain remote effects remain visible past ordinary expiry. |

### Sprint acceptance

| Check | Required evidence |
| --- | --- |
| Access through Connect | An administrator starts and reopens their own run under the Connect mount. A regular user and a second administrator cannot access or mutate that suite. State changes require CSRF protection. |
| Live connection results | An operator records results for a healthy configured provider, an unconfigured provider, and an approved failure case. Each is distinct. Record Databricks management and SQL readiness separately when available. Read-only checks perform no provider writes or compute starts. |
| Persistence | Closing the browser leaves the run intact. On restart, the supervisor finds queued work and reclaims unfinished read-only checks whose lease expired while their deadline is still open. Completed checks and suite references are preserved. |
| Concurrent starts | Two requests for the same submission resolve to one suite, including retries after completion. Competing submissions across app processes cannot exceed one active suite per deployment, and a busy response discloses no other administrator's run. |
| Child lifecycle in isolation | Interrupt dispatch after the pipeline enqueue commits. Recovery attaches the same child. Cancel during dispatch and while a child is active, then verify the recorded outcome and destination impact. Confirm that uncertain publication keeps the target blocked across suites and survives both retention passes. |

Keep operator observations from Connect separate from emulator and CI evidence. If a provider
or deployment access is unavailable, record which acceptance case remains pending.

### Data Mover: Durable diagnostic execution (CDO-5037 · LD-2)

CDO-5031 already persists connection check results and renews worker leases while checks run.
The current admission limit is per administrator, the start request schedules execution, and
abandoned runs are marked interrupted when Diagnostics is next visited. LD-2 reuses that
history and lease handling and moves dispatch and recovery into the app supervisor.

| Task | Original estimate | Implementation and evidence |
| --- | ---: | --- |
| **LD-2-T01** · Extend diagnostic run records for recovery | 3h 15m | Add versioned checks, a submission key and deadline, cancellation state, child dispatch intent and references, and scratch recovery records. Preserve existing history and pipelines on upgrade, and verify that ordinary routes cannot list, modify, or launch generated definitions. |
| **LD-2-T02** · Run diagnostic suites through the app supervisor | 4h 15m | Integrate with the existing wakeup and deadline loop. Use database admission and lease checks across processes. Verify that queued work starts without a page visit, duplicate submissions return the same suite, blocked prerequisites leave independent checks runnable, and a suite waiting on a child yields to other work. |
| **LD-2-T03** · Dispatch diagnostic transfers through the pipeline queue | 3h 45m | Persist dispatch intent before normal pipeline preflight and enqueue. Use an isolated synthetic scenario to verify that duplicate dispatch and interruption between enqueue and linking produce one child. Track the child's outcome and destination impact separately from verification. |
| **LD-2-T04** · Cancel and resume diagnostic suites safely | 3h 45m | Add owner-only cancellation and recover eligible read-only checks or existing children after restart. Verify cancellation during enqueue, rejection of stale worker progress, and a target hold across suites when a remote write may have committed. |
| **LD-2-T05** · Expire diagnostic history and retain recovery evidence | 2h 15m | Apply the support window through the existing retention cycle. Verify that old resolved evidence expires and that unresolved suites, linked child evidence, and target holds survive until resolution. |
| **Total** | **17h 15m** | |

Start with T01, then wire T02 into the supervisor. T03 establishes the child link that T04
uses for cancellation and recovery. T05 uses the resulting recovery state to decide which
records can expire. Use isolated fixtures for transfer acceptance. LD-3 owns approved live
scratch setup and provider cleanup, and LD-5 owns the first verified live transfer.

### Data Mover: Approve and isolate scratch resources (LD-3)

[CDO-5042](https://idstjira.socom.mil/jira/browse/CDO-5042) · Depends on CDO-5037 (LD-2) ·
**13h 45m** of the existing 100-hour epic. LD-3 is the next implementation increment.

**User outcome:** A deployment operator can approve the precise resources that diagnostic
transfers may read or change. An administrator can see a validated preview of those resources
and understand why a scenario is blocked, what compute might start, and how cleanup will be
handled. The suite cannot substitute another endpoint, connection, fixture, or destination after
approval. Unresolved resources remain available for review.

#### Implementation baseline and story boundary

- LD-2 already supplies the durable suite, child enqueue token, lease, cancellation, retention,
  and destination reconciliation hold in [live_diagnostics.py](../../app/services/live_diagnostics.py).
  Extend these records and the normal queue; do not introduce a second runner.
- The existing [destination identity service](../../app/services/destination_identity.py)
  fingerprints PostgreSQL endpoints. Expand the approval contract for Foundry and Databricks;
  a provider or locator name alone does not establish an approved endpoint. Preserve the
  conservative behavior of existing destination holds.
- The readiness runner already checks credential revisions and supports consented Databricks
  startup. A diagnostic transfer needs equivalent checks in catalog preflight, enqueue,
  [worker claim](../../app/worker.py), transfer, readback, and cleanup.
- Deliver the approval, preview, allocation, and cleanup lifecycle with isolated synthetic
  scenarios. Keep live diagnostic transfer dispatch disabled until LD-5 supplies its fixed
  CSV fixture, expected schema and values, bounded readback, and end-to-end acceptance.
  LD-6 adds the other live route and write-mode scenarios; LD-4 completes the support export.

| Task | Original estimate | Implementation focus |
| --- | ---: | --- |
| LD-3-T01 · Configure approved connections, fixtures, and scratch namespaces | 3h 15m | Operator settings, typed mappings and provider identity checks |
| LD-3-T02 · Bind diagnostics to the initiating administrator and credential revisions | 4h 15m | Durable authorization, credential generation checks and safe cancellation |
| LD-3-T03 · Allocate scenario targets and preview live side effects | 2h 30m | Server-generated targets, bound preview and mounted admin UI |
| LD-3-T04 · Track scratch ownership and reconcile cleanup | 3h 45m | Resource lifecycle, identity-checked cleanup, retention and reconciliation |
| **Total** | **13h 45m** | Existing estimates and task scope preserved |

#### LD-3-T01 · Configure approved connections, fixtures, and scratch namespaces

1. Add a typed, versioned, deployment-controlled approval manifest to
   [Settings](../../app/config.py). Default to no approved scratch resources; document its
   schema and a synthetic example in [configuration](../configuration.md) and the example
   environment file. Keep configuration separate from user-saved credentials. A Diagnostics
   administrator selects approved aliases, never supplies a new approval or an arbitrary locator.
2. Each approval identifies the provider slot, canonical endpoint, applicable source or
   destination role, permitted fixture or namespace, permitted scenario/write modes, identity
   evidence, limits, and cleanup policy. Source fixtures use exact selectors and a versioned
   synthetic manifest; wildcard source selection is not supported. Validate the manifest before
   offering a preview; missing, ambiguous, disabled, or invalid approval blocks the affected
   scenario without preventing ordinary connection checks.
3. Use the existing [typed locators](../../app/domain/locators.py), composed connector registry,
   and provider feature gates. Resolve identity from the initiating administrator's actual saved
   connection and fresh provider metadata when available. Require the app to establish the
   identity before accepting a destination; do not treat a display name or cached catalog
   result as sufficient proof.

   | Provider | Approval boundary |
   | --- | --- |
   | CSV | Built-in fixture ID/version and schema contract; no arbitrary user upload. |
   | PostgreSQL | Canonical server/port/database identity, exact dedicated schema, approved source table when applicable, and a separately allocated target table. Exclude the app's own database resources. |
   | MSS / MCS-COP | Separate provider and normalized Foundry endpoint, exact approved dataset RID and branch, selected fixture files or permitted new scratch filename; dataset provisioning requires an independently approved folder identity and existing creation gate. |
   | Databricks | Workspace identity, exact catalog and schema, approved source table/object identity and approved compute configuration; retain existing live writer, metadata, publication, and compute-start gates. |

4. Apply approval checks to both preparation and dispatch, including the scope of intermediate
   provider staging or provisioned resources. Reject unknown provider operations and unsupported
   cleanup policies rather than widening the namespace. A missing provider capability is a
   blocked or unsupported result, with an operator-readable reason.

**Acceptance:** Valid synthetic mappings resolve to typed fixtures and namespaces. Missing,
malformed, changed, or mismatched endpoint/resource approvals fail closed. Ordinary
readiness checks still work when approvals are absent. Provider gates cannot be overridden
by an administrator's scenario selection.

#### LD-3-T02 · Bind diagnostics to the initiating administrator and credential revisions

1. Extend the durable suite/child records in [models.py](../../app/models.py) with a versioned
   approval snapshot or internal approval reference plus digest, owner ID, exact scenario
   identity, and credential slot ID/revision for each remote provider. Persist only non-secret
   binding data. Migrate without changing legacy readiness results or dropping existing holds.
2. Reuse `decrypt_user_credentials_for_run_with_revision` in
   [secrets.py](../../app/services/secrets.py). Apply the diagnostic authorization contract to
   every resolution (including injected resolver paths), verify that the actual decrypted
   generation matches the recorded slot/revision, and check current administrator role,
   active account, approval version, endpoint and resource identity. CSV needs no saved
   credential slot. Two roles using one provider still bind to their intended fixtures/targets.
3. Enforce the persisted binding in `prepare_diagnostic_child`, `dispatch_diagnostic_child`,
   normal enqueue and worker execution. Revalidate after restart and immediately before
   provider side effects, including compute startup, staging, publication and cleanup.
   Use the existing cancellation/lease callbacks at safe checkpoints when already-resolved
   credentials become stale; request child cancellation and stop admitting dependent checks.
   In-flight remote calls may still settle; retain their actual or uncertain destination impact.
4. On revocation, rotation, deletion or approval changes, block affected new work and resume
   only previously authorized read-only work that is still valid. Resolve already committed
   child references through LD-2's idempotency mechanism. Never silently switch credentials
   or re-target a running diagnostic. Cleanup requiring a changed credential or approval
   becomes an explicit operator reconciliation obligation.

**Acceptance:** Check credential replacement, same-endpoint rotation, removal/recreation,
role revocation and approval change between preview, enqueue, worker claim, publication and
cleanup. A stale binding cannot authorize a new remote mutation. Cancellation preserves the
existing child and actual/uncertain resource outcome. Ordinary pipelines retain existing
credential and authorization behavior.

#### LD-3-T03 · Allocate scenario targets and preview live side effects

1. Generate scenario IDs and target names on the server from the suite/preview ID and
   versioned scenario key. Use bounded, valid provider names; make names unique between
   scenarios, suites and deployments sharing a scratch namespace. Persist the exact
   allocation so retries and restarts reuse it. Require absence for a new target; prepare
   append/replace/upsert cases only against that scenario's tracked fixtures.
2. Add a preview flow to the mounted [Diagnostics routes](../../app/ui/routes/diagnostics.py).
   Display approved source fixture and version, source/destination aliases, exact in-app
   resource locations, write mode, staging/provisioning and cleanup expectations, row/byte
   limits, and whether Databricks compute may start. Preview uses bounded read-only checks
   and requests neither compute startup nor data mutations. If readiness needs startup,
   show it as a prerequisite and explain the existing saved-connection consent and gate.
3. Bind the preview to its owner, approved manifest revision, mode, scenario/fixture version,
   credential revisions, exact locators, side effects, expiry and submission key. Persist
   the canonical input server-side under an opaque preview ID. Require admin authorization
   and CSRF protection on confirmation; revalidate the binding and current gates at admission
   and dispatch. An identical retry of an accepted submission returns the same suite, even
   after completion or preview expiry; changed inputs or an expired unaccepted preview require
   a fresh preview. Preserve the one-active-suite constraint and existing busy handling.
4. Keep the current connection-check action and history working without scratch setup.
   Show missing approval or permission, pending prerequisites, and the LD-5 availability
   boundary explicitly. Keep resource names and internal binding data in the authorized
   deployment UI only; extend report allowlisting with stable status/reason codes as needed.

**Acceptance:** Preview accurately describes the allocation and possible effects. Reopening
or replaying a valid submission does not create another target or child. Stale, expired or
different-owner previews cannot authorize a transfer. Validate mounted navigation, CSRF,
busy state, and the preview in both desktop themes. The live transfer launch remains
unavailable until the smoke scenario and its release gate are implemented.

#### LD-3-T04 · Track scratch ownership and reconcile cleanup

1. Extend `LiveDiagnosticResource` to distinguish durable intent, creation in progress,
   confirmed ownership, cleanup due/in progress, cleaned, manual cleanup, and reconciliation
   required. Store exact internal locator, endpoint/approval binding, owning suite/check,
   child reference, stable remote identity where supported, and safe outcome codes.
   Make resource intent unique per scenario and resource purpose; record it before any
   remote creation, staging, or publication. Preserve existing LD-2 holds on migration.
2. Integrate the ledger with the normal provider write lifecycle and its commit/abort
   evidence. Persist confirmed identity following provider creation or publication. A
   lost response, interrupted creation, or ambiguous publication remains unresolved
   until provider evidence establishes the result; a matching name alone proves neither
   creation nor ownership. Recover the same intent and never automatically repeat a write
   with an unknown outcome.
3. Implement a bounded cleanup contract with provider-specific capability checks.
   For PostgreSQL, verify the exact approved schema, endpoint, table identity and recorded
   ownership before removing a suite-created table. For Foundry and Databricks, use
   provider-supported, identity-checked cleanup only where available; otherwise record
   manual cleanup with precise in-deployment instructions. Do not remove a shared fixture,
   parent namespace, sibling file, or resource whose original identity cannot be confirmed.
4. Reuse LD-2's target holds, resource UI, reconciliation review and retention.
   Ensure active or unresolved obligations also protect their linked suite/child evidence,
   even when history expires. Keep transfer, verification and cleanup statuses independent.
   Allow the owning administrator to record an explicit manual reconciliation after
   verification of the affected provider resource and linked pipeline review; if the
   initiating administrator loses access, retain evidence for an authorized operator
   recovery procedure rather than clearing the hold. Record resolution and release the
   hold only when all obligations for that target are settled.

**Acceptance:** Exercise isolated provider fixtures for successful cleanup, unsupported
delete, permission failure, replacement of a target by another object, cancellation, and
restart around creation/cleanup outcomes. Only the original confirmed suite resource can
be removed; failed or uncertain cleanup remains visible, blocks reuse of the affected
target, and survives both retention passes. Repeated cleanup/reconciliation is safe.

#### Delivery and acceptance evidence

Implement T01 first so the other tasks share the same approval contract. T02 establishes
durable authorization, T03 uses it to bind the preview and persist allocations, and T04
uses the resulting binding and allocations for creation and cleanup tracking. Introduce
ledger intent before enabling any isolated scenario mutation. Keep the LD-2 queue,
retention, and cancellation regression coverage throughout.

| Evidence | Environment |
| --- | --- |
| Manifest parsing, provider identity/locator matching, disabled/missing mappings, credential and role changes | Unit and application integration tests |
| Bound preview, single submission, admin ownership and mounted routes, desktop dark/light review | UI and route tests, local desktop |
| Durable intent/child dispatch, restart, cancellation, identity checked cleanup and retention/holds | Isolated PostgreSQL integration and simulated Foundry/Databricks connector tests |
| Operator installs approved manifest, saves their connections and reviews the intended scratch mapping | NIPR Posit Connect; operator confirmation pending access |
| Real CSV transfer, verified readback and successful cleanup | LD-5 acceptance on Posit Connect; not an LD-3 success claim |

Document the operator settings and recovery behavior and add the CDO-5042 story guide when
the feature is implemented. Verify normal connection diagnostics and normal pipeline authoring
and execution are unaffected. Run the repository's local quality checks and CI matrix as
part of implementation acceptance. Record actual Connect observations separately from local
and CI evidence; no NIPR connection credentials or customer data are needed in development.

## Administrator workflow

1. Save and test your own provider credentials in **Connections**. Diagnostics lists all enabled
   providers and shows which are configured, missing, or limited to connection checks.
2. Select **Connection checks**, **Transfer smoke test**, or **Full coverage**. Connection checks
   require no scratch targets. For transfers, map the administrator's connections to operator-approved
   synthetic source fixtures and scratch destinations. Show the exact resources the run will read
   or change in the in-app preview, plus any required compute startup and manual cleanup.
3. Start the run. Watch checks advance by provider, direction, and write mode. Close the browser
   and return later to the same report. Cancel stops new checks and requests cancellation of any
   active pipeline through the ordinary run controls.
4. Review results and outstanding cleanup. **Copy support report** copies a previewable, sanitized
   report for manual sharing through the deployment's approved support channel. The page links
   back to the underlying runs and keeps provider resource details available to the administrator
   inside the deployment.

## What the suite exercises

| Check | Evidence |
| --- | --- |
| Deployment readiness | Build and schema revision, app database access, private spool write/read/delete, and a worker claim when a test transfer is queued. Report whether a failed check prevented later work. |
| Live connection | Use the existing owner-scoped connector test from the Connect process. Report authentication, reachability, and TLS or compute errors when the connector can distinguish them. |
| Catalog and readiness | Browse through the normal catalog path and refresh metadata for the specific fixture. Exercise source inspection and applicable destination permissions and schema preflight. Capture management API health and SQL readiness separately for Databricks. |
| Transfer smoke test | Run a built-in CSV fixture to each enabled scratch writer. Exercise each enabled remote source against a selected approved reference sink. Require readback for a verified result. |
| Full coverage | Run each supported direction across the configured provider slots, including same-provider routes with distinct source and target objects, and exercise each supported destination write policy. List unconfigured, disabled, and unsupported cells explicitly. |
| Pipeline behavior | Exercise CSV parsing and reviewed casts, exact numeric values, timezone-aware and naive timestamps, nulls, empty files where supported, and multiple batches. Verify source and destination review gates using synthetic marked fixtures where the deployment supports them. Test expected blocking, Hash, and Remove as separate cases. |
| Run lifecycle | Exercise queueing, progress, terminal state, and an opt-in cancellation check at an observable safe stage. Exercise restart recovery, ambiguous publication, and forced provider failures in CI or an isolated acceptance deployment with a controlled fault. |

Generate route candidates from the live [connector registry](../../app/connectors/registry.py)
and expand each route by its applicable write policies. Four remote providers and CSV yield up
to 20 directed provider pairs before expanding write modes. CSV has no destination role.

| Destination | Live write scenarios |
| --- | --- |
| PostgreSQL | Create a scratch table, append, upsert with update and ignore against a fixture key, replace with a compatible schema, and replace with schema recreation. Use seeded destination rows so readback distinguishes each mode. |
| MSS and MCS-COP | Replace a named file in a scratch dataset, confirm the committed file can be read and that a sibling fixture file survives. Test dataset creation separately in an approved scratch folder when enabled. |
| Databricks | Delta create, append, and replace with existing metadata and writer gates. Exercise consented startup separately on approved diagnostic compute. A permission or metadata prerequisite that blocks the write is reported as blocked. |

Use small versioned fixtures with known rows, schemas, and expected outcomes. Install remote
source fixtures and any required constraints or markers during operator setup. For mismatched
fixtures, stop before transfer. Compare destination readback with the expected row set and schema
in memory, including values and types where the provider promises to preserve them. Use known
before and after states or fixture IDs to detect duplicates and unexpected changes. Matching
counters alone are insufficient. If readback is unavailable, report the observed write outcome
and mark verification incomplete. An expected guardrail block passes its diagnostic case only
when the reason matches and the scratch destination remains unchanged.

## Connection and scratch boundaries

- Require the administrator role and owner checks on suite configuration, execution, cancellation,
  and report access. Use the initiating administrator's existing credential slots. Capture slot
  IDs and revisions internally and recheck them before every credential use, including worker
  claim, resume, readback, and cleanup. Stop admitting work with the changed credential or role,
  request cancellation of affected active transfers, and preserve any outstanding cleanup for
  reconciliation.
- The deployment operator enables writes by mapping approved scratch namespaces to the expected
  connection identities. Use dedicated PostgreSQL and Databricks schemas and Foundry folders or
  datasets with permissions limited to scratch resources wherever practical. Validate the resolved
  endpoint and target identity against this mapping before remote writes and deletes. Test
  definitions use fixed scenarios and fixture selectors.
- Allocate distinct target names or file paths per suite and scenario. Record the intended
  resource before creation and its stable identity when available. Append, upsert, and replace
  operate only on that scenario's prepared targets. Enforce existing connector gates, limits,
  and review requirements.
- Clean up only tracked suite objects after their identity and publication outcome are established.
  Where delete is unavailable, use operator-managed scratch fixtures or report manual cleanup.
  If publication or resource identity is uncertain, preserve the run and recovery evidence, block
  retries against the affected target, and show the reconciliation task. A failed cleanup has its
  own status and stays visible even if the transfer passed.

## Execution and persistence

Build a diagnostic orchestrator around the normal application services. Use the existing admin
authorization and CSRF controls, owner-scoped connection tests, pipeline policy and preflight,
and durable pipeline queue. Associate the generated owner-scoped pipeline definitions with the
suite so they can be excluded from ordinary saved routes. Let the existing worker perform
validation, extraction, guardrail review, load, verification, and cancellation.
See [execution stages](../data-pipelines.md#execution-stages).

Persist one suite record per submission, with an owner, execution mode, suite version, deadline,
status and lease. Child check records hold the scenario version, prerequisites, outcome, safe
evidence, and pipeline run reference when applicable. Scratch records track creation intent,
confirmed resource identity, and cleanup or reconciliation state. Store credential slot and
revision references internally. Keep decrypted credentials and raw provider responses out of
those records.

1. **Admit and claim.** Resolve a stable submission key before creating a suite and use a database
   constraint or transaction to serialize competing starts. Claim eligible work with an expiring
   lease and condition status changes on the current lease. Add diagnostic work to the existing
   [runtime wakeup and deadline loop](../../app/services/pipeline_tasks.py) so newly queued work
   can wake a sleeping supervisor. On startup, reconnect, or polling fallback, read durable work
   from the database.
2. **Execute and record.** Confirm that the owner still qualifies for the action. Perform bounded
   remote calls outside the transaction holding the suite or check lock. Persist a fixed outcome
   and reason when the check finishes. If a read-only check is interrupted, reclaim it after
   lease expiry and rerun it within its deadline. Preserve terminal checks.
3. **Queue a transfer and wait.** Record the child dispatch intent and stable per-check token
   before calling [pipeline enqueue](../../app/services/pipeline_runs.py#L69). Enqueue commits
   the run before the diagnostic service can record the returned run ID. On recovery, look up
   the child by owner and token and verify it belongs to the intended diagnostic definition.
   Attach the existing child before considering another enqueue. Yield the suite while the
   child is active. Recheck its persisted outcome on subsequent wakeups or a bounded deadline.
4. **Cancel or reconcile.** Stop new admissions to a cancelled suite and use ordinary child
   cancellation when a child exists. Settle an in-flight dispatch before marking the suite
   cancelled so a newly committed child can still be found and cancelled. Keep the child's
   destination impact. When a remote mutation may have committed, record the obligation and
   block retries against that target until reconciliation establishes the outcome.

Start with one active suite per deployment and one active diagnostic transfer per suite. Apply
bounded rows, bytes, queued work, and execution time. A blocked provider pauses dependent checks
while independent routes can continue. Retain diagnostic evidence for a configured support window
and keep outstanding reconciliation records until resolved.

## Copyable support report

Build the export from a versioned allowlist of fields. Include the app build, suite and fixture
versions, a support reference, UTC timestamps and durations, provider names, scenario IDs, write
modes, status, stage, stable error code, expected and observed counts, verification outcome,
destination impact, and cleanup status. Where applicable include an HTTP status or SQLSTATE and
an app-generated run reference. Use fixed messages mapped from error codes. Keep raw exception
text, SQL, headers, environment values, credentials, hostnames, object names, user identities,
and row contents out of the copyable report. Show configured gate states as named booleans.
Reuse the [diagnostic event dictionary](../diagnostics-event-dictionary.md) for correlation.

```text
Data Mover diagnostics | Live Posit Connect | Report v1
Build 271026.0+example | Suite full-v1 | Fixture scalar-v1 | Ref EXAMPLE-42
2026-11-16T15:00:00Z | Pass 3 | Fail 1 | Blocked 1

PASS     postgres.connect               authentication and catalog succeeded
PASS     csv.postgres.append            expected 6 rows, read back 6, values and schema matched
PASS     mss.postgres.replace           expected 3 rows, read back 3, values and schema matched
FAIL     mcscop.postgres.replace        source readiness, HTTP 403, no destination work, ref EXAMPLE-43
BLOCKED  postgres.databricks.create     metadata visibility gate disabled
Cleanup  2 scratch targets removed
```

Each planned check records **Passed**, **Failed**, **Blocked**, **Skipped**, **Unsupported**,
**Cancelled**, or **Needs reconciliation**, with an explicit reason for checks that did not run.
Show readback and cleanup separately. Label the suite and report as live only when the app uses
real connectors.

## Epic delivery and release gates

| Increment | Jira stories | Release evidence |
| --- | --- | --- |
| Live connection diagnostics | CDO-5031 and CDO-5037 (LD-2) | Meet the current sprint acceptance checks. Connect proves read-only use. The isolated integration suite proves the child execution contract. |
| Copyable support report | LD-4 | Use the persisted outcomes and allowlisted report fields. Verify that copy and manual selection return the same text and that sensitive input never reaches the export. |
| Verified scratch transfer | CDO-5042 (LD-3) and LD-5 | Enable one CSV-to-PostgreSQL scenario after validating the operator's scratch mapping. Prove exact readback and cleanup on Connect. Exercise cancellation, restart, credential rotation and uncertain publication in the appropriate live or isolated environment. |
| Provider and feature coverage | LD-6 and LD-7 | Add supported route and write mode cases, followed by the integrity and guardrail cases. Record outcome, verification and cleanup for each selected case. Record the reason for each unavailable case. |
| CI, runbook and operator acceptance | LD-8 across increments | Maintain regression evidence as each increment lands. Document fixture setup, permissions, recovery and report sharing. Record the first operator-run Connect report for each supported route and scenario actually exercised. |

The 100 hours are the backlog planning budget. Provider access, scratch approval, and deployment
waiting are external dependencies. Before exposing live writes, confirm the PostgreSQL scratch
identity and grants on Connect. Confirm Foundry scratch creation and cleanup permissions and
Databricks metadata, staging, and compute gates before accepting those provider scenarios.
