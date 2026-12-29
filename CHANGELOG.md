# Changelog

## [Unreleased]

### Added

- Show each pipeline's last run in the list, with a filter for failed, running, successful and never-run
  pipelines.
- Rename a pipeline without reviewing its source again.
- Ask before starting or retrying a transfer for a pipeline that is already running. The server refuses
  a second active transfer with HTTP 409 and `"code": "run_active"` unless the request sets
  `allow_concurrent`, so two sessions can't start one by accident.
- Show a not-found page with a way back, and a tab icon.

### Changed

- Open a run or the pipeline form where it can be seen, move keyboard focus to it, and return focus on
  closing. Lead a failed run with its cause and whether any rows were kept.
- Load schema, dataset and catalog lists as soon as a provider is chosen, keep **Save pipeline** in
  view, and name the next step while saving is unavailable.
- Name the source columns that a destination table is missing.
- Leave saved-credential use and session renewals out of the audit log and account events unless they
  failed or an administrator asks for them. `GET /api/ui/v1/admin/audit` takes `include_routine=true`.
- Use plain labels, colored statuses and one confirmation dialog throughout. Move **Delete** into a
  row menu, and reword Diagnostics around checks and test plans.
- Follow the computer's light or dark setting until a person chooses a theme. Existing accounts keep
  their saved theme. Run the `0035_system_color_mode` migration.
- Raise text sizes, contrast and field borders, and give every page its own title.
- Return to the same page after an ended session, and keep an unsaved pipeline open while signing in.
- Updated the desktop parity behavior and documentation for the React/FastAPI interface.
- Refreshed current React screenshots and marked pre-cutover Hedron/HTMX material as historical.

### Fixed

- Stop Foundry CSV transfers and uploads when a timestamp would lose precision beyond
  microseconds. Previously, distinct timestamps could become identical during extraction.
- Keep the CSV filename in sync with the selected pipeline and confirm unsaved edits on sign-out.
- Warn when live updates stop, let owners reopen transfers from deleted pipelines, and retry a
  failed diagnostic report without starting another suite.
- Keep long pipeline names within the workspace, improve table contrast, label administrative
  filters, show feedback by account and connection actions, and explain incomplete account links.
- Keep action results visible and keyboard focus in place when a background reload fails, refresh an
  open list of deleted pipeline runs after a deletion, and explain why those runs can't be retried.

- Choose a write mode the new destination supports when swapping a pipeline's source and destination.
  Ask for a destination again if the old source is missing or cannot be written to, and allow a swap
  only when both connections are ready for their new roles.
- Offer an existing Foundry file as a destination only if it can be saved under its exact name.
- Show pipeline save errors beside the Save button, without raw validation output.
- Mark providers that are not connected in the pipeline form, and explain a missing connection
  instead of returning a server error.
- Ask before discarding unsaved pipeline changes.
- Stop treating ordinary seven- and eight-digit numbers as SSNs, and let a person keep a flagged
  column after reviewing it as not sensitive.
- Load Databricks staging tables with many rows per statement instead of one request per row.
- Report a write that Databricks refused as a failure with no change, instead of locking the table
  as uncertain. Owners and operators can release a lock that recovery cannot clear.
- Let other users start shared Databricks compute once a stopped readiness check passes its deadline.
- Show the password rule when a reset, verification or invitation password breaks it, instead of
  reporting the link as invalid.
- Transfer PostgreSQL source tables with `UUID`, `JSON`, `JSONB`, array, network, range, enum and
  `MONEY` columns instead of failing the run.
- Reject a PostgreSQL load that would silently round, truncate or drop the time zone of array, range
  or JSON values in an existing column.
- Stop a run with a clear message when a PostgreSQL source holds `NaN` in a fixed-precision column
  or a date or time that cannot be transferred, and keep the background worker running when Polars
  panics.
- Transfer binary columns to Databricks. They were sent as integer arrays, which a `BINARY` column
  rejects.
- Record the run ID in Delta history when publishing through a warehouse that is not serverless, so
  an uncertain publication can be confirmed. The history entry previously held a literal `?`.
- Require a destination review when PostgreSQL or Foundry does not confirm a publication, even if
  local cleanup succeeds. The database upgrade also restores the review requirement for affected
  runs previously reported as rolled back.
