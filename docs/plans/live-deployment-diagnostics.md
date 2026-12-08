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
**13h 45m** of the existing 100-hour epic. LD-3 is development-complete;
operator acceptance on NIPR Posit Connect remains pending.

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
2. Add a preview flow to the mounted [Diagnostics routes](https://github.com/eddiethedean/user-token-management-app/blob/f5425dec29be28c2ae862a74a76d49f0e63636ba/app/ui/routes/diagnostics.py).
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

### Data Mover: Copy a sanitized support report (LD-4)

[CDO-5047](https://idstjira.socom.mil/jira/browse/CDO-5047) · Depends on CDO-5031, CDO-5037 (LD-2),
and CDO-5042 (LD-3). **7h** of the existing 100-hour epic. The implementation is available;
operator acceptance on NIPR Posit Connect remains pending.
See the [administrator story guide](../stories/live-deployment-diagnostics-support-report.md).

**User outcome:** An administrator can reopen a diagnostic run, preview the exact plain-text
report that will leave the deployment, and copy or download it for support. A developer
without NIPR access receives actionable, correlatable evidence of what ran, what was blocked,
and what still requires reconciliation, without receiving credentials or identifying provider
or customer data.

#### Implementation baseline and story boundary

- The current readiness formatter, `format_readiness_report` in
  [live_diagnostics.py](../../app/services/live_diagnostics.py), already exports a fixed subset
  of persisted check outcomes, suite IDs, application build/mode, timestamps, compute states,
  schema revision, and basic child status. The owner-scoped
  [Diagnostics page and download route](https://github.com/eddiethedean/user-token-management-app/blob/f5425dec29be28c2ae862a74a76d49f0e63636ba/app/ui/routes/diagnostics.py) already offer
  **Copy report**, a clipboard-failure text area, and **Download report**. Preserve these
  working capabilities rather than designing a second diagnostic engine.
- LD-2 supplies durable suite/child outcomes, and LD-3 supplies approved preview and resource
  lifecycle records. Use these existing records as the source of report evidence. Before this increment, the
  export did not provide a complete versioned report contract, fixture/scenario and
  per-check timing evidence, current cleanup/reconciliation facts, or always-visible manual
  preview with owner-authorized child navigation.
- The existing [diagnostic event dictionary](../diagnostics-event-dictionary.md) and structured
  application logs remain the in-deployment troubleshooting source. Export only the small
  approved projection; never include a raw log dump or a credential or provider payload.
- LD-4 adds reporting and correlation only. It must not enable live writes, start compute,
  contact providers, create new pipelines, or decrypt saved credentials to build a report.
  LD-5 and LD-6 populate the transfer-specific evidence when their scenarios are delivered.
  Tests in LD-4 may use isolated synthetic child/resource records; a readiness-only report
  must not imply that a transfer or readback took place.

| Task | Original estimate | Implementation focus |
| --- | ---: | --- |
| LD-4-T01 · Define the versioned support report and result vocabulary | 2h 15m | Typed export projection, stable statuses, evidence provenance and support references |
| LD-4-T02 · Render the report preview and copy action | 2h 15m | One canonical text artifact, owner-scoped UI, clipboard/manual selection and download |
| LD-4-T03 · Verify export allowlisting and support correlation | 2h 30m | Synthetic regression fixtures, authorization, report parity, log correlation and documentation |
| **Total** | **7h** | Existing estimates and task scope preserved |

#### LD-4-T01 · Define the versioned support report and result vocabulary

1. Introduce a reporting service (for example `app/services/diagnostic_reports.py`) with a
   versioned report contract (`report-v1`) independent of the application version and suite
   version. Extract the readiness formatter into or delegate to this service. Build a typed,
   allowlisted projection from the owned `LiveDiagnosticRun`, its persisted checks, verified
   `LiveDiagnosticChild`/pipeline-run links, and tracked `LiveDiagnosticResource` states.
   Include an associated accepted preview only if it is bound to that same suite. Do not
   serialize ORM objects, approval manifests, credential bindings, or arbitrary JSON details
   into the export. Keep the current persistence schema wherever the required safe facts
   already exist; add narrowly typed result fields at record time where needed.

2. Define and document the export contract. Values must come from the named internal source
   and have the prescribed type, vocabulary and bounds. Omit unavailable facts or label them
   explicitly as unavailable; do not infer success, zero rows, or cleanup from absent fields.
   Use one stable order (header, summary, checks in suite order, linked child outcomes, cleanup
   summary), UTC ISO timestamps, measured nonnegative durations, and a trailing newline.

   | Report section | Allowed fields and provenance |
   | --- | --- |
   | Header | Report format, stored application build, suite version, known fixture ID/version if executed, demo/live mode, generated suite support reference, stored start/end time and measured elapsed time. Never substitute the current build or config for historical evidence. |
   | Summary | Known run outcome, consistent counts by result status, blocked/skipped/unsupported/cancelled reason counts, unresolved reconciliation/cleanup count. |
   | Checks | Registered check/scenario ID and fixed label, canonical provider/direction and write mode where applicable, stage, stable outcome and reason codes, fixed explanatory message, UTC check timestamps/duration, permitted named gate booleans when observed, and app-issued support reference. |
   | Diagnostic child | Verified owner-and-suite-linked generated pipeline-run reference, typed status/stage, measured expected/observed synthetic-fixture row or byte counts, verification outcome, destination impact, and reconciliation state separately. Include a bounded numeric HTTP status or recognized SQLSTATE only when recorded as a structured error fact. |
   | Resource lifecycle | Aggregated or per-scenario cleanup state, automatic/manual policy, confirmed removal or remaining hold; no resource locator, remote identity, approval digest, or provider-generated identifier. If no resources were produced, distinguish not applicable from unknown. |

3. Use the existing persisted readiness and pipeline vocabulary as the input contract. Map
   successful/passed results, failed, blocked, missing credentials, disabled provider,
   skipped, unsupported, cancelled, and interrupted to distinct user-readable states with
   a fixed reason for checks that did not run. Keep `completed_with_gaps` separate from
   `completed_with_failures`. Treat pending/running and incomplete evidence honestly; a
   child success must not imply verification, removal, or resolved reconciliation. Represent
   an unknown outcome with a fixed unavailable/unknown state rather than printing its
   underlying value. Where new report-only categories are needed, map prior persisted
   codes explicitly; do not rewrite legacy results merely to match the presentation.

4. Validate each field according to its semantic provenance: registered scenario and reason
   codes, known application release/suite/fixture version contracts, known schema revisions,
   bounded numbers and booleans, valid persisted UTC times, and actual app-issued references
   linked to the selected suite. A text-shaped value alone is not sufficient to establish
   provenance. Do not export arbitrary labels, upstream reference strings, usernames, database
   IDs other than allowed app-generated support references, or unrecognized field values.
   Unknown, malformed, or old result records degrade to fixed unavailable evidence without
   crashing or disclosing their raw contents. Avoid using arbitrary exception text even
   if it has already passed general log redaction.

5. Preserve support correlation: reuse the suite run ID and the app-issued check/support
   reference recorded by diagnostic logging (and linked child run IDs when verified).
   Ensure the in-deployment `run_id`/`reference_id` searches described in the event
   dictionary locate the corresponding evidence. If a check lacks a support reference or
   typed HTTP/SQL status today, record the safe correlation facts when that check completes
   rather than recovering them from raw logs at export time. Report gate states as recorded
   named booleans, not environment variables or runtime configuration dumps.

**Acceptance:** One deterministic, versioned plain-text representation of persisted evidence
distinguishes all required outcomes, labels demo runs, includes build and safe correlation
references, and separates verification, destination impact, and cleanup/reconciliation.
Unknown/legacy/corrupt values remain safe and readable. Read-only reports do not claim that
future transfer cases executed. Generating or reopening a report has no provider side effects.

#### LD-4-T02 · Render the report preview and copy action

1. Reuse the owner-scoped `/admin/diagnostics` and
   `/admin/diagnostics/runs/{run_id}/report` route. Keep reporting inside the existing
   mounted page, with administrator role and owner checks on all requests. In-progress
   runs retain their progress UI. Match the current terminal-only report controls by
   offering preview/copy/download once the run reaches a terminal state. Apply the same
   rule to direct download requests (return an owner-authorized fixed conflict response
   while work is active). Update existing export tests to complete the suite before
   requesting its report. Preserve completed, cancelled, interrupted and gap/failure
   results in history.
2. Render a clearly labeled **Support report** section for the selected terminal run.
   Display the exact canonical plain text in a readonly/selectable area, with a short
   explanation that it is sanitized and manually shared through the approved support
   channel. Do not require JavaScript or clipboard access to preview, select or download
   the report. Keep the report separate from in-deployment details and exact provider
   resource locations. When an older run has missing evidence, show its unavailable
   values rather than filling them from the current run.
3. Derive copy, manual selection and UTF-8 plain-text download from the same canonical
   formatter. The browser should copy the displayed text (including line breaks and
   trailing newline), not HTML or another reconstructed string. Reuse the clipboard
   handler in [app.js](https://github.com/eddiethedean/user-token-management-app/blob/f5425dec29be28c2ae862a74a76d49f0e63636ba/app/static/app.js); announce success or failure accessibly,
   and when clipboard permission is denied, focus/select the existing readonly text for
   manual copying. Keep a constant safe attachment filename, `Cache-Control: no-store`,
   plain-text response content type, and correct mounted route links. Copy itself must
   not make a provider request or submit an application mutation.
4. Add diagnostic child-run navigation to the in-deployment page using existing mounted
   pipeline run review routes and a verified owned/linked child. Do not expose actual
   resource locators, internal URLs, or navigational parameters in the exported text,
   and do not permit generated diagnostic definitions to reappear in ordinary pipeline
   authoring or launch controls. If linked evidence is absent, show unavailable rather
   than an unverified link. Reopening a run after cleanup/reconciliation changes may
   reflect the newly persisted state; for an unchanged evidence snapshot, preview, copy,
   manual selection and download must be byte-for-byte equivalent after UTF-8 encoding.
5. Review readability and keyboard access at the existing desktop widths (1280 and 1440)
   in both light and dark themes. Ensure report text wraps/scrolls without expanding the
   workspace, copy/download are correctly named, selection works after HTMX navigation,
   and status announcements do not steal focus on success.

**Acceptance:** An administrator can open an owned completed run and review, copy, select,
or download one identical sanitized report. Clipboard denial preserves the manual path.
Internal links locate only the authorized child run. Cross-owner, non-admin, unauthenticated,
and unavailable-run requests cannot disclose report content. Connect-mounted pages and
desktop modes work; existing readiness/polling and history behavior remain intact.

#### LD-4-T03 · Verify export allowlisting and support correlation

1. Add focused formatter tests (for example `tests/test_diagnostic_reports.py`), preserving
   the existing [live diagnostic tests](../../tests/test_live_diagnostics.py). Cover a
   readiness-only report, a demo report, all failure/gap/cancellation/reconciliation states,
   and isolated child/cleanup evidence from LD-2/LD-3. Assert correct versions, order, UTC
   times, counts, reason mappings, unavailable values and independent outcome dimensions.
   Exercise legacy, partially missing, malformed, and unknown evidence and confirm the
   formatter returns a bounded readable report without arbitrary values.
2. Use only synthetic canary values in report tests. Populate non-exportable data (credentials,
   raw exception messages, request/response headers, URLs/hostnames, object identifiers,
   raw rows/SQL, user IDs, resource identities, approval/credential bindings and unrecognized
   details) in isolated fixtures. Assert canaries are absent from the entire rendered export,
   copied text and downloaded bytes, including when data is recorded under an otherwise
   recognized check. Assert only semantically validated support references and safe facts
   remain. Never place live credentials or NIPR data into development tests or logs.
3. Test page and download with different administrators, ordinary users, unauthenticated
   requests, expired or unavailable history, authorized historical child references, and a
   simulated Connect mount. Verify preserved ownership and security headers. Assert report
   rendering does not decrypt credentials or call connector, compute, queue or write
   operations. Use structured audit/log fixtures to locate the exact check and child using
   the exported safe references; distinguish the export from the separate redacted
   administrative logs.
4. Extend the existing [desktop Chromium suite](../../tests/e2e/test_desktop_browser.py):
   verify visible preview, successful clipboard copy, clipboard denial and manual selection,
   download parity and reopened history, plus correct mounted link behavior in HTTP tests.
   Assert no duplicate/stale report appears after navigation and no browser errors. Use
   simulated fixture/child records where the future transfer scenarios do not yet exist.
5. Update the event dictionary, configuration/troubleshooting and user guide as needed; add
   a dedicated LD-4 story page and link it from the epic after implementation, including the
   sanctioned manual sharing workflow and a synthetic example. Run the locked local
   `uv run --locked --extra dev make check` gate and GitHub CI on Python 3.11–3.13.
   Keep operator acceptance on NIPR Posit Connect separate from local/demo evidence.

**Acceptance:** The synthetic regression suite proves allowlisting, byte equivalence and
correlation across every output surface; all tests and CI coverage gates are green. Developer
support can use the exported reference to identify the corresponding in-deployment run or
ask the operator to retrieve the relevant structured log facts, without receiving restricted
provider data. An actual Connect administrator must separately confirm the preview, copy,
download and approved sharing workflow for deployment acceptance.

#### Delivery and acceptance evidence

| Evidence | Environment |
| --- | --- |
| Versioned projection, outcome mapping, unknown/legacy handling, deterministic report, synthetic canaries | Unit tests and persisted run/child/resource fixtures |
| Owner scope, mounted routing, no-store download, linked-run availability, correlation to structured events | HTTP/application integration tests |
| Exact preview/copy/manual/download parity, clipboard permission denial, desktop light/dark and keyboard review | Chromium desktop tests and visual review |
| No provider calls or credential use when opening or exporting reports; readiness and retention regressions | Unit/integration tests and existing local/CI gates |
| Admin shares one sanitized report through the approved channel; support uses generated references to locate in-deployment evidence | NIPR Posit Connect; operator confirmation pending access |
| Live synthetic transfer verification and its final cleanup evidence | LD-5 onward; report consumes persisted results when delivered |

Order: T01 defines the allowlist and canonical formatter; T02 reuses that exact formatter for
every surface and links to authorized internal evidence; T03 proves the contract against
synthetic fixtures and documents the operator workflow. Keep the full suite and existing
coverage thresholds passing. No additional live transfer launch or operator configuration
is needed to complete LD-4 development.

### Data Mover: Run and verify the CSV to PostgreSQL smoke transfer (LD-5)

[CDO-5054](https://idstjira.socom.mil/jira/browse/CDO-5054) · Depends on CDO-5031, CDO-5037 (LD-2), CDO-5042 (LD-3), and CDO-5047 (LD-4).
**10h 30m** of the existing 100-hour epic. The smoke workflow is implemented; live
operator acceptance on NIPR Posit Connect remains pending.
See the [administrator story guide](../stories/live-deployment-diagnostics-postgresql-smoke-transfer.md).

**User outcome:** An administrator selects an operator-approved PostgreSQL scratch
connection, reviews and accepts an exact synthetic CSV-to-table preview, and runs one
small transfer from the deployed app. They can see it queue, execute, verify the actual
destination values, and settle its scratch target. They can reopen the outcome and copy
a safe report that distinguishes connection readiness, pipeline execution, readback,
destination impact, cleanup, and outstanding reconciliation.

#### Implementation baseline and story boundary

- [LD-2](../stories/live-deployment-diagnostics-durable-execution.md) supplies durable
  admission, child dispatch, idempotent enqueue, cancellation, restart recovery and
  retention. Reuse `create_diagnostic_run`, `dispatch_diagnostic_child`,
  `reconcile_diagnostic_children` and the existing pipeline worker/supervisor; do not
  add an independent transfer engine or execute a transfer inside an HTTP request.
- [LD-3](../stories/live-deployment-diagnostics-scratch-resources.md) supplies
  `DIAGNOSTIC_SCRATCH_APPROVALS`, credential-revision binding, read-only preview,
  unique target allocation, and the resource ledger. The [accept-preview route](https://github.com/eddiethedean/user-token-management-app/blob/f5425dec29be28c2ae862a74a76d49f0e63636ba/app/ui/routes/diagnostics.py) accepts a preview;
  the separate smoke launch action creates the durable suite. Preview acceptance alone
  remains non-mutating.
- [LD-4](../stories/live-deployment-diagnostics-support-report.md) supplies a versioned report,
  verified child links, live progress display and cleanup totals. Extend its registered
  scenario and evidence vocabulary; do not export the synthetic row contents, target
  locator, credentials, PostgreSQL object identity or raw provider error.
- The preview currently binds a symbolic `ld3-synthetic-v1` / version `1` fixture
  locator. The actual [CSV connector](../../app/connectors/csv_source.py) and
  [worker](../../app/worker.py) require an ordinary owner-scoped
  `CsvUploadLocator` with an upload ID and checksum. Bridge these representations
  through validated fixture provenance, not by weakening the preview comparison.
- The normal PostgreSQL replace writer supports existing-table replacement. LD-5 permits
  only a newly created, uniquely allocated table in an approved, already-existing schema.
  A preview showing that a name is free is not a guarantee that it stays free; the
  executable writer boundary must enforce create-only behavior.
- The normal transfer engine supplies measured transfer counters and its own verification.
  Those do not establish exact fixture readback. The diagnostic worker must persist its
  separate readback evidence before scratch cleanup, and the suite must not finish early
  while that outcome is pending.
- LD-5 enables only the fixed CSV → PostgreSQL scenario. Existing readiness runs and
  other providers' preview behavior stay intact. Existing-target append, upsert and replace,
  cross-provider cases, remote source fixtures, the full type/guardrail matrix and other
  writers' cleanup belong to LD-6/LD-7. No arbitrary upload, schema, query or target name
  can be supplied to this scenario.

| Task | Original estimate | Implementation and evidence |
| --- | ---: | --- |
| LD-5-T01 · Build the versioned CSV and PostgreSQL fixtures | 2h 15m | Deterministic fixture bytes, expected typed state, checksums, approved preview binding, owner-scoped CSV materialization |
| LD-5-T02 · Run CSV to PostgreSQL using the normal pipeline | 2h 30m | Explicit launch, create-only scratch policy, durable suite and child dispatch, presentation and recovery |
| LD-5-T03 · Compare PostgreSQL readback and clean up | 3h 15m | Bounded exact readback, independent evidence and resource settlement, sanitized report |
| LD-5-T04 · Prove the smoke path and recovery on Connect | 2h 30m | Unit, isolated real PostgreSQL, demo/browser, mounted deployment and operator acceptance evidence |
| **Total** | **10h 30m** | Existing estimates and scope preserved |

#### LD-5-T01 · Build the versioned CSV and PostgreSQL fixtures

1. Add a single code-owned smoke fixture manifest and deterministic UTF-8 CSV payload.
   Preserve the existing preview IDs `csv-smoke-v1` and `ld3-synthetic-v1` (version `1`).
   Define its fixed header, byte checksum, row count, expected normalized PostgreSQL schema
   and expected typed rows independent of the transfer implementation. Freeze the exact
   bytes in a test; changing them requires a new fixture version, not a runtime-dependent hash.

   The v1 fixture has six rows with a unique integer key and representative small, synthetic
   values covering text, signed integers, exact fixed-scale decimals, booleans, and an optional
   text value. The following is the planned canonical dataset; use LF line endings and no
   user-provided substitutions.

   | id | label | units | amount | active | note |
   | ---: | --- | ---: | ---: | --- | --- |
   | 1 | alpha | 10 | 12.50 | true | sample |
   | 2 | beta | 0 | 0.00 | false | null |
   | 3 | gamma | -3 | -7.25 | true | sample |
   | 4 | delta | 7 | 100.01 | false | checked |
   | 5 | epsilon | 42 | 19.90 | true | null |
   | 6 | zeta | 1 | 0.05 | false | checked |

   Encode null notes as empty CSV fields according to the existing parser's null contract.
   Use the normal CSV profiling and typed extraction services; pin an independently specified
   destination schema with the supported types (integer, text, fixed-scale numeric, boolean),
   unique `id` key and nullable note. Verify compatible PostgreSQL type normalization,
   numeric precision/scale and constraints, not display-name equality. Use supported column
   type overrides only where necessary. Full timestamp/cast/batch cases belong to LD-7.

2. Bind the manifest ID/version and checksum to new executable PostgreSQL previews and their
   existing request/approval digest, destination endpoint and credential revision. Validate
   that the manifest fits both the operator's row/byte cap and the app transfer limits. Keep
   existing preview records readable; a legacy accepted preview without the required executable
   fixture binding must be regenerated before launch (never silently promoted). Reject
   mismatched fixture, scenario, type/schema, content, target or write policy before any remote
   mutation. Preserve non-PostgreSQL preview support without enabling those scenarios.

3. Materialize only the fixed bytes via the normal
   [CSV upload/inspection code](../../app/services/csv_uploads.py). Persist a stable owner- and
   suite/check-bound upload reference, with checksum in the immutable pipeline snapshot and
   matching concrete `CsvUploadLocator`. Use an explicit durable fixture link or narrowly
   scoped persistence addition if existing records cannot represent it safely. Validate actual
   bytes, parsed schema, row count, upload owner and binding at dispatch and worker claim;
   never accept an ordinary upload simply because its filename or claimed checksum matches.
   Reuse the same materialization on retry/recovery. Keep generated artifacts out of ordinary
   authoring; prune unused synthetic artifacts only when no retained diagnostic or pipeline
   evidence refers to them. Preserve ordinary CSV upload and pipeline behavior.

**Acceptance:** A valid versioned preview resolves to precisely the expected six typed rows
and executable source locator. Changed bytes, metadata, ownership, bindings or exceeded
limits block execution before a write; retries reuse one fixture/artifact and do not create
ordinary saved pipelines. Existing LD-3 and LD-4 historical evidence remains readable.

#### LD-5-T02 · Run CSV to PostgreSQL using the normal pipeline

1. Add a distinct **Run CSV to PostgreSQL smoke transfer** action to an accepted, current
   PostgreSQL preview. Make the preview show the fixture/version, expected count, exact
   generated scratch table, create-only intent, caps and cleanup policy. Clearly explain
   that acceptance is not execution and that this action writes synthetic data only.
   Use the existing mounted action/polling patterns, admin/owner authorization and CSRF.
   Unsupported provider previews, expired/stale/blocked previews and busy deployments get a
   clear non-mutating response and a route back to Connections/preview setup.

2. Admit one smoke suite atomically with its accepted preview and immutable scenario intent,
   using the deployment-wide active slot, owner submission key and preview binding. Duplicate
   clicks, concurrent app processes and retried submission of the same preview reopen the
   same suite; changing the scenario/preview under a submission key conflicts. A new attempt
   after a terminal suite requires a fresh preview and unique scratch target, not replaying
   the prior write. Recheck current role, approval, endpoint, slot revision, route/writer gate,
   limits, prerequisite availability, and no unresolved target hold under the appropriate
   admission/worker checks. Maintain normal read-only connection check behavior.

3. Register a fixed smoke suite version (for example `csv-postgres-smoke-v1`) and
   check key `diagnostic.transfer.csv_postgres_smoke`, separate from legacy synthetic child
   checks. Check deployment database/schema/private spool and relevant PostgreSQL readiness
   before dispatch. Independent readiness suites still exercise all configured providers;
   launching this smoke scenario must not start unrelated providers' compute.
   Use the existing header/history/progress/polling and stable report reference; no report-time
   network activity. Add the known suite/check/fixture mapping to the LD-4 vocabulary.

4. Generate one hidden suite-bound normal pipeline definition with the concrete CSV locator
   and fixed PostgreSQL write policy for that unique new table. The current pipeline
   contract represents PostgreSQL target creation using `destination_create=true` with
   a `PostgresReplacePolicy`; retain that normal route contract only with the explicit
   diagnostic create-only invariant described below, and do not permit schema recreation.
   Use the existing [read-only pipeline preflight](../../app/services/pipeline_preflight.py),
   `prepare_diagnostic_child` / `dispatch_diagnostic_child`, resource intent and
   [enqueue_run](../../app/services/pipeline_runs.py). Persist/validate the approved exact
   definition, policy, fixture binding and target identity before enqueue and revalidate
   on claim. Recover a pre-existing artifact/definition/intent/run by durable identity;
   no second child can be enqueued after a split commit. Preserve actual worker claim,
   timestamps, stage, progress and destination impact.

5. Add a narrow create-only scratch invariant to the normal
   [PostgreSQL writer](../../app/connectors/postgres.py) for this diagnostic context.
   The approved namespace must already exist; do not implicitly create or modify a schema.
   Require the destination to be absent at execution and publication using an atomic
   create/publication contract that fails if a relation with the name already exists or
   appears concurrently. It must never replace, truncate or drop a preexisting object,
   even if compatible with the fixture. Use validated identifiers and the existing normal
   writer, transaction/reconciliation behavior and bounded time/byte/row checks. Leave
   ordinary replace/create behavior unchanged. If publication is uncertain, retain the
   existing hold and do not automatically retry the write.

6. Reuse existing cancellation and leases. A request before admission/claim prevents new
   writes; during an active child it requests ordinary cancellation and preserves actual
   impact. After publication, cancellation cannot claim the destination is unchanged:
   keep observed evidence and settle the known cleanup obligation or retain a hold.
   Revalidate ownership, approval and credentials before every provider operation;
   stale/unauthorized work must stop and leave unresolved effects available for review.

**Acceptance:** The administrator can launch the one approved smoke scenario under a
Connect mount and reopen its live progress, linked worker outcome and cancellation state.
Duplicate launch/recovery produces one fixture, one generated definition, and at most
one child/write. Occupied/changed targets or failed prerequisites block safely; normal
connection checks, ordinary saved pipelines and other provider launch gates are unchanged.

#### LD-5-T03 · Compare PostgreSQL readback and clean up

1. After the normal pipeline publishes, identify the exact target using the driver's
   confirmed publication identity and the bound resource ledger. Before removing it,
   perform a bounded read-only PostgreSQL readback through the normal connector (add a
   narrowly-scoped readback method if necessary). Verify the approved unit of work,
   the same ownership/revision, the exact bound endpoint/relation, and its published
   identity; do not read unrelated tables or query arbitrary input. Use a consistent,
   time-limited observation; cap rows to the expected count plus an overflow sentinel
   and cap bytes using the stricter diagnostic/app limits. If the approved row cap equals
   the expected count, use a bounded overflow/existence observation rather than loading
   an extra row. If limits, identity, unavailable schema metadata or permissions prevent
   a complete observation, record incomplete verification.

2. Compare the result in memory with the fixture manifest by unique key, independent
   of physical row ordering. Require the exact key set (no duplicates or extras), all
   typed values including decimal scale/precision and nulls, expected row count, normalized
   schema and relevant constraints. Reject wrong values with matching counts. Retain
   only bounded facts: expected/observed counts if measured, schema/value match booleans,
   approved mismatch category/count, fixed reason code, timestamps and a safe reference.
   Never persist/log/export actual readback rows, raw database errors, object names or
   checksums in the external report. Record typed HTTP/SQLSTATE only through existing
   safe record-time validation.

3. Persist readback state (pending, verified, mismatch, incomplete or not attempted)
   independently of normal pipeline state and destination impact in the existing child
   verification/check evidence; set `diagnostic_readback_verified=true` only for a
   complete exact comparison. Update the LD-4 child projection and report vocabulary
   to display those outcomes honestly, including unavailable counts instead of zero.
   The normal pipeline's successful write may coexist with a failed diagnostic mismatch
   or incomplete readback. Do not rewrite actual transfer status or impact to manufacture
   a pass. Use registered fixed reasons such as `transfer_verified`,
   `transfer_verification_mismatch` and `transfer_verification_incomplete`; separately
   register the manual/failed cleanup outcomes. Keep one actual child check (and one
   verified child reference); do not invent child links for readback or cleanup phases.
   The parent supervisor must wait for durable readback/resource settlement before finalizing
   the smoke suite and use all required facts in its rollup; a terminal child alone is not enough.

4. Reuse the LD-3 resource state machine and `cleanup_tracked_resource` after persisting
   verification evidence. Track confirmed identity and ownership before any removal. For
   automatic cleanup, remove only the exact created scratch table and verify absence; for
   manual cleanup, report the outstanding action and keep the target hold until an authorized
   operator resolves it. When readback mismatches or is incomplete but a created target is
   conclusively identified, cleanup is still independently attempted according to the
   accepted policy. Never claim removal if absence/identity cannot be verified. A rollback
   with confirmed absence is cleanup not required; unknown publication, target identity,
   permission or cleanup results remain unresolved. Cleanup failures never erase verified,
   mismatched or incomplete readback evidence.

5. Cover the worker-terminal/verification/cleanup split-commit window. If the app stops
   after the write, recovery may finish bounded readback or identity-checked cleanup
   of the existing committed target using a current approved binding; it must not enqueue
   or publish a second transfer. Persist outcomes/phase before advancing the suite so
   repeated reconciliation cannot repeat writes or misreport cleanup. If recovery cannot
   establish the outcome, retain the hold and mark the missing evidence honestly. Preserve
   the approved deadline, role/cancellation checks, and retention of unresolved evidence.

| Observed outcome | Diagnostic result and cleanup evidence |
| --- | --- |
| Normal child succeeds, all six typed rows and schema match, automatic cleanup confirms removal | Transfer verified; cleanup removed; smoke succeeds when required prerequisites pass. |
| Child succeeds, row/key/value/schema mismatch | Transfer executed but verification failed; cleanup outcome separate; suite completed with failures. |
| Child succeeds, read permission missing or observation incomplete | Transfer executed; verification incomplete with fixed reason and unknown facts where necessary; suite completed with gaps. |
| Verification passed, automatic cleanup fails or publication/identity is uncertain | Preserve known transfer/readback facts; cleanup/reconciliation unresolved; suite completed with failures. |
| Verification passed, manual cleanup was approved | Transfer verified; manual action and hold remain visible; suite records completed with gaps at finish. A later authorized disposition updates resource evidence without erasing the recorded run outcome. |
| Preflight blocked or cancelled before any write, confirmed no resource | No verified transfer; blocked/cancelled outcome and cleanup not applicable (only if absence is established). |

**Acceptance:** Correct typed values pass; altered values, duplicate/missing keys or wrong schema
cannot pass even with identical row counts. Missing permission records incomplete verification.
The report and reopened UI agree on the separate transfer, readback, impact and cleanup states;
there is no premature pass or automatic duplicate write after a restart. A failed cleanup leaves
the exact obligation visible and protected independently of the transfer result.

#### LD-5-T04 · Prove the smoke path and recovery on Connect

1. Add unit tests for manifest immutability, exact typed comparison, fixture binding and
   bounds; test schema/value/key mismatch, null/decimal handling, malformed historical
   evidence, and safe protocol/report projection. Extend focused diagnostic, profile,
   PostgreSQL writer and pipeline worker tests rather than duplicating test harnesses.
2. Use isolated migrated SQLite for owner/UI/orchestration tests and temporary real PostgreSQL
   for the actual CSV → PostgreSQL path. Exercise the real connector, ordinary preflight,
   worker claim, persisted expected/observed facts, automatic cleanup and manual cleanup.
   Ensure a preexisting or concurrently created scratch relation and a sibling table are
   unchanged. Simulate failures in isolated test databases only: stale preview/credential,
   no permission, disabled writer, mismatch, cancellation, dispatch interruption,
   interruption after publish and before readback/cleanup, cleanup failure and uncertain
   outcome. Verify one dispatch and no target reuse while a hold remains.
3. Use the existing desktop Chromium and mounted HTTP harnesses to validate the separate
   launch action, disabled/blocked states, duplicate clicks, polling, history/reopen,
   cancellation, child navigation, preview/copy/download parity, and light/dark layout.
   Exercise wrong-role and other-owner requests; the app must not display the executable
   scenario to an unauthorized user. Test preview-only and ordinary readiness regressions.
   Use only synthetic fixtures/credentials and disposable targets in local development/CI.
4. Provide a dedicated administrator story guide after implementation (including the
   assigned Jira key once supplied), refresh epic guidance, configuration/troubleshooting
   and safe support-report examples, and update relevant desktop screenshots. Document
   how an operator configures the exact PostgreSQL endpoint and dedicated existing scratch
   schema, minimum required grants, limits, accepted cleanup policy and how to distinguish
   a verified transfer from a pending hold. Do not instruct operators to use production
   tables, the application database or other people's connections.
5. Run the full locked `uv run --locked --extra dev make check` quality gate locally
   and in CI, including existing critical coverage thresholds, temporary PostgreSQL,
   Posit mount checks, demo and desktop browser tests. On authorized NIPR Posit Connect,
   have an operator preview and explicitly run the approved six-row smoke scenario,
   reopen it, confirm exact readback and cleanup using in-deployment evidence, and
   share only the sanitized LD-4 report. Exercise cancellation/restart at safe points only
   with operator permission and an isolated target; use local fault injection for ambiguous
   publication rather than deliberately disrupting the live deployment. Record the
   environment and safe suite/child references, expected/observed counts, independent
   verification, cleanup outcome and any remaining acceptance gaps.

**Acceptance:** Local real-PostgreSQL and CI evidence establish the complete path and
safe recovery; live acceptance is a separate operator observation. No synthetic demo,
isolated PostgreSQL test or mocked connector is presented as a successful NIPR transfer.
If access, approvals, credentials or permission are unavailable, mark the specific live
acceptance case pending and keep the development result distinct.

#### Delivery order and acceptance evidence

T01 freezes the manifest and executable fixture binding; T02 admits and dispatches the
single approved create-only child; T03 verifies and settles it without replay; T04 proves
the integrated behavior and documents operator acceptance. Do not expand beyond the one
smoke scenario until LD-5's safety and evidence contracts are in place.

**Review hardening:** Keep the accepted preview reserved while its bound suite is active,
including after preview expiry and before resource intent is recorded. Renew and fence the
settlement lease through readback and cleanup; stale supervisors must not commit phase facts.
Recheck application-database exclusion at launch, execution and cleanup. Persist diagnostic
origin on pipeline runs (migration `0032_diag_run_origin`) so administrator-only child history
survives suite retention. Apply the stricter preview and deployment readback limits, require
consistent typed evidence before reporting verification, and project allowlisted mismatch
and limit reasons rather than raw provider values.

**Development validation (December 2, 2026):** The locked local quality gate passed
1,319 application tests, 25 demo tests and two desktop browser workflows, including
the rendered Markdown/reference-link, settings inventory and schema-head regressions. Disposable
real PostgreSQL tests exercised verified readback, automatic and manual cleanup,
wrong-value detection with unchanged counts, missing/extra/key/schema mismatches,
byte-limited and denied readback, failed cleanup, a newly occupied target and recovery
after publication. Demo tests covered cancellation, fixture and credential changes,
expired bound previews, changed application database settings, inconsistent persisted
evidence, lease loss during readback and cleanup, and post-retention authorization.
Migration and mounted tests confirmed historical classification, owner and CSRF access.
All coverage gates (including the two new smoke modules) passed: aggregate coverage
82.78% and branch coverage 72.01%. The
[desktop capture metadata](../screenshots/diagnostic-smoke-capture.json) records
the simulated demonstration. The [CI run for release `021226.1`](https://github.com/eddiethedean/user-token-management-app/actions/runs/46925900330) passed on Python 3.11, 3.12 and 3.13. NIPR operator acceptance remains pending.

| Evidence | Environment |
| --- | --- |
| Manifest, upload binding, exact comparison, malformed evidence and bounds | Unit and persistence tests |
| Actual typed CSV load, strict new-table creation, readback, cleanup and sibling preservation | Temporary real PostgreSQL integration (local/CI) |
| Admission, dispatch/recovery, role/credential changes, cancellation, retention and uncertain write handling | Isolated supervisor, worker and database tests |
| Mounted launch, consent, progress and history, clipboard/download parity, desktop themes | HTTP integration and desktop Chromium |
| One verified approved scratch transfer and its confirmed or explicitly outstanding cleanup | Actual NIPR Posit Connect; pending operator access |
| Sanitized report correlates to internal suite/child/log evidence without restricted values | Automated tests plus operator report-sharing acceptance |

### Data Mover: Expand route and write mode coverage (LD-6)

[CDO-5058](https://idstjira.socom.mil/jira/browse/CDO-5058) · Depends on CDO-5054 (LD-5), CDO-5042 (LD-3), CDO-5047 (LD-4), and CDO-5037 (LD-2).
**18h** of the existing 100-hour epic. **Implemented locally; NIPR deployment acceptance pending.**
Keep the five existing task IDs, names, estimates, and acceptance scope; see the [issue export](../../artifacts/jira/data-mover-live-diagnostics-issues.csv).

**User outcome:** An administrator can preview and explicitly run approved synthetic
transfers across configured provider directions and destination write policies, see which
cases cannot run and why, verify what actually arrived, and identify any outstanding cleanup.
A failed or unavailable provider does not make unrelated routes disappear. The report distinguishes
a successful connection, a successful write, verified destination content, and settled resources.

#### Refinement baseline and story boundary

At the start of LD-6, version `021226.1` provides LD-5's fixed CSV-to-new-PostgreSQL scenario; its local implementation
and the [three-version GitHub CI run](https://github.com/eddiethedean/user-token-management-app/actions/runs/46925900330)
passed. Actual NIPR Connect operator acceptance remains pending.

- [Registry](../../app/connectors/registry.py): `listed_capabilities`, `route_allowed`,
  and `writer_enabled` are the existing source/destination and policy authorities.
  Discover supported pairs from the runtime registry; never make a provider writable because
  it appears in a diagnostic matrix.
- [Scratch approval and preview](../../app/services/diagnostic_scratch.py) currently bind one
  destination approval, exact source selector, credential generation, create-only target, bounded
  limits, and cleanup policy. Cross-provider sources, existing-target policies and optional
  Foundry folder provisioning need explicit, versioned extensions; current approvals must
  remain strict and readable, not implicitly expanded.
- [Durable suite and child supervisor](../../app/services/live_diagnostics.py),
  [models](../../app/models.py), [enqueue](../../app/services/pipeline_runs.py), and
  [worker](../../app/worker.py) provide the normal execution, leases, single deployment-wide
  admission slot, one active or uncertain child per suite, and ownership/retention contracts.
  The pre-LD-6 smoke admission compares a single suite binding to one preview. LD-6 introduces
  a versioned per-case binding contract rather than weakening that comparison.
- [LD-5 fixture](../../app/services/diagnostic_smoke_fixture.py),
  [settlement](../../app/services/diagnostic_smoke.py), and [report projection](../../app/services/diagnostic_reports.py)
  establish deterministic synthetic materialization, independently verified typed readback, and
  fenced settlement. Reuse the contracts; keep historical smoke and readiness reports unchanged.
  Only PostgreSQL currently implements the identity-conditional diagnostic cleanup adapter.
  Foundry and Databricks diagnostic destination disposal remains manual unless a separately
  proven, explicitly approved adapter is available.
- LD-6 proves the route and write-policy matrix using small canonical fixtures. LD-7 owns the
  broader scalar/cast/timezone/batch, empty-source, sensitivity-review, Hash/Remove and opt-in
  live cancellation scenarios. LD-8 owns consolidated release and operator acceptance.
  Do not introduce arbitrary uploads, arbitrary query/SQL entry, production data inspection,
  scheduled transfers, alternative transfer engines, or new provider integrations in LD-6.

| Task | Original estimate | Implementation and evidence |
| --- | ---: | --- |
| LD-6-T01 · Generate the route and scenario matrix | 2h 30m | Versioned catalog, selection/preview/launch, durable multi-case execution, safe matrix report and recovery |
| LD-6-T02 · Cover PostgreSQL write modes | 3h 15m | Six cases, seed/operation identity, independent typed value and schema readback, automatic or manual cleanup |
| LD-6-T03 · Cover MSS and MCS-COP scratch writes | 4h 15m | Separate provider cases, committed file replacement, unchanged sibling, explicitly approved optional dataset provisioning |
| LD-6-T04 · Cover Databricks Delta and compute scenarios | 4h 45m | Create/append/replace, staged publication, bounded Delta verification, startup gates and independent cleanup |
| LD-6-T05 · Package remote source fixtures and provider preflight | 3h 15m | Canonical remote fixtures, independently approved source/destination, pre-write verification and integrated acceptance |
| **Total** | **18h** | Original task scope and estimates preserved |

#### LD-6-T01 · Generate the route and scenario matrix

1. Add a server-owned, versioned scenario catalog (for example `route-matrix-v1`) in the
   diagnostic service layer. Each definition has a stable scenario/check key, source and
   destination provider roles, fixed fixture version, required policy and setup phases,
   expected evidence and cleanup eligibility. Registry capabilities determine eligible
   candidates; only registered diagnostic scenario definitions can execute. Distinguish the
   selected destination's logical create intent from the normal connector's write-policy kind:
   PostgreSQL create is a replace-policy pipeline with `destination_create=true`; Foundry
   committed file replace and Databricks Delta create are their own policies.
2. Provide the administrator three explicit matrix selections in addition to existing
   connection checks and LD-5 launch:

   | Selection | Planned cases |
   | --- | --- |
   | CSV fan-out | One representative new-target write to each enabled scratch writer: PostgreSQL create, MSS/MCS-COP committed file write, Databricks create. Readback and cleanup are required evidence. |
   | Remote source verification | Each configured, independently approved remote source to one explicitly selected approved reference sink, using its representative new-target policy. Prefer PostgreSQL when the administrator's approved configuration permits it; do not silently substitute a sink. |
   | Full coverage | All supported directed pairs expanded by the destination's applicable policies, including same-provider routes only with distinct source and destination objects. |

   With the four remote providers and CSV, the current theoretical maximum is **20 directed
   pairs and 55 route/write-policy cases** before capability and approval gates: 30 PostgreSQL
   (5 × 6), 10 Foundry (5 × 2 provider slots × committed file replace), 15 Databricks (5 × 3).
   Optional Foundry dataset creation is up to two separate provider provisioning cases, not new
   route pairs. Compute readiness/start is prerequisite evidence, not a duplicate write case.
   CSV is source-only. Do not multiply optional provisioning or startup by route. No missing,
   disabled, unsupported, unapproved, or blocked candidate is silently dropped or reported
   as passed. Show fixed reason and the relevant source/destination or policy; distinguish
   out-of-scope selections from unavailable selected cases.

3. Extend the existing mounted Diagnostics page with a plan/preview of selected cases,
   proposed generated targets and setup operations, separate approval and explicit launch.
   Accept only server-issued case IDs and approved source/destination mappings; show required
   permissions, bounded row/byte/deadline budgets, startup consent and cleanup before accepting.
   Preview may perform bounded read-only checks but never seed, write, provision, or start
   compute. One launch binds an immutable ordered case selection, manifest and current preview
   digests to a versioned suite. Use the existing database active slot and submission
   idempotency; a repeated launch of the same accepted plan returns the original suite.
   Legacy readiness and single-smoke previews retain their existing behavior. An expired or
   changed unlaunched plan requires explicit preview and acceptance again.

4. Reuse `LiveDiagnosticPreview`, `LiveDiagnosticChild` and `LiveDiagnosticResource` where
   possible. Persist the ordered plan digest and per-case approval/fixture/credential bindings
   in a versioned shape; each executable case references an individual accepted preview,
   and each seed/transfer/provisioning phase has a stable, unique durable identity. If the
   existing bindings/ledger cannot represent a necessary invariant, add only the minimal
   additive migration and backfill/preserve old records; don't repurpose a single-preview
   LD-5 binding or loosen fixture/owner checks. Bind all admitted previews transactionally.
   Keep reservations continuous for accepted active cases even before their resource intent
   exists and after preview expiry. Resource ownership must persist beyond the first seed
   child — no ordinary pipeline or other administrator may write the held target between
   phases. Only exactly bound, authorized phases of that case can use it.

5. Dispatch one child at a time through the normal enqueue/worker. Stable suite/case/phase
   tokens and generated definition/upload identifiers recover the same child after lost
   acknowledgements; never replay publication. Record target/seed intent before the first
   provider mutation. A seed is not a successful route test or an independently disposable
   object: it must settle successfully and verify its expected baseline/identity before the
   selected write phase can start. Do not run final cleanup between seed and operation.
   Renew and fence both execution and settlement leases; check current owner, approvals,
   both credential revisions, endpoint, locators, limits and policy at every phase, before
   publication and before conditional cleanup. Recovery resumes only safe unfinished
   phases of the original plan. If a phase's publication is ambiguous, retain the hold and
   stop further mutating admissions while the existing active/uncertain-child invariant
   forbids dispatch. Record later cases as skipped/blocked with a reason rather than bypassing
   that constraint. A determinate preflight or connection failure blocks dependent cases only;
   unrelated safe cases may continue.

6. Keep one active suite per deployment and existing finite suite deadline (currently 30 min),
   bounded provider timeouts, and row/byte quotas. A full matrix may not fit a single live
   run; allow explicit case groups/subsets and fresh preview/launch for remaining cases, never
   automatically extend deadlines, launch another suite, or retry a published case. Preserve
   which cases were selected, attempted, verified, skipped or not reached at deadline/cancellation.
   Include seed phases in check/ledger budgeting and enforce the report's current 256-check
   bound or explicitly page/version bounded evidence without losing unresolved totals. Do not
   silently truncate a selected matrix or mislabel partial coverage as complete.

7. Display each case's readiness, pipeline child reference(s), actual write/impact, expected
   versus observed row counts when measured, typed/schema verification, and resource states
   independently. Extend the LD-4 allowlist using only catalog-defined labels/scenario keys
   and fixed reason codes, not user-provided names or raw provider output. Keep owner-only
   drill-down, terminal-only report, clipboard/download parity and legacy report-v1 compatibility;
   version extensions explicitly if necessary. Missing evidence remains unavailable, and
   unresolved manual/uncertain cleanup must not hide a verified readback or imply a fully
   settled suite.

**Acceptance:** Deterministic matrix covers all supported route/policy combinations, including
separate MSS and MCS-COP slots, with disabled/missing/unsupported reasons and no CSV destination.
Mounted preview/accept/launch is owner/admin/CSRF protected, creates at most one suite for the
same submission, binds exact approved cases, and performs no writes before launch. Recovery
and cancellation preserve progress, single-child admission, cleanup holds and report parity.

#### LD-6-T02 · Cover PostgreSQL write modes

Use the existing [PostgreSQL connector](../../app/connectors/postgres.py),
[write policies](../../app/domain/locators.py), normal preflight, worker and reversible
transactional staging. Keep LD-5's create-only enforcement for the initial allocation;
a case may update an existing object only if the same suite owns it, the ledger records its
confirmed identity and expected baseline, and the operator approved the requested mode.
A generated name matching the prefix or an occupied newly allocated name is not ownership.

Reuse the six-row synthetic LD-5 input (keys 1–6) and versioned independently specified
baseline manifests. Allocate a fresh case target for every mode, not a shared mutable table.
Seed only suite-created tables through the normal pipeline; use a fixed key and schema.

| Case | Expected behavior and independent verification |
| --- | --- |
| Create | Absent target → exactly the six typed fixture rows and approved schema/key. No existing-table replacement. |
| Append | Seed disjoint synthetic keys (e.g. 7–8); after write, exact union of seed/input with eight rows and unchanged seed values. No duplicate keys. |
| Upsert update | Seed conflicting keys 1–2 with distinct baseline values and sentinel key 7; after write, six fixture keys have incoming values, sentinel unchanged (seven rows). |
| Upsert ignore | Same independently allocated baseline; conflicts retain original values, new keys inserted and sentinel unchanged (seven rows). |
| Compatible replace | Seed a different compatible row set; after write, exactly input rows, no obsolete/sentinel rows, compatible typed schema/key retained. |
| Replace with schema recreation | Seed a suite-owned deliberately incompatible synthetic schema; after approved recreation, exact new schema and fixture rows, old schema absent. Track publication identity transition rather than assuming the original relation identifier survives. |

1. Specify exact typed baseline/expected sets and policy objects
   (`PostgresAppendPolicy`, `PostgresUpsertPolicy` with conflict key and update/ignore action,
   `PostgresReplacePolicy` with require-compatible/recreate). Require approval of create for
   seeding plus the selected write mode, and explicit recreate intent for recreation —
   no unrestricted existing-table privileges. Verify actual baseline immediately before
   operation and require the identity/precondition at the provider's transactional mutation
   boundary. Apply the stricter approval and deployment limits to source, seed, combined
   expected state and destination readback; block cases that cannot fit before writes.
2. Generalize LD-5's identity-bound, bounded readback and fixed typed normalization for
   scenario-specific counts/key sets/schema/value comparisons. Test count-only false positives:
   unchanged conflict value, wrong key, duplicate/unexpected/missing row, wrong schema, and
   unreadable/over-limit results. Store only measured facts and fixed mismatch categories.
   Preserve unrelated scratch tables. For recreation, record old and confirmed new identity
   from normal publication evidence. If publication identity cannot be established, retain hold.
3. Settle with the existing identity-conditional cleaner for automatic approvals, only on
   the confirmed final scratch object, after evidence is durable. Handle manual policy,
   conditional cleanup mismatch/failure, rollback/absent target, interrupted seed, and
   settlement restart without re-creating or touching a replacement/sibling.

**Acceptance:** Disposable real PostgreSQL integrations (all supported policies, separate
seeded targets) prove expected final typed values and schema, correct update/ignore behavior,
no duplicate keys and no unrelated object changes. Occupied targets, changed identity,
unapproved mode, stale baseline, failed preflight/readback and cleanup uncertainty produce
distinct outcomes and retained obligations, not a pass.

#### LD-6-T03 · Cover MSS and MCS-COP scratch writes

Treat MSS and MCS-COP as separate provider slots with independently approved endpoint,
dataset RID and branch bindings. Use the normal [Foundry connector](../../app/connectors/foundry.py),
[MSS adapter](../../app/connectors/mss.py), [MCS-COP adapter](../../app/connectors/mcscop.py),
and committed `FoundryReplaceFilePolicy`. Do not permit preview-upload fallback to count as
committed readback verification.

1. A committed-file replacement case uses an exact generated file in the approved scratch
   dataset/branch. Bind an explicit create/seed and replace approval. Establish absence
   before first publication, persist intent, seed the known synthetic file using ordinary
   writer flow, verify committed baseline/identity, and then replace only that same
   suite-owned path through the normal writer. Never replace the dataset or broad file
   selection. Explicitly bind an approved sibling fixture file (operator-provisioned or
   separately tracked suite-created fixture); inspect bounded committed evidence before
   and after replacement to prove it survived unchanged. A sibling not approved or not
   observable makes the preservation check blocked/incomplete, not a pass. Confirm exact
   committed file/branch and bounded typed rows/schema via existing source read contracts;
   do not treat a legacy preview upload, missing acknowledgement, changed identity or a
   row counter as proof of committed replacement. In a same-provider route use distinct
   fixture file paths and preserve the source.
2. Optional dataset creation is an independent per-provider provisioning case, with an
   exact operator-approved scratch parent folder, generated name and explicit creation
   consent. The existing approval shape has dataset/branch, not folder grants; add a
   narrow backward-compatible explicit folder/provisioning contract or keep the case
   blocked until such approval exists. Reuse [Foundry provisioning service rules](../../app/services/foundry_datasets.py)
   for capabilities, writer gates, folder/name validation and current credential checks.
   Keep any diagnostic-created dataset receipt/record isolated from ordinary saved
   destinations; persist intended creation before calling the provisioner. Verify returned
   dataset identity and parent binding when available. If creation acknowledgement is
   lost or identity cannot be proven, preserve a reconciliation hold; do not create another
   dataset based on a name match or add arbitrary folder access.
3. Existing Foundry cleanup is manual. Persist confirmed created file/dataset and any
   sibling created by the suite as separate cleanup obligations; never delete an existing
   operator-provided fixture. Keep the exact internal references for operator review, but
   exclude RID, paths, branch, parent, transaction IDs and raw provider responses from
   the support report. Manual resolution follows existing identity/absence confirmation,
   and no ambiguous or unauthorized resource is removed by the app.

**Acceptance:** Separate isolated MSS and MCS-COP emulator/HTTP tests prove committed
replacement, typed readback and unchanged sibling content, source/destination isolation,
provider-specific approval and optional creation gates. Missing commitment, stale credentials,
missing permission, unapproved folder or sibling and uncertain provisioning block or retain
obligations without a duplicate write. Live provider acceptance is operator-recorded separately.

#### LD-6-T04 · Cover Databricks Delta and compute scenarios

Use the normal [Databricks connector](../../app/connectors/databricks.py),
[compute and deployment gates](../providers/databricks.md), typed write policies, durable
compute attempts and publication records. Never create compute or bypass metadata, staging,
writer, startup-contract or owner-consent gates.

1. Bind the approved saved workspace fingerprint, exact catalog/schema, compute kind/id
   and dedicated approved staging namespace to every case. Validate config and credential
   generation before SQL or publication. Preview only observes current management/SQL readiness;
   a stopped cluster/warehouse may be reported as needing startup, with explicit launch
   consent required if the saved policy and startup contract permit it. Do not pretend a
   namespace has been inspected while compute is stopped. After consent, reuse the existing
   durable compute startup/wait path, verify actual SQL/catalog readiness and revalidate
   all deferred prerequisites before any seed/write. If already ready, do not start it;
   if starting, observe the existing attempt; if startup is disallowed/fails/times out,
   record blocked/failure for dependent cases and do not write. Do not stop compute at
   the end of diagnostics or change the administrator's startup preference.
2. Cases use separate generated Delta targets and approved staging; create from confirmed
   absence (six expected input rows), append to independently verified disjoint seed (eight
   rows including unchanged seed), and replace a distinct compatible seeded target (only
   six input rows). Use `DatabricksCreatePolicy`, `DatabricksAppendPolicy`,
   `DatabricksReplacePolicy` and the normal publication protocol. Require create for
   a seed and the chosen mode for the operation. Check confirmed table identity and expected
   baseline before mutation; bind the provider's available publication identity/fence at
   the write boundary. Verify typed fixture content/schema and key set using bounded
   actual destination readback; matching aggregate metrics are not sufficient. If the
   provider cannot prove identity/consistent readback, record incomplete or uncertainty.
3. Track both normal staging/publication settlement and diagnostic target disposition.
   Ordinary publication recovery may clean its own known staging artifacts using already
   supported rules; that is not proof the diagnostic target was removed. Keep target
   cleanup manual unless a safe identity-conditional adapter is separately proven and
   approved. Preserve staging obligations/fences, remote identity changes and ambiguous
   commit evidence; a restarted supervisor must not automatically run another Delta write
   or repeat a compute start. Distinguish readiness, metadata, publication, readback,
   stage cleanup and manual target cleanup in the report.

**Acceptance:** Offline Databricks emulator, isolated MiniLake management/SDK and
WireMock/Toxiproxy transport tests cover create/append/replace, seeded expected state and
existing compute startup/wait behavior for warehouse and classic-cluster paths. Gate-disabled,
unapproved startup, stopped/starting/ready transitions, timeout or provider failure,
metadata/staging drift, uncertain publication and cleanup retention are visible without
unsafe writes. Emulator/transport evidence is not proof of live Delta/SQL behavior;
record available NIPR operator observations and leave unavailable cases pending.

#### LD-6-T05 · Package remote source fixtures and provider preflight

1. Publish a code-owned manifest for a canonical small remote fixture corresponding to
   LD-5's six typed rows, with provider-specific expected normalized schema, key set,
   row count and canonical content comparison; version the baseline and expected outcome
   definitions separately. Provide documented operator setup for dedicated PostgreSQL table,
   MSS/MCS-COP committed fixture file(s) and Databricks Delta table, including exact locators,
   required existing permissions and bounded fixture size. Fixtures contain only synthetic
   values, no customer data. Provide fixture files or safe isolated setup instructions
   using ordinary supported provider workflows. Never seed or overwrite a source as a
   side effect of diagnostic execution. No arbitrary user SQL, wildcard foundry selection,
   production source discovery, or automatic creation in arbitrary namespaces.
2. Extend the strict operator manifest with independently authorized source selectors and
   destination mappings, including source-only approval where necessary. Cross-provider
   previews must bind source approval ID/digest, canonical source endpoint/locator and saved
   source secret revision independently of destination approval/digest and destination secret
   revision. Existing same-provider source selector grants remain narrowly scoped and older
   previews stay readable; a legacy binding cannot be promoted to executable cross-provider
   consent. CSV source is only the code-owned fixture. Do not require a source-only provider's
   writer to be enabled to read an approved source. Use canonical identity and exact file
   selection; same-provider and physical endpoint aliases across slots must not overlap the
   destination or sibling. Exclude the application database from diagnostic source fixtures and scratch destinations.
3. Reuse catalog/connector capabilities, schema inspection, ordinary owner-scoped
   [pipeline preflight](../../app/services/pipeline_preflight.py), worker extraction and
   bounded readback interfaces to validate role/credential/approval, actual endpoint,
   source fixture identity/schema/content, destination availability or seed identity,
   staging, mode compatibility, permissions and quotas before mutation. Use the stricter
   source/destination approval and deployment caps for all observations and transfer phases.
   Revalidate dispatch/claim/resume and actual extracted typed data before destination
   staging/publication; a pre-preview checksum alone is insufficient if the source changes
   afterward. Compare the normal bounded extraction/spool against the versioned expected
   manifest, not a second unbounded query or export. If fixture identity/content cannot be
   established (including denied read or stale schema), block the dependent case; do not
   write before validation. Avoid repeating expensive preflight/readback when durable valid
   evidence suffices, but never trust stale evidence for a new provider mutation.
4. Add focused matrix, fixture, HTTP, worker and persistence regressions. Exercise role
   revocation, independent source/destination credential rotation, stale approvals, fixture
   drift between preview/claim/extraction, duplicate launch/dispatch, cancellation, deadline,
   interrupted seeding, settlement lease loss, partial suite failures, and unresolved resource
   review in disposable local/CI environments. Assert all report fields and counts are
   allowlisted and no raw values, provider locations or credentials escape. Verify existing
   readiness and LD-5 smoke behavior, normal pipeline operations, retention and database
   migration compatibility. Desktop Chromium plus mounted HTTP tests cover selection,
   preview/accept/launch, blocked cells, progress/reopen, manual cleanup and exact report
   parity. Run the locked full local/CI quality gate. Add a user-facing LD-6 story page,
   update epic/configuration/troubleshooting/runbook/report guidance and capture desktop
   screens when implemented; label local evidence and live acceptance separately.

**Acceptance:** All four remote source fixture types and fixed CSV source are represented;
independent endpoint/credential/approval bindings and actual bounded source validation
prevent fixture substitution and stale/unauthorized writes. Missing fixtures, preflight
failure, disabled writer and other unavailable prerequisites are localized to affected cases.
Correctly selected independent cases continue only while lifecycle invariants permit. The
operator can see all selected outcomes, link safe reports to internal cases/children and
understand which resources still require cleanup.

#### Implementation and acceptance evidence

The working-tree implementation is versioned as `route-matrix-v1` and stores immutable plan
membership in migration `0033_diag_matrix_plan`. The administrator workflow, approval extensions,
and verified results are documented in the [LD-6 story guide](../stories/live-deployment-diagnostics-route-and-write-mode-coverage.md).
The existing five tasks and estimates remain unchanged. Isolated tests exercise the full
catalog, all six disposable PostgreSQL policies, committed Foundry HTTP uploads/sibling
preservation, Delta object/version fences, startup consent and SQL warm-up, source-only
and stale-source separation, source drift and ambiguous dataset creation. Live acceptance
remains an operator action against the approved NIPR deployment; the tests do not prove it.

#### Delivery order and acceptance evidence

Start with T01's versioned plan/ledger and scenario contract, and T05's fixture/dual-approval
binding and preflight contract before enabling new writes. Deliver T02 first to prove
multi-phase seed/write/readback/cleanup through a real disposable PostgreSQL adapter; then
T03 and T04 add provider-specific adapters, with T05 completing integrated source coverage,
documentation and validation. Keep feature availability gated by implemented scenario
definitions and existing deployment policy, not by the presence of a matrix row.

| Evidence | Environment |
| --- | --- |
| Case generation, gates, exact fixture/policy expectations, selection/deadline and safe report projection | Unit tests and isolated database |
| Multi-case admission, durable phase intent, one active child, no replay, independent failures and retention/cleanup holds | Supervisor, worker, migration and mounted HTTP regressions |
| PostgreSQL six modes with verified seeded outcomes and cleanup | Temporary real PostgreSQL local/CI |
| MSS/MCS-COP committed file replace, sibling preservation and approved provisioning behavior | Separate fake provider and isolated Foundry HTTP transport evidence |
| Delta create/append/replace, compute/readiness and publication/cleanup settlement | Databricks emulator, MiniLake and WireMock/Toxiproxy local/CI |
| User-visible selection, review, progress, safe reports and navigation | Mounted HTTP and desktop Chromium |
| Approved live cases, measured readback, independent cleanup/hold and safe references | Authorized NIPR Posit Connect operator; pending until observed |

For live acceptance record which approved cases actually ran, mode, app/suite/fixture version,
safe suite and child references, expected/observed facts, verification, cleanup status and
reason for every unexecuted case. Do not claim the theoretical 55 cases are live-proven
because the matrix or local tests pass. Existing LD-5 NIPR acceptance also remains pending.

### Data Mover: Verify data integrity and guardrail behavior (LD-7)

**Planned — not executable through LD-5.** Extend fixtures and checks for type fidelity, batch
boundaries, supported empty sources, safety-review outcomes, Hash and Remove, and destination
integrity after failures. Require observed evidence rather than counters alone. See
[planned full-epic coverage](#planned-full-epic-coverage) and the
[backlog and existing estimates](../../artifacts/jira/data-mover-live-diagnostics-issues.csv).

### Data Mover: Verify release behavior and document operations (LD-8)

**Planned — live acceptance is not complete.** Finish deployment verification, operator
instructions, release-behavior evidence, and the safe report handoff. Maintain explicit
pending/blocked evidence for unavailable operators or providers. See
[epic delivery and release gates](#epic-delivery-and-release-gates) and the
[backlog and existing estimates](../../artifacts/jira/data-mover-live-diagnostics-issues.csv).

## Administrator workflow

### Implemented through LD-5

1. Save and test your own provider credentials in **Connections**. Open **Admin → Diagnostics**.
2. Choose **Run connection checks** for deployment and configured-provider readiness, without
   a scratch target; or choose an operator-approved PostgreSQL scratch connection, create and
   accept a current preview, and explicitly select **Run CSV to PostgreSQL smoke transfer**.
   Only this single fixed synthetic CSV-to-new-PostgreSQL-table write scenario is executable.
   Other providers' diagnostic scratch previews do not launch transfers.
3. Follow the durable suite and existing child progress, or reopen it from **Recent diagnostic
   runs**. A launched suite retains its reservation despite preview expiry. Cancellation requests
   stop further work and ask the existing child to cancel.
4. Wait for settlement, then review exact readback, outstanding cleanup and the visible
   **Support report**. **Copy report** and **Download report** produce the sanitized result for
   approved manual sharing. Use the [LD-5 administrator guide](../stories/live-deployment-diagnostics-postgresql-smoke-transfer.md)
   for cleanup and reconciliation. NIPR operator execution remains pending.

### Route matrix and planned expansion (LD-6 through LD-8)

The broader target workflow adds selection of additional smoke routes and **Full coverage**,
including approved remote fixtures, scratch writers and applicable write modes. It will present
the exact resources, any startup consent and cleanup requirements, advance by route and write
mode, and report unconfigured, blocked or unsupported cases. These are roadmap capabilities;
do not look for these suite choices in the LD-5 UI.

## What the suite exercises

**Current scope:** Readiness (LD-1/LD-2), approved scratch previews (LD-3), sanitized reports
(LD-4), and the one fixed CSV-to-PostgreSQL smoke scenario including exact readback and cleanup
(LD-5). See the [LD-5 development validation](#delivery-order-and-acceptance-evidence) above.

### Planned full-epic coverage

The following matrix describes the intended end-state of the epic. Route/write-mode coverage
is implemented in LD-6; the extended integrity and guardrail matrix belongs to LD-7. LD-8 completes operator
guidance and release acceptance.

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

The [LD-4 task plan](#data-mover-copy-a-sanitized-support-report-ld-4) specifies the initial
versioned report implementation. Build the export from a versioned allowlist of fields. Include the app build, suite and fixture
versions, a support reference, UTC timestamps and durations, provider names, scenario IDs, write
modes, status, stage, stable error code, expected and observed counts, verification outcome,
destination impact, and cleanup status. Where applicable include an HTTP status or SQLSTATE and
an app-generated run reference. Use fixed messages mapped from error codes. Keep raw exception
text, SQL, headers, environment values, credentials, hostnames, object names, user identities,
and row contents out of the copyable report. Show configured gate states as named booleans.
Reuse the [diagnostic event dictionary](../diagnostics-event-dictionary.md) for correlation.

The following early full-epic example is conceptual, not the current report-v1 export
or evidence of a live deployment. For current examples, see the
[LD-4 report guide](../stories/live-deployment-diagnostics-support-report.md) and
[LD-5 example](../stories/live-deployment-diagnostics-support-report.md#csv-to-postgresql-smoke-report-example).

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
| Copyable support report | CDO-5047 (LD-4) | Use the persisted outcomes and allowlisted report fields. Verify that copy and manual selection return the same text and that sensitive input never reaches the export. |
| Verified scratch transfer | CDO-5042 (LD-3) and CDO-5054 (LD-5) | Enable one CSV-to-PostgreSQL scenario after validating the operator's scratch mapping. Prove exact readback and cleanup on Connect. Exercise cancellation, restart, credential rotation and uncertain publication in the appropriate live or isolated environment. |
| Provider and feature coverage | LD-6 and LD-7 | Add supported route and write mode cases, followed by the integrity and guardrail cases. Record outcome, verification and cleanup for each selected case. Record the reason for each unavailable case. |
| CI, runbook and operator acceptance | LD-8 across increments | Maintain regression evidence as each increment lands. Document fixture setup, permissions, recovery and report sharing. Record the first operator-run Connect report for each supported route and scenario actually exercised. |

The 100 hours are the backlog planning budget. Provider access, scratch approval, and deployment
waiting are external dependencies. Before exposing live writes, confirm the PostgreSQL scratch
identity and grants on Connect. Confirm Foundry scratch creation and cleanup permissions and
Databricks metadata, staging, and compute gates before accepting those provider scenarios.
