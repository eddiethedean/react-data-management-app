# Data Mover React frontend migration plan

**Baseline** — `main` at `f5425de` (release `021226.2`)

> **Status: completed.** The main application completed the React/FastAPI cutover and desktop
> parity follow-up on December 8, 2026 (`8dcf84d`). This document preserves the original plan and
> acceptance history. Current implementation guidance lives in the [maintainer guide](../maintainer-guide.md),
> [API stability contract](../api/STABILITY.md), and [current screenshot gallery](../screenshots/README.md).

Replace the main Data Mover app’s Hedron/HTMX pages with React while preserving its workflows, browser URLs, FastAPI entrypoint, CLI, and Posit deployments. Keep SQLAlchemy/Alembic, the existing databases and credential encryption, provider adapters and policies, and the in-process transfer, diagnostics, and email runtime. Treat the standalone `demo-app/` and teaching example as separate projects. The main app’s offline demo remains part of the migration. [Architecture](../architecture.md) · [Current release](../../CHANGELOG.md#0212262--2026-12-02)

The main application now ships React on FastAPI. See the [cutover record](#react-only-cutover) for verification and the Workbench staging result.

## Original target architecture (historical)

- Put React, TypeScript, React Router, and Vite in `frontend/`. Use the existing Data Mover branding and rebuild the shared shell, forms, tables, dialogs, status indicators, and light/dark styles as accessible React components. Preserve the account theme preference and dark default. Keep shareable selections and filters in the URL, drafts in local component state, and persisted data behind a shared query and mutation layer. [Current UI contract](../maintainer-guide.md#ui-routes-and-interactions) · [API stability](../api/STABILITY.md) · [React integration guide](https://react.dev/learn/add-react-to-an-existing-project)
- Add thin FastAPI routers under `app/api/` at the same-origin, mount-relative `/api/ui/v1` prefix. Use explicit Pydantic request and response models and generate TypeScript types from the schema in CI. Treat the endpoints as an internal browser contract and keep the internal schema and interactive API docs out of the production browser surface. Share application commands and query helpers between React and legacy routes during migration. Extract business logic now embedded in route handlers, preserving new-submission validation, transaction boundaries, audits, and runtime ownership. [Current API stability policy](../api/STABILITY.md) · [Application conventions](../maintainer-guide.md#application-conventions)
- Have FastAPI serve the HTML shell and fingerprinted Vite assets from the deployment bundle. Resolve asset URLs, the React Router basename, and the API base from the same trusted, normalized mount path. Supply those values in escaped shell metadata and load external scripts and styles under the existing CSP. Use an explicit list of browser page routes for shell responses. Keep API errors, missing assets, operational endpoints, and file downloads on their own handlers. Pin the frontend toolchain and bundle via a CI or local build step. Include the bundle in Python packaging, the Docker image, and Connect deployment preparation. Run the deployed app with Python and the built assets. [Vite backend integration](https://vite.dev/guide/backend-integration.html) · [FastAPI proxy and root path](https://fastapi.tiangolo.com/advanced/behind-a-proxy/)
- Keep HedronPosit’s deployment behavior during the migration. The current app uses it for native Connect cookie handoff, Workbench discovery and mount normalization, and external email URLs. Isolate those capabilities behind a deployment adapter and keep them if they remain necessary. Make removing the Hedron/HTMX browser renderer independent of replacing that adapter. Own browser API request budgets in the FastAPI/ASGI stack. Check middleware ordering, startup and shutdown, and `/health` and `/ready` before changing app construction. [App assembly](../../app/main.py) · [Launcher](../../app/server.py) · [Cookie handling](../../app/security/cookies.py) · [External links](../../app/services/links.py)

## Browser API contract

| Area | Required behavior |
| --- | --- |
| Sessions and CSRF | Use the existing HttpOnly session cookies, refresh rotation, and revocation. Return minimal identity, capabilities, preferences, and the existing session CSRF proof from a `no-store` bootstrap endpoint. Keep the proof in memory and send it in `X-CSRF-Token` on authenticated mutations. For pre-auth flows, issue the existing signed proof and matching cookie, then use the existing validator. Keep password and trusted-header sign-in, proxy trust checks, and rate limits server-side. Verify bootstrap and simultaneous requests across refresh, password changes, promotion, revocation, and logout. |
| Data and errors | Return allowlisted DTOs with stable outcome codes, field errors, safe next actions, and request/support references. Keep 401 for expired or absent sessions, 403 for denied privileges or CSRF, owner-scoped 404s, and distinct conflict and validation outcomes. Convert FastAPI and middleware errors into the same sanitized JSON contract, including startup and drain responses. Use string encodings for exact decimals and integers outside JavaScript’s safe range, and preserve timestamp semantics wherever shown. Send only provider metadata and redacted credential status to the browser. Retain multipart CSV limits and authorized file downloads. |
| Durable operations | Return a persisted identifier when accepting a run or suite. Keep existing idempotency and resource-binding checks. Use the same submission key to recover a lost response and a new key for a deliberate retry permitted by the backend. Read the persisted run status and events by sequence. Merge and deduplicate updates, discard stale responses, and rehydrate on reload. Poll active work with bounded backoff, stop at terminal state or on navigation, and reconcile current state after temporary failures. Use server checkpoints or revisions when polling diagnostics. Display cancellation and uncertain destination effects exactly as persisted. |
| Links and cache | Preserve existing paths, query parameters, supported anchors, and safe post-login redirects. Test previously issued invitation, verification, and password-reset links under the correct mount. Keep account and workspace responses `no-store` and static caching limited to fingerprinted assets. Keep tokens, raw provider errors, and credential input out of persistent browser storage, telemetry, logs, and error bodies. |

[Session and authorization dependencies](../../app/dependencies.py) · [Pre-auth CSRF](../../app/security/csrf.py) · [Pipeline lifecycle](../data-pipelines.md#current-state-running-a-pipeline) · [Deployment contracts](../deploy.md)

Start with `GET /api/ui/v1/session` and an authenticated Account read. Follow with typed endpoints for connections, pipeline drafts and saved routes, run starts and status, and diagnostic plans and runs. Use a cursor such as `after_sequence` for incremental run events. Keep binary and text report responses on dedicated authorized routes.

### Recovering a lost run-start response

1. Require the existing authentication and CSRF checks, then resolve the key through an owner-scoped database lookup **before** running provider preflight. Bind the match to the requested operation and saved pipeline ID. Return the persisted run ID and current status on a match. Reject reuse for a different pipeline without exposing the previous run, and exclude diagnostic child runs from the ordinary pipeline endpoint.
2. For a new key, run the normal ownership, route, readiness, and reconciliation checks. Keep the existing database uniqueness guard as the authority for concurrent starts and resolve an insert conflict to the persisted run only when its binding matches. If preflight fails while another request is starting the same run, recheck the key before returning the failure. An explicit retry uses a new key and must pass normal readiness and reconciliation checks. Diagnostic replays preserve administrator, owner, and accepted-plan bindings.
3. Test a start that commits while its response is lost. Make provider preflight fail before replaying the same key. Verify the response returns the original run ID without a provider call, second run, or second dispatch. Also test concurrent starts, cross-owner isolation, and reuse of the same key for a different pipeline.

[Current start handler](../../app/api/__init__.py) · [Durable enqueue and uniqueness guard](../../app/services/pipeline_runs.py)

### Request budgets

- Put body, multipart, response, and deadline budgets for `/api/ui/v1` in application-owned FastAPI/ASGI code. Reject a declared oversized request at ingress and enforce the byte limit as the body is read, so parsing receives only bytes within the budget. Apply part and field limits during parsing, using the current defaults of 16 multipart parts and 256 form fields. Use a separate total-body budget for CSV multipart framing and metadata so a valid 5 MiB file still fits. Keep the existing 5 MiB file limit and close temporary upload files on rejection. Return a sanitized 413 with a support reference for size violations.
- Use bounded list and event pages and per-route deadlines for ordinary API requests. Use the current configured limits of 10 MiB per response and 120 seconds per request as defaults for the JSON API. Use explicit limits for authorized downloads and keep durable workers outside the HTTP deadline once work is committed. Verify that timing out the request follows the existing runtime ownership and transaction rules.
- Test a valid CSV at exactly 5 MiB with multipart overhead, a file one byte over the cap, oversized declared and streamed bodies, and excess fields or parts. Assert that rejected requests create no upload row and leave no temporary file. Also test page bounds, download limits, and a timed-out request with a committed run.

[Current security policy](../../app/main.py) · [CSV handler](../../app/api/__init__.py) · [CSV file limit](../../app/services/csv_uploads.py)

## Implementation sequence and acceptance

| Order | Deliverable | Exit evidence |
| --- | --- | --- |
| 1. Establish parity and prove the deployment path | Inventory each registered page, action, and fragment, plus stable links and the corresponding pytest or Playwright coverage. Record roles, edge states, and the matching React route or API. Build the Vite shell, shared API client and error handling, and an initial login-to-account slice. Port the Connect smoke and Workbench browser checks to React and enable it in isolated staging. | Pass the mounted deployment gate with the packaged React build before moving additional feature areas. Size later slices from the inventory and this deployment spike. |
| 2. Move identity and shared UI | Migrate local and trusted-header login, logout, invitation acceptance, self-registration and verification, forgot/reset/change password, and Account profile, sessions, security activity, and theme. Build navigation with role-dependent entries, focus management, feedback, and loading states. | Prove old email links still work. Cover validation, pending approval, expiry, replay protection, session revocation, keyboard access, dark/light behavior, and safe redirects. [Identity routes](../../app/api/__init__.py) · [Profile and security routes](../../app/api/__init__.py) |
| 3. Move Connections and pipeline authoring | Migrate provider-specific credential forms, partial edits, delete/test, readiness, token expiry, and Databricks compute consent/start/cancel/resume. Move route selection and reversal, catalogs, owner-scoped CSV upload/inspection, schema previews and casts, guardrail decisions, Foundry dataset creation, write mode/key controls, and saved routes. | Cover every supported provider, route policy and write mode, including blocked combinations and Databricks feature gates. Reopen existing saved routes and exercise a stale catalog, expired token, and failed preflight. Pass the CSV request budget tests. Verify secrets stay out of responses and changing a selection clears stale draft feedback. [Pipeline guide](../data-pipelines.md) · [Databricks operator guide](../providers/databricks.md) |
| 4. Move the Live Transfer workspace | Wire enqueue, monitor, persisted run history and events, counters and provenance, cancellation, retry, and reconciliation. Preserve schema results, guardrail and publication evidence, and distinct final states in the React view. | Run an offline transfer end to end, reload during execution, and verify success, block, failure, cancellation, and uncertain destination outcomes. Pass the lost-response, concurrent-start, and restart-recovery checks. Prove the existing worker and event stream serve both UIs. [Run routes](../../app/api/__init__.py) · [Worker runbook](../runbooks/pipeline-worker.md) |
| 5. Move administrator workflows | Migrate Team and invitations, approve/deny/disable and promote, and audit filters, paging, and details. Move diagnostics readiness, history and progress, consented compute startup, accepted scratch/smoke and route-matrix plans, cancellation, verification, fixture downloads, support reports, and resource cleanup and resolution. | Retain admin and owner checks, including isolation between administrators. Test preview/accept/launch and stale plan rejection, exact selected case and policy scope, cleanup and reconciliation holds, and report redaction. Run existing smoke and LD-6 scenarios with synthetic fixtures. [Diagnostics epic](../stories/live-deployment-diagnostics-epic.md) · [LD-6 route matrix](../stories/live-deployment-diagnostics-route-and-write-mode-coverage.md) |
| 6. Cut over and remove the legacy frontend | Ship both shells behind a deployment setting for the cutover release, then switch the default to React after parity and staging sign-off. Retire Hedron page/action/view registrars, HTMX fragments and scripts, and frontend-only dependencies and checks after the rollback window. Update the quick start, API stability policy, deployment guides, screenshots, and capture scripts. | Verify a production-mode build serves zero Hedron/HTMX frontend assets. Check the wheel, Docker image, and Connect bundle contain the same build and serve it without Node. Pass the cutover and rollback drill before switching the default. Recheck the production package after removing the legacy UI. [Build and CI](../../.github/workflows/ci.yml) · [Connect and Workbench deployment](../deploy.md) |

## Release checks and rollback

- **Contracts and backend.** Keep Python service, connector, migration, and runtime regression tests. Add API tests for response validation, owner and administrator boundaries, both CSRF flows, mount-safe links, idempotent mutations, and redaction. Retain PostgreSQL tests for queue wakeups, leases, and recovery. Open an existing schema-head database with representative saved connections, uploads, routes, and run history. This frontend migration should require no schema migration.
- **Browser coverage.** Port the existing desktop Playwright flows first and run shared behavior checks against both shells during overlap. Cover keyboard and screen-reader announcements, dialog focus and destructive-action feedback, light/dark and forced-colors modes, reduced motion, navigation history, and reloads during an active run. Use the emulator suites for provider failures and guardrail cases. [Desktop suite](../../tests/e2e/test_desktop_browser.py) · [Guardrail stories](../stories/CDO-4551-sensitive-data-guardrails-epic.md)
- **Release evidence.** Run the Python and frontend checks in CI and the packaged React smoke checks on the supported staging paths. Build once from the lockfile and deploy the same assets across mount configurations. Track isolated test and live operator evidence separately, including the existing pending NIPR provider acceptance.

### Mounted deployment gate

Port the Connect smoke script from hidden form fields and HTML assertions to the React bootstrap, login API, and authenticated account. Update Workbench checks to exercise the React shell and assets. Keep cookie-header assertions and add browser coverage for sign-in, refresh after access expiry, sign-out and cookie clearing, deep-link reloads, and both entry and lazy-loaded assets. Confirm the browser sends same-origin API requests under the correct prefix, that required CSRF checks pass, and that invalid proofs are rejected under the production CSP. Exercise a token-bearing email link and its mount-safe redirect in the identity milestone.

Use the same packaged React build at the local root, native Connect’s `/content/<id>` path, and both Workbench entry points (`/s/<session>/p/<port>` and the legacy `/proxy/<port>` rewrite path). Check browser navigation and server redirects for a single correct prefix, including the Workbench relative redirect case. Keep `/health` and `/ready` in the smoke checks and add mounted downloads when the diagnostics slice lands. [Connect smoke script](../../docker/connect-smoke.sh) · [Native Connect cookie test](../../tests/test_connect_native_cookies.py) · [Workbench suite](../../tests/test_workbench_docker.py) · [Workbench redirect rules](../../app/infrastructure/http_mount.py)

### Cutover and rollback procedure

1. During the overlap release, keep both shells on the same database, command handlers, and worker. Record the previous deployable bundle and settings, and confirm both shells can read the current schema and history.
2. Before a switch that restarts the process, use one server-side pause for new transfer and diagnostic suite submissions across both shells and all serving instances. Keep status, safe replay lookups, and existing worker dispatch available. Wait for starts already in progress to return, then let queued and active transfers, diagnostic suites, and their child runs settle. Check persisted run and diagnostic state before restarting, including any active verification, publication, and cleanup. If work remains active, defer the planned switch. Keep the admission pause in effect until the new shell passes its smoke checks. Use `python -m app submissions pause`, `status`, and `resume` against the deployment database.
3. Switch the shell, verify readiness and mounted login, and reopen existing run and suite history before resuming submissions. Use the same procedure to return to the legacy shell. If an urgent rollback interrupts a run, follow the lease-recovery runbook and inspect uncertain destination effects and diagnostic cleanup holds before allowing writes to an affected target.
4. Rehearse both a planned switch with active synthetic work and an interrupted load in staging. Verify the pause is enforced in both shells, accepted work settles before the planned restart, both shells reopen the same IDs and history, and the interruption shows the same destination impact and reconciliation controls without duplicate dispatch. Retire the legacy UI in a later release after the rollback window.

[Worker shutdown handling](../../app/worker.py) · [Lease recovery and reconciliation](../runbooks/pipeline-worker.md#crash-and-lease-recovery) · [Diagnostic recovery](../stories/live-deployment-diagnostics-durable-execution.md)

## Historical pre-cutover plan to retire Hedron

The steps below are the original migration sequence. They are retained as project history; the
cutover and legacy renderer removal are complete.

The current React bundle and wheel passed local checks, including 1,368 backend tests and six
desktop Chromium tests. Licensed staging and the rollback rehearsal remain open. Start the runtime
dependency audit while finishing workflow parity. Release the changes in the order below.

### 1. Finish React workflow parity

- Start with the run monitor. Render persisted source and destination schemas, schema differences,
  row-count evidence, and provenance from the existing run snapshot and manifests. Reuse
  `schema_diff` and the existing verification rules. Handle historical runs with partial or
  unavailable evidence. [Schema projection](../../app/services/pipeline_metadata.py)
- Show Databricks publication and cleanup separately from transfer status. Surface durable
  confirmation, an unchanged or uncertain destination, pending cleanup, and the existing
  reconciliation actions. Share an owner-scoped projection between both shells and return only the
  operator-facing fields. Keep the existing retry and target protection rules authoritative.
  [Legacy run monitor](../../app/api/__init__.py) · [Publication recovery](../../app/services/databricks_publication.py)
- Match the remaining legacy pages, actions, and downloads to their React equivalents and tests.
  Check bookmarked runs and diagnostics, diagnostics downloads and cleanup controls, account and
  administrator permissions, and provider-specific controls. Preserve the browser paths and
  parameters that real users and previously issued email links depend on.

**Ready for staging sign-off when** desktop tests reopen existing runs from a production-shaped
database and show the same schema and publication evidence in both shells. Cover successful writes,
failure and cancellation, uncertain publication, and cleanup pending. Verify the correct actions
and owner boundaries for each case.

### 2. Prove the packaged build and rollback in licensed staging

- Build React from the lockfile and use the same fingerprinted assets in the wheel, app image, and
  Connect bundle. Stage with `REACT_FRONTEND_ENABLED=true` on a separate deployment using PostgreSQL
  and approved scratch targets. Keep the previous package and deployment settings available for the
  rehearsal. [Deployment guide](../deploy.md#switch-the-frontend)
- Run `make connect-smoke` and `make workbench-test` with the appropriate licenses. Keep the React
  cases explicit in the Workbench suite alongside the legacy cases. Validate the local root,
  Connect's content mount, and both Workbench entry points. Verify mounted assets and redirects,
  login and session refresh, logout and cookie clearing, an existing email link, a deep-linked run,
  a diagnostic report download, and `/health` and `/ready`.
  [Connect smoke](../../docker/connect-smoke.sh) · [Workbench browser tests](../../tests/test_workbench_docker.py)
- Rehearse the documented submission pause, drain, switch, verification, and resume on staging. Use
  an accepted transfer and diagnostic suite to confirm both shells reopen the same IDs and history.
  Rehearse a rollback with an interrupted synthetic write and verify lease recovery, reconciliation,
  and the absence of duplicate dispatch. [Cutover and rollback procedure](#cutover-and-rollback-procedure)

**Ready to switch the default when** the deployment operator records passing results for both
licensed platforms and the rollback rehearsal against the staged artifact. Record the build
identifier, mount, and recovered run and suite IDs. Local emulator results are supporting evidence.

### 3. Switch the default and retire the legacy browser UI

- Release React as the default with the legacy shell available through the existing flag. Agree on
  the rollback window and its owner before the switch. Review sign-in and session errors, run and
  diagnostic submissions, stuck work, and reconciliation or cleanup reports during the window.
  Use the rehearsed rollback procedure if an operator cannot complete a supported workflow.
- After the window closes and open regressions are resolved, remove the Hedron page and fragment
  registrars, HTMX assets, and legacy renderer switch from the main app. Preserve the supported
  browser paths through React and keep dedicated download and operational routes. Update deployment
  and demo instructions and move browser coverage to React before retiring legacy assertions.

**Ready to ship a React-only frontend when** the deployment owner closes the rollback window, the
packaged main app serves the React UI assets, and the prior deployable package has been verified
against the same database schema as the recovery path.

### 4. Remove Hedron from the main app runtime

- Move the React API's shared operations out of legacy UI modules, including the pipeline request
  context and Databricks compute startup. Separate URL construction and mounted paths from
  Hedron's link types. Give the production app and test factory the same plain FastAPI assembly.
  Preserve initialization, readiness, worker drain, request ownership, security headers, session
  and CSRF handling, and request, multipart, response, and deadline budgets.
  [React API](../../app/api/__init__.py) · [App assembly](../../app/main.py)
- Replace the HedronPosit integration with app-owned adapters around the existing deployment
  contracts. Use the current launcher, cookie, and URL behavior as the reference for Workbench
  discovery and proxy rewrites, Connect's native cookie handoff, and mount-aware redirects and
  public email links. Validate those contracts on both platforms before publishing the replacement.
  The locked `hedron-posit` package brings in `hedron`, so both package entries must go.
  [Launcher](../../app/server.py) · [Cookie handling](../../app/security/cookies.py) · [Public links](../../app/services/links.py) · [Dependency lock](../../uv.lock)
- Remove the unused main-app imports, dependencies, build targets, and CI checks once their
  behavior is covered by the replacement. Regenerate the lockfile and verify a clean main-app
  install, Docker image, and Connect bundle. Keep the standalone demo checks in their own project
  scope. [Build targets](../../Makefile) · [CI](../../.github/workflows/ci.yml)

**Ready to remove the packages from production when** a clean install of the main app reports zero
Hedron packages, `python -m app serve` and the demo and Posit launchers work, and the full test suite
and licensed mount checks pass again on that artifact. Rehearse redeploying the previous package
against the same database before promoting it. Record the tested package and rollback artifact
with the release.

### Implemented preparation

- React displays persisted schema snapshots, differences, count provenance, and Databricks
  publication and cleanup evidence. The React API and legacy monitor share the owner-scoped
  publication projection. React keeps monitoring Databricks recovery after the transfer stops.
- React restores saved pipeline bookmarks and opens verified child transfers from diagnostic
  suites. The existing report download and resource review actions remain available from the
  diagnostics page. Browser and API tests cover persisted history, role boundaries, and access
  to owner-scoped run evidence.
- Shared request execution, Databricks startup, and mounted URL construction now live outside
  the legacy route modules. The application wrapper and deployment integrations still use
  HedronPosit until the licensed staging and rollout gates above are satisfied.

### Smoke and restart evidence

The rebuilt wheel, all 1,368 backend tests, and six desktop Chromium tests passed locally. The
licensed smoke runs exercised the React bundle with entry asset `index-BlW0Owpt.js`.

- **Posit Connect 2025.06.0.** The disposable HTTPS deployment passed readiness, mounted assets
  and login, access-token expiry and refresh rotation, CSRF rejection, logout, and application-log
  checks. The harness verified license deactivation and removed its test resources.
- **Posit Workbench.** Both licensed Docker smoke cases passed using the app sidecar, through
  the session mount and the legacy proxy entry point. Both cases covered sign-in, reload,
  and sign-out. The test containers, network, and volumes were removed.
- **Local PostgreSQL restart rehearsal.** With demo providers, paused new submissions, drained
  an accepted transfer and diagnostic suite, restarted from React to the legacy shell and back
  to React, and reopened and replayed the original IDs without duplicate dispatch. Resumed
  submissions on the disposable database after both switches.

- **Interrupted write on a disposable TLS PostgreSQL scratch target.** Used separate PostgreSQL
  instances for application state and destination data. Paused a real scratch INSERT at a
  transaction barrier after the INSERT and stopped the app worker before commit. PostgreSQL kept
  the original destination row. After the lease expired, the legacy shell reopened the same run
  with an uncertain outcome and a reconciliation action. The original submission key replayed
  that run, and a new write to the target was blocked pending review. After switching back to
  React and recording reconciliation, one deliberate new run inserted exactly two rows. Replaying
  its submission key left the row count unchanged.
- **Complementary recovery checks.** Twelve Databricks publication recovery regressions and
  three PostgreSQL commit-acknowledgement and reconciliation regressions passed locally.

The deployment operator must sign off on the smoke and recovery evidence before switching the
default. Use the rollout and rollback window above before retiring the legacy renderer or
changing the runtime wrapper.


## React-only cutover

The December 7, 2026 sign-off retired the legacy renderer and its runtime packages. FastAPI serves
the bundled React application at the existing browser entry points. Workbench discovery uses
`fastapi-workbench`, and the application derives URLs and cookie paths from the ASGI mount.
Rollback uses the previous verified deployable package. See the [deployment procedure](../deploy.md#switch-the-frontend).

- **Package.** A clean locked Python environment and the built wheel contained no Hedron packages
  or legacy frontend assets. The bundled React assets matched the Vite build.
- **Connect.** Native Posit Connect 2025.06.0 passed HTTPS readiness, mounted assets, sign-in, secure
  cookies, refresh after access-token expiry, and sign-out. The smoke test verified license
  deactivation and removed its temporary resources.
- **Workbench.** The licensed retry stopped during Workbench startup because the configured key
  reported expired. A separate loopback browser rehearsal passed against the Docker app image
  through the canonical session mount and the legacy proxy rewrite, including account reload
  and sign-out. The new package still needs a native Workbench smoke run with a current license.

## Desktop parity follow-up

The side-by-side Hedron and React review found gaps in administrator actions, bookmarked audit
filters, keyboard navigation, and the warning before a readiness suite. This follow-up covers five
areas: promotion confirmation, shareable audit state, keyboard navigation, readiness cost guidance,
and the affected sign-in and invitation controls.

**Status (December 8, 2026).** All five items are implemented in the React app. `make check` passed
against the production bundle and disposable test fixtures. Desktop browser coverage exercises the
affected flows at a 1440px viewport, including both themes, bookmarked audit state, lost promotion
responses, and mounted-shell asset paths.

### 1. Require explicit confirmation for administrator promotion

- Open a keyboard-accessible modal from the Team row action. Identify the target by email and
  explain the authority the account will gain and that its current sessions will end. Start focus
  on **Cancel**. Cancel and Escape close the modal and return focus to the row action.
- Send the existing promotion request only from **Make administrator** and guard against duplicate
  submission. Keep the confirmation open on a definitive failure and surface the support reference
  when available. If the response is lost, refresh the target account before offering another
  attempt. On success, announce the role change, keep the applied directory filters and page,
  and focus a surviving element if the row action disappears.
- Use the existing verified and active account checks for the visible action wherever the directory
  has the needed data. Keep eligibility, session revocation, and audit recording authoritative in
  the existing promotion service. [Promotion behavior](administrator-promotion.md)
- **Acceptance.** In a test directory, open, cancel, and Escape with zero promotion requests.
  Confirm once and observe one POST, the new role, and the success announcement. Exercise a rejected
  request and a lost response. Run the existing auth and audit coverage for revocation of sessions
  issued before promotion and for the recorded role change.

### 2. Restore shareable audit filters and pagination

- Use the search parameters `event_type`, `outcome`, and `page` as the applied state. Populate
  the controls and request from the URL on direct entry, reload, and Back or Forward. Keep draft
  edits local until **Filter** or Enter, then reset to page one. Pagination retains both filters.
- Match the API's filter normalization and preserve reference ID lookup and existing bookmarked
  outcome values. Use page one for invalid page values and reflect the page the API actually
  returns when it clamps an out-of-range request. Discard responses for superseded URLs.
  [Audit API](../../app/api/__init__.py) · [Audit service](../../app/services/audit.py)
- **Acceptance.** Open a bookmark filtered to `auth.login` in mixed audit history. Confirm the first
  displayed results match. Repeat with an outcome, a reference ID, and a higher page. Exercise
  Filter, Enter, pagination, reload, and Back and Forward. Verify a slower earlier response
  cannot overwrite the current results. Open an audit detail using the keyboard.

### 3. Restore the app-wide keyboard bypass

- Put **Skip to main content** before the navigation in the authenticated shell. Make it visible
  on keyboard focus and point it to the main landmark. Activation moves focus and scrolls the
  landmark into view while preserving the current route and query.
- **Acceptance.** In both themes, a fresh Tab focuses the skip link, Enter moves focus to main,
  and the next Tab reaches the first available control in the content. Verify the same behavior
  on a deep link with query parameters.

### 4. Show the Databricks cost warning at readiness launch

- Place a visible warning next to **Start readiness suite** and associate it with the button's
  accessible description. Explain that a stopped Databricks cluster or SQL warehouse can start
  and incur charges when the connection's startup policy allows it. Keep the warning readable
  while a submission is pending and retain the consent required for the separate route matrix.
- **Acceptance.** Inspect the warning in both themes before launch and in the busy state. Verify
  the accessible description and exercise readiness start and route-matrix consent in demo or
  mocked mode.

### 5. Restore the affected sign-in and invitation controls

- Restore **Show password** on local-password sign-in with password masking as the default.
  Preserve the entered value, autofill, and keyboard access when toggling visibility. Use the
  existing session feature flag to show a demo notice before sign-in in demo mode.
- Put recovery guidance in the HTML shell for disabled JavaScript and failures before React
  mounts. Tell users how to enable JavaScript or reload the page. Readable recovery guidance
  is the acceptance standard for browsers with JavaScript disabled.
- Restore the **User** and **Administrator** roles on the Team invitation form using the existing
  invitation endpoint. Default to **User** and make the recipient and privilege explicit when
  confirming an administrator invitation.
- **Acceptance.** Check local and federated sign-in, masking and toggling by keyboard, the demo
  notice in demo and standard configurations, and readable guidance with JavaScript disabled
  or the bundle blocked. In a disposable test directory, verify the user invitation role,
  administrator invitation cancellation, and the role granted when a confirmed invitation is
  accepted.

### Verification before release

Add desktop browser coverage for these regressions and run `make check` against the production
bundle and a disposable database. Recheck the sign-in, Team, Audit, and Live diagnostics screens
at desktop widths in both themes. Exercise a bookmarked Audit URL and the keyboard skip link under
a mount prefix. Repeat the existing smoke paths for account editing, a synthetic transfer and its
history, and sign-out. [Desktop browser tests](../../tests/e2e/test_desktop_browser.py)