- Let deployment operators find blocked PostgreSQL and Foundry runs and record an audited review
  when the run owner is unavailable, including runs from deleted pipelines.
- Include diagnostic transfer runs in operator reconciliation after their suite finishes.
  Diagnostic scratch cleanup continues to require separate confirmation.
- Let deployment operators record audited diagnostic scratch cleanup confirmation and release the
  specific resource hold when the owner is unavailable.
- Reject a PostgreSQL load that would round `DOUBLE PRECISION` values in an existing `REAL` column.
  Most decimal fractions are affected. Set the column's destination type to Float (32-bit) to allow
  the rounding. Demo mode applies the same rounding checks.
- Stop a PostgreSQL append or replace run when its existing destination table has been dropped,
  instead of recreating the table.
- Keep hashed values consistent when a pipeline is deleted while its run is queued.
- Show the latest run events, including a table lock release, for runs with more than 200 events.
- Clear new-table key settings when a pipeline's PostgreSQL destination changes.
- Keep the sign-in password field flexible while sizing the visibility button to its label.
- Preserve the signed-out color theme on reload and show a retry when Account fails to load.
- Show each run's saved source and destination, keep Audit log actions visible at desktop widths,
  and keep the Demo badge and navigation available in the workspace.
- Bring diagnostic results and route plan actions into view, and give connection checks and Team
  invitations more room on smaller desktop windows.

## [021226.2] — 2026-12-02

### Added

- LD-6 (CDO-5058): approved route and write-mode diagnostics with immutable multi-case plans,
  verified synthetic seeds and source fixtures, all 55 route/policy candidates, separate
  Foundry provisioning consent, and bounded Databricks compute/SQL readiness.
- Per-case typed readback and identity-fenced PostgreSQL cleanup, independent Foundry
  sibling and Delta version/staging evidence, and sanitized matrix support reports.
- Route matrix administrator/operator guidance, fixture downloads, and isolated
  integration and desktop regression coverage. NIPR live acceptance remains pending.

### Changed

- Bumped the application version to `021226.2`.
- Refreshed administrator diagnostics and team documentation screenshots.

### Fixed

- Preserve explicit matrix case scope and compatible selections after rejected previews,
  with canonical navigation, support references and structured audit events.
- Keep new pipeline configuration status independent of previous transfer updates.
- Preserve provider-specific connection test feedback, replace stale CSV scan notifications,
  and improve administrator account action feedback.

## [021226.1] — 2026-12-02

### Added

- LD-5 (CDO-5054): explicit approved CSV-to-PostgreSQL smoke transfers using the normal
  durable pipeline, exact typed fixture readback, create-only scratch targets, independent
  cleanup/reconciliation and report evidence.
- Hardened LD-5 scratch reservations and settlement leases, revalidated application-database
  exclusion at every phase, bounded readback by deployment limits, and preserved diagnostic
  run authorization across history retention (`0032_diag_run_origin`).

### Changed

- Bumped the application version to `021226.1`.
- Updated deployment and recovery guidance, documentation link validation, and desktop screenshot capture workflows.
- Expanded smoke-transfer regression coverage. NIPR live acceptance remains pending.

## [021226.0] — 2026-12-02

### Added

- LD-4 (CDO-5047): versioned, owner-scoped diagnostic support reports with an exact visible
  preview, clipboard/manual copy, plain-text download, safe check correlation, and linked
  verification and cleanup evidence.

### Changed

- Bumped the application version to `021226.0`.
- Improved diagnostic support evidence for Databricks startup and child pipeline failures.
- Preserved live child progress, distinguished missing evidence from completed work, and
  kept cleanup and reconciliation summaries accurate.
- Added regression coverage and administrator documentation for LD-4.

## [011226.1] — 2026-12-01

### Changed

- Bumped the application version to `011226.1`.
- Added partial connection editing with hidden saved values, validation recovery, and provider-specific guidance.
- Expanded diagnostic, PostgreSQL, and desktop browser testing with critical-module coverage gates and locked `uv` CI.

## [011226.0] — 2026-12-01

### Changed

- Bumped the application version to `011226.0`.

## [301126.0] — 2026-11-30

### Changed

- Bumped the application version to `301126.0`.

## [171127.1] — 2026-11-17

### Changed

- Bumped the application version to `171127.1`.

## [171126.0] — 2026-11-17

### Changed

- Bumped the application version to `171126.0`.

## [Unreleased]

### Added

- Owner-visible token expiry dates and sources for Foundry and Databricks connections, including
  optional UTC entry, advisory JWT claims, best-effort Databricks metadata, and seven-day/past-date
  warnings. Migration `0026_token_expiry` preserves existing credentials with unknown expiry.

- Offline Databricks demo connection with a simulated running warehouse, Unity Catalog browsing,
  Delta sources, and atomic create/append/replace destinations. `make demo` seeds four providers;
  live Databricks operator and acceptance gates remain unchanged.
- Recorded transfer lifecycle animations in light and dark modes, with loading-only packet motion,
  terminal state glyphs, reduced-motion and forced-colors support, and continuity across HTMX polls.

### Changed

- Rebuilt the live transfer panel around native Hedron endpoint cards, provider icons, bounded
  object names, persisted row counts, one stage-progress meter, and explicit terminal impact.
- Refreshed active user, operator, developer, and security documentation plus README and guardrail
  screenshots for the October 21 desktop UI. Added a reproducible light/dark screenshot gallery.

### Fixed

- Reject Databricks catalog credentials if their decrypted revision differs from the current
  connection, preserving stale-credential and compute-start consent checks during replacement.
- Renew diagnostic run leases during slow provider checks from an independent database session
  so completed checks retain their results beyond the initial five-minute lease.
- Bound Foundry dataset creation results to the credential ID/revision used for the request.
  Replacement or deletion cannot overwrite current health or register an old connection's dataset;
  overlapping creates preserve the revision and can both complete with unchanged credentials.
- Reject timezone mismatches for existing PostgreSQL timestamp columns before staging and reject
  source integers that would round in existing REAL/DOUBLE PRECISION columns.
- Preserve Databricks TIMESTAMP/TIMESTAMP_LTZ versus TIMESTAMP_NTZ semantics, including parameterized
  timestamp declarations and PostgreSQL source mappings.
- Normalize supported CSV time spellings consistently during upload extraction, preserve exact
  Foundry Decimal scales across batches/files, and accept schema-bearing empty Foundry files.
- Retain runs/events and Databricks publication evidence while publication, stage cleanup, or a
  target fence remains unresolved, including after reconciliation review.
- PostgreSQL supervisors now wait for committed queue notifications and known work deadlines
  instead of repeatedly querying empty queues. Migration `0027_queue_notifications` installs the
  notification triggers; each process owns one listener connection and recovers durable state on
  startup/reconnect. SQLite and unavailable/disabled notifications use a 60-second polling
  fallback. Both connection failures and later disconnects enforce the configured retry delay.
  Existing short fallback environment overrides must be changed separately.
- Databricks expiry metadata uses a separate HTTP request with short network timeouts and no
  retries, so unavailable or throttled metadata does not stall a successful connection check.

- Keep built-in Databricks demo table identities stable across restarts so saved source, append,
  and replace routes can resolve unchanged seeded tables.
- Cancelled and failed runs no longer present a misleading completion meter; destination impact
  remains visible from persisted run facts.

## [271026.0] — 2026-10-27

### Changed

- Bumped the application version to `271026.0`.

## [221026.0] — 2026-10-22

### Changed

- Bumped the application version to `221026.0`.

## [211026.1] — 2026-10-21

### Changed

- Bumped the application version to `211026.1`.

## [211026.0] — 2026-10-21

### Changed

- Bumped the application version to `211026.0`.

## [102126.0] — 2026-10-21

### Changed

- Bumped the application version to `102126.0`.

## [071026.0] — 2026-10-07

### Changed

- Bumped the application version to `071026.0`.

## [240926.1] — 2026-09-24

### Changed

- Bumped the application version to `240926.1`.
- Refined the desktop workspace shell, pipeline actions and status, connection form layout, and
  account and administration surfaces for clearer hierarchy and feedback.

## [240926.0] — 2026-09-24

### Fixed

- Preserve whether run metrics are exact, estimated, captured during execution, or unavailable, and
  keep unsupported counts visibly unavailable.
- Check provider readiness before queuing a transfer and return field-targeted diagnostics for
  inaccessible PostgreSQL objects, incompatible schemas, or invalid Foundry targets.
- Keep every saved route discoverable and make catalog-cache refreshes safe under concurrent reads.
- Use SQLite-compatible writes for pipeline runs and clear stale request feedback after a
  successful action.
- Harden concurrent connection checks and give sign-in and throttling failures clear, safe recovery
  guidance.

### Changed

- Bumped the application version to `240926.0`.
- Load `LOG_LEVEL` and `LOG_FORMAT` from application settings, including protected `.env` values.

## [230926.2] — 2026-09-23

### Changed

- Bumped the application version.

## [230926.1] — 2026-09-23

### Changed

- Bumped the application version and enabled pytest-xdist for parallel CI tests.

## [230926.0] — 2026-09-23

### Changed

- Hardened duplicate session refresh recovery with a companion proof cookie and added safe retry
  behavior for proofless overlap requests.
- Added user attribution and detailed redacted diagnostics for successful and failed pipeline runs.
- Enabled MSS, MCS-COP, and PostgreSQL as both pipeline sources and destinations by default while
  keeping CSV source-only; operator writer flags can still disable individual remote destinations.
- Connection saves now test new or changed credential bundles automatically. Identical normalized
  submissions preserve the encrypted value and latest health result without retesting.
- Added user-feedback and troubleshooting outcomes for sign-in, account recovery, connection
  readiness, and pipeline execution. Added opaque support references, structured redacted events,
  JSON/level logging configuration, and migration `0017_connection_feedback`.
- Removed the product theme stylesheet and scoped workflow CSS in favor of stock Folio,
  native Hedron recipes, typography, grids, surfaces, process flows, and color-mode controls.
- Balanced shell branding with native container padding and account separation with a Divider.
- Made the workspace header scroll naturally, eliminating sticky-header content overlap.
- Retained only a navigation-collapse compatibility stylesheet because Hedron 1.0.18 does not
  expose toggle appearance/icon props.
- Simplified the sign-in workflow illustration into a compact native icon-and-caption row,
  removing oversized status cards, sequence numbers, and decorative tracks.

## [220926.0] — 2026-09-22

### Changed

- Bumped the application version for the desktop feedback improvements to sign-in support,
  invitation and audit details, and pipeline run status.

## [180926.3] — 2026-09-18

### Changed

- Bumped the release version for the Folio-native desktop visual refinement and verified
  production live-mode banner contrast in light and dark themes.

## [180926.2] — 2026-09-18

### Fixed

- Kept the sticky workspace header opaque while scrolling so page content cannot bleed through
  the header controls.

## [180926.1] — 2026-09-18

### Changed

- Bumped the release version for the Connect styling cache-busting deployment fix.

## [180926.0] — 2026-09-18

### Changed

- Upgraded the Hedron runtime to 1.0.18 while retaining the compatible 1.0 release line.
- Switched the application shell to Hedron's built-in Folio theme and refreshed desktop auth,
  workspace, connection, account, team, and audit surfaces around its typography and palette.
- Replaced bespoke navigation collapse, split-layout, password-field, form-control, login-surface,
  and dataset-feedback styling with Hedron's native components and presentation props where available.
- Refreshed documentation screenshots and the demo screenshot guide for the desktop visual update.
- Made dark mode the consistent default across sign-in, onboarding, and workspace pages while
  preserving saved user preferences; newly created accounts start in dark mode.
- Versioned application-owned CSS and JavaScript URLs with the release version so Connect redeploys
  cannot reuse stale cached styling assets.

## [170926.1] — 2026-09-17

### Added

- Invitation emails now copy the inviter when the inviter has an email address.

### Fixed

- Deployment instructions now work with older `rsconnect-python` clients that discover the root
  `requirements.txt` automatically.

## [170926.0] — 2026-09-17

### Fixed

- PostgreSQL source extraction now explicitly starts a repeatable-read transaction before opening its
  server-side cursor, so row batches use a stable source snapshot even when the database default is
  read committed.
- Posit Connect deployment now explicitly includes configured CA-bundle files, preventing
  production startup failures when those files live under the Git-ignored `deployment/` directory.
- Production startup no longer depends on the optional password blocklist; unavailable configured
  lists fall back to the built-in password checks.
- Connect redeployments clear omitted optional file settings so stale blocklist or CA paths are not
  retained by the content environment.
- Connect deployment no longer inspects or requires a password blocklist file and clears the legacy
  `PASSWORD_BLOCKLIST_PATH` setting.
- Connect deployment supports `CONNECT_TITLE` for the content name and `CONNECT_NEW=true` for a
  separate Connect content item.
- Connect deployment supports `CONNECT_NO_VERIFY=true` for Connect environments where the upload
  succeeds but the client cannot reach the deployed URL for verification.
- Connect runtime dependencies include `standard-pkg-resources` for the `pkg_resources` import
  used by the Connect 2025.06.0 FastAPI launcher, without requiring an unavailable older
  `setuptools` release.
- Removed the unused SMTP transport-security toggle and always connect using the approved relay's
  configured host and port.

## [160926.0] — 2026-09-16

### Changed

- Completed the SOLID refactor across connector, application, service, worker, and UI boundaries.
- Split the connector contract into focused source, destination, catalog, inspection, counting,
  connection-testing, and dataset-provisioning ports with capability-driven registry resolution.
- Added explicit application commands and injectable policy, clock, and sleep dependencies for
  pipeline saves, run enqueueing, and transfer execution.
- Decomposed pipeline interaction routes and run-status presentation into focused modules, removing
  unused compatibility helpers and enforcing writer policy consistently in demo and live modes.

## [150926.0] — 2026-09-15

### Added

- Capability-driven pipeline routing now supports every registered source/destination combination,
  including same-system copies between different objects.
- Foundry source routes accept a manually entered dataset RID and one or more file paths, while
  retaining catalog suggestions for known files.

### Fixed

- Demo seeding now repairs recognized legacy demo bundles and revalidates stale current demo
  bundles, so repeated `make demo` runs keep all three demo connections ready without replacing
  unknown or real credentials.
- PostgreSQL credential examples use the username-shaped `user.name.ctr` placeholder.
- PostgreSQL option fields and adjacent controls use consistent heights and aligned label tracks.

### Changed

- Pipeline source and destination choices are derived from connector capabilities; exact source /
  destination overlaps are rejected.
- PostgreSQL upsert selection supports the available primary or unique keys from the destination
  catalog.
- The demo CLI reports seeded, refreshed, revalidated, and preserved connections separately.

## [140926.1] — 2026-09-14

### Fixed

- Corrected login keyboard order so email tabs directly to password before the recovery link.
- Repaired pipeline source/destination refresh behavior and route readiness transitions.

### Changed

- Added the user-visible application release version to the Data Mover shell and package metadata.

## [140926.0] — 2026-09-14

- Redesigned desktop sign-in with a focused access panel, an illustrated transfer workflow,
  clearer hierarchy, and deployment-aware demo/live messaging.
- Upgraded the desktop workspace with compact Hedron shell chrome, quieter native surfaces,
  readable headings, and side-by-side pipeline and connection panels.
- Restored native button appearances by removing conflicting generic component-bundle rules.
- Added connection setup guidance, including pgAdmin locations for PostgreSQL settings, and
  improved credential-field grouping, password widths, and confirmation-dialog alignment.

## Data Mover pre-calendar release train — 2026-08-06 to 2026-09-11

- Added real MSS, MCS-COP, PostgreSQL, and CSV connectors with Polars batches, durable runs,
  leases, cancellation, retention, persisted events, and feature-gated Foundry writers.
- Added provider protocol notes, sanitized HTTP fixtures, Semblance simulators, ephemeral
  PostgreSQL tests, and opt-in MongoDB contract tests.
- Replaced the separate email worker with in-process FastAPI background delivery while retaining
  `send-email` and `retry-email` for operator recovery.
- Removed unsupported Advana, MongoDB, and ADE product connection flows while preserving existing
  encrypted legacy rows.
- Added transactional PostgreSQL append/upsert/replace behavior, bounded extraction, reconciliation
  states, owner-scoped catalogs, and encrypted credential handling.
- Added offline fake-connector demo mode; production refuses `DATA_MOVER_MODE=demo`.

## Hedron 1.0.0 repository milestone — 2026-08-30

- Upgraded the runtime and Posit integration to the compatible Hedron 1.0.0 train.
- Aligned with Hedron's coding-agent guidance: scripts are declared on `Page`, interaction
  helpers own HTMX response headers, stable types use public imports, and production dependencies
  are bounded to the tested 1.0 feature line.
- Migrated dependency-heavy fragment endpoints from the removed `component` route role to
  `HedronRouter.view`.
- Updated the Hedron runtime minimum to 1.0.10, the Posit adapter minimum to 1.0.9, and the
  compatible `fastapi-workbench` dependency to 1.0.10.
- Added a narrow Workbench middleware compatibility bridge for the published 1.0 Posit adapter.
- Documented session-scoped operational Workbench deployment with SQLite/live and PostgreSQL/live
  modes, in-process email delivery, and an in-process pipeline runtime.
- Added bounded 0.65 scoped motion/style registration and 0.66 typography presentation profiles.
- Restored the wide desktop canvas and aligned nested auth/workspace surfaces with the selected
  light or dark color mode.
- Refined the desktop art direction with native AmbientCanvas layers, Container width, typography
  tokens, glass surfaces, typed elevation, and bounded active navigation/workflow treatments.
- Persisted each user's light or dark preference and restore it on password and federated sign-in.

## Hedron 0.60.0 repository milestone — 2026-08-23

- Upgraded the runtime and Posit integration to Hedron 0.60.0.
- Added validated 0.60 ThemeSpec authoring with modern color input, accessibility modes, aliases,
  typed flow recipe-family metadata, and native theme preference selection.
- Replaced the remaining brand, toast, connector-canvas, and run-log compatibility CSS with
  Hedron 0.60 built-ins; only server-retargeted request-error placement remains application CSS.

## Hedron 0.59.0 — 2026-08-22

### Changed
- Migrated the shared shell, typed controls, navigation, sizing, and pipeline presentation to
  the Hedron 0.59 contract while preserving Data Mover routes, CSRF, HTMX behavior, and domain
  execution ownership.

All notable changes to Data Mover are documented in this file.

Release-note detail is split into the [release-notes index](https://github.com/eddiethedean/react-data-management-app/blob/7771ee83e9c683f93e78ca228a1689bff7fbecd4/docs/releases/README.md), including the
[Data Mover 0.1.0 baseline](https://github.com/eddiethedean/react-data-management-app/blob/7771ee83e9c683f93e78ca228a1689bff7fbecd4/docs/releases/data-mover-0.1.0.md), the
[Hedron 0.60 repository note](https://github.com/eddiethedean/react-data-management-app/blob/7771ee83e9c683f93e78ca228a1689bff7fbecd4/docs/releases/data-mover-hedron-0.60.md), the
[HTMX Framework 0.16 draft](https://github.com/eddiethedean/react-data-management-app/blob/7771ee83e9c683f93e78ca228a1689bff7fbecd4/docs/releases/hedron-0.16.0.md), and the
[ETL Beta review](https://github.com/eddiethedean/react-data-management-app/blob/7771ee83e9c683f93e78ca228a1689bff7fbecd4/docs/releases/etl-beta-review.md).

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Product releases use `DDMMYY.X`: the first six digits are the release date and `X` increments for
additional releases on the same date. Historical Hedron and framework milestones retain their
original names and are not product-version releases.

## [0.1.0] — 2026-08-06

### Added

- Initial public packaging: MIT license, adopter-first README, and operator docs under `docs/`
  (auth modes, deploy, troubleshooting, FAQ, architecture).
- `CONTRIBUTING.md`, expanded migrations README, and day-to-day Makefile targets.
- Browser HTMX UI (FastAPI + Hedron) for administrator-approved government-email accounts.
- Local password and trusted-header authentication modes.
- Encrypted Advana, MSS, PostgreSQL, and MongoDB credential slots, plus the admin directory,
  invitations, and audit log.
- Transactional queued email delivery with console and SMTP backends.
- Alembic migrations with optional `--adopt-existing` for verified legacy schemas.
- Security architecture and decision register (`SECURITY.md`) with production gate and
  vulnerability reporting guidance.

[0.1.0]: https://github.com/eddiethedean/user-token-management-app/releases/tag/v0.1.0
