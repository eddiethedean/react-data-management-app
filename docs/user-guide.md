# Data Mover user guide

This guide is for people who use the Data Mover browser application to configure connections,
inspect source data, save pipelines, and monitor transfers. Maintainers and deployers should use
the [maintainer guide](maintainer-guide.md) and [deployment guide](deploy.md). For a system-level
view of how definitions and runs work, including the planned validation and transformation model,
see [Data pipeline lifecycle](data-pipelines.md).

## Quick navigation

- [Sign in and understand the workspace](#start-here)
- [Configure a connection](#connections)
- [Build and save a pipeline](#build-a-pipeline)
- [Upload a CSV source](#upload-and-inspect-a-csv)
- [Run, cancel, or retry a transfer](#run-a-transfer)
- [Manage your account](#account-and-administrator-pages)
- [Get help](#more-help)

Data Mover stores each user's connection credentials encrypted, browses provider catalogs, and runs
durable transfers between MSS, MCS-COP, PostgreSQL, and local CSV files. Demo mode (`DATA_MOVER_MODE=demo`)
also includes an offline Databricks connector and uses fake connectors on this host. Real mode
uses the app's in-process background runtime against live systems.

## Start here

### Before you begin

| You need | Why |
|---|---|
| An approved Data Mover account | Access is scoped to the signed-in account. Pending accounts must be approved by an administrator. |
| A provider credential with the required permissions | Data Mover can only browse or write what the remote credential allows. |
| A connected source and destination | Pipeline menus intentionally hide saved credentials that have not passed a health check. |
| A UTF-8 CSV under 5 MB, if using CSV | CSV sources are uploaded, scanned, and owned by your account. |

If you are using a local demonstration, follow [Local seeded demo](#local-seeded-demo) instead of
entering real credentials.

### Sign in

Local-password sign-in starts with the password masked. Select **Show password** to inspect the
value temporarily; the same control hides it again without clearing the field. The offline demo
shows a notice on the sign-in screen to distinguish simulated provider data from a live deployment.
Trusted-header deployments show the organization's sign-in action instead of a local password form.

If the browser stays on **Loading Data Mover**, enable JavaScript and reload. If the message
continues, contact the deployment administrator because the frontend bundle may be unavailable.

1. Sign in with an approved Data Mover account.
2. Open **Connections** and add the systems you want to use. Saving a new or changed bundle runs its
   connection check automatically; submitting an identical bundle does not retest it.
3. Review the result on the provider's card in **Connections**. Select **Test connection** whenever you want to
   repeat the check without changing credentials.
4. Open **Pipeline → Route setup → Configure route**, choose a source and destination, and select existing objects or
   create a new destination table or Foundry file name.
5. Name and save the pipeline. Saving makes the route reusable and enables **Run transfer**.
6. Select **Run transfer** to enqueue a durable run, then open **Live transfer** to follow persisted
   status and in-process task events.

When an action fails, read the feedback panel rather than relying on a disappearing toast. It states
what happened, the next action, the known destination impact, and an opaque **Reference** for
support; a later successful action clears the old error. Connection references remain on the status
card; pipeline references are the durable run IDs. Never paste credentials or a reset link into a
support request.

In demo mode, connectors never contact the hostnames you type. A demo health result says
**Emulated connection only** and proves only that the saved fields can exercise the local emulator.
A displayed Databricks check duration measures local emulation, not remote network latency; it
does not prove that the hostname is reachable or the credential is valid. In real
mode, the app decrypts only the signed-in owner's selected bundle while browsing a catalog or
testing a connection, and only the route's required bundles after a background task claims a run.
Plaintext credentials are not stored in pipeline definitions, run snapshots, catalog caches, or
browser responses.

### What you can see and change

Data Mover scopes connections, CSV uploads, saved pipelines, runs, and account activity to the
signed-in user. Administrators get additional **Team** and **Audit log** navigation, but they still
cannot reveal another user's saved credentials. **Audit log** contains application-wide security
records; **Account → Activity** contains the signed-in user's recent account events. A connection's
**Connected** badge means the latest health check succeeded; it does not grant access to the remote
provider beyond the credential's own permissions.

## Connections

Open **Connections** and choose **Set up connection** or **Edit credentials** on the provider's
card. Each connection belongs to the signed-in user; administrators cannot reveal another user's
saved values.

| Connection | Required fields | Optional fields |
|---|---|---|
| MSS (Palantir Foundry) | API endpoint, API token | Default dataset RID, branch, TLS CA profile, token expiry (UTC) |
| MCS-COP (Palantir Foundry) | API endpoint, API token | Default dataset RID, branch, TLS CA profile, token expiry (UTC) |
| PostgreSQL | Host, port, database, username, password, SSL mode | Connect timeout, application name |
| Databricks | Workspace URL, personal access token, compute type and ID, SQL HTTP path | Token expiry (UTC), startup policy (manual by default; automatic startup requires owner consent) |

For step-by-step Databricks setup, see [Find and enter your Databricks connection details](providers/databricks-credentials.md),
including screenshots, token creation, and matching compute IDs to HTTP paths.

The offline `make demo` launcher enables Databricks with synthetic credentials; see
[Local seeded demo](#local-seeded-demo). Databricks connections, catalog browsing, and compute
startup controls are enabled by default. Live schema inspection, row counts, source transfers,
and Delta create/append/replace require an explicit operator attestation of metadata visibility.
The default writer follows its prerequisites and stays disabled until that attestation is supplied.
Writes require a configured private staging schema; automatic startup requires owner consent on
the connection. Live acceptance and release remain tracked in the
[operator guide](providers/databricks.md) and [acceptance ledger](plans/databricks-acceptance.md).
When `PIPELINE_ENABLE_DATABRICKS=false`, the connection form is unavailable. The API token is
encrypted with the same owner-scoped storage as other connections.

### Finding connection values

For PostgreSQL, use the [pgAdmin credential guide](providers/postgres-credentials.md) for
screenshots and steps to find the host, port, login username, target database, and SSL settings.
Obtain the database password from its issuer or approved secret manager. The guide distinguishes
the target database from pgAdmin's maintenance database and explains runtime certificate and
network requirements for Posit Connect.

For MSS and MCS-COP, follow the [Foundry credential guide](providers/foundry-credentials.md)
for screenshots and steps to find the approved API base, development token, dataset RID, branch,
and TLS profile. It also explains Palantir's production OAuth requirements and the limits of
Data Mover's current token-based connection checks.

Saving a new connection validates its fields, stores the encrypted bundle, and runs the provider
health check automatically. To edit a configured connection, enter only the fields you want to
change, then select **Save changes**. Masked placeholders show where a saved value exists; leaving
fields blank or selecting **Keep saved value** preserves the encrypted values. Use **Clear saved
value**, **Reset to default**, or **Clear entered expiry** for optional fields when available.

Access-detail changes are tested automatically. Changing only the Databricks startup policy or an
entered token expiry preserves the previous connection check without contacting the provider.
Submitting the same normalized bundle leaves its encrypted value, timestamps, and latest
validation result unchanged and does not contact the provider.
Changing the authentication server or TLS trust settings requires entering the token or password
again so a hidden credential is never reused in a changed trust context; the other saved fields
can remain blank. If a save is rejected, safe non-secret edits remain in the form so you can
correct them. Enter any newly typed token or password again; the **Show** control is available
only while a new credential is entered. If another tab has changed the saved connection, review
the latest settings and enter your intended changes again.
Changing the Databricks token, workspace, or compute resets startup consent to **Start manually**;
you can then select **Allow automatic startup** and save without re-entering credentials.
If operator settings disable automatic startup, the form explicitly indicates that saving resets
the policy to manual. Expiry-only edits do not interrupt active startup checks or diagnostics.
Replacing a token clears its old entered expiry unless you provide a new one. Deleting a connection
removes Data Mover's encrypted copy; it does not revoke or rotate the credential at the remote
provider.

Use least-privileged credentials. Never paste production tokens into a disposable or shared demo
deployment.

## Connection status

Open **Connections** to see every provider's status and check a saved connection without opening
its editor.

- **Not configured** means no credential bundle is stored for that connection.
- **Untested** means the automatic check could not establish readiness, such as a Foundry connection
  without a default dataset RID.
- **Connected** means the latest connector health check or authorized dataset creation succeeded.
- **Test connection** repeats the health check without changing credentials.

In demo mode the check is local emulation, not a network check. PostgreSQL requires a complete bundle;
Foundry without a default dataset RID remains **Untested**, matching the live connector's inability
to verify dataset access. With a RID, **Connected** means ready for the emulator only and the status
message says that no network request occurred. In real mode the check is a live `SELECT 1` or
Foundry file list using the default dataset RID.

If a status check fails because a saved value is wrong, correct only the affected fields and
save the changes; altered access details are tested automatically. Use **Test connection** to retry transient
provider or network failures without changing the bundle. Data Mover does not reveal which saved
value was previously entered. For a production credential rotation, replace the bundle in Data
Mover and rotate or revoke the old credential at the remote provider according to that provider's
process.

### Token expiry

For MSS, MCS-COP, and Databricks, **Credentials** and **Status** show the saved token's expiry
date in UTC and its source. Dates within seven days show **Expires within 7 days**; dates that
have passed show **Expiry date passed**. The warning is recalculated when the page or fragment
renders; it is not a background notification or an automatic credential refresh.

The app uses matching Databricks token metadata from a live connection check when available.
Otherwise, it uses the optional **Token expires at (UTC)** value entered on the connection,
then an `exp` claim if the token is a readable JWT. You can change or clear an entered date without
re-entering the token or retesting the connection. A known provider-reported date (or no-expiry
result) retains precedence, and the form separately shows your saved entered date. JWT signatures are not
verified for this display: these dates are labeled **unverified token claim**. Opaque tokens
without a supplied date show **Unknown**. A Databricks response with no scheduled expiry says
so explicitly; it does not mean the token cannot be revoked or invalidated.

These dates are advisory. A future date does not establish that a token is valid, and an unknown
date does not fail a connection. Use **Test connection** for a current connectivity check.
The app does not renew or revoke tokens. Replacement credentials clear the old expiry metadata;
existing saved connections initially show **Unknown** until retested or replaced. PostgreSQL
uses a password and has no API-token expiry display.

![Actual demo connection status with approaching and passed expiry warnings](screenshots/token-expiry-status.png)

*November 16, 2026 capture with synthetic credentials and user-supplied dates. At capture, the
MSS date was within seven days and the MCS-COP date had passed. Health checks are emulated; the
warnings illustrate saved dates and do not verify real token validity.*

## Build a pipeline

The Pipeline page starts with a three-step **Connect → Configure → Run** summary, followed by
three task tabs:

- **Route setup** shows saved connection readiness. Select **Configure route** to load the route editor,
  including the route name, write mode, source and destination selectors, schema and row-count preview,
  save/run actions, and provider capability details. Signing in and viewing the workspace do not
  access saved provider credentials.
- **Live transfer** contains the current or most recent run, stage progress, metrics, schema
  comparison, and persisted worker events.
- **Saved routes** contains reusable pipelines that you can load or run again.

The tabs and the route's save/run actions appear before the detailed provider capability panel so
the next task remains visible in the main desktop workspace.

A remote provider normally appears in a source or destination menu only after the signed-in user has
saved it and its validation status is **Connected**. MSS/MCS-COP is the narrow exception: an
**Untested** saved connection may appear as a destination so the user can create its first dataset;
successful creation validates that connection. The menu also removes destinations whose writer is
disabled and providers that do not form a capability-compatible route with the selected opposite
end. If no remote connection is ready, the source menu offers CSV only.

### Choose the source

Remote sources are MSS, MCS-COP, and PostgreSQL. In the offline demo, Databricks also appears:
choose a catalog/schema such as `demo.analytics` and an existing Delta table. Live Databricks
routes require their operator and live-acceptance gates to be satisfied. After choosing PostgreSQL,
select an existing schema and table. For a Foundry source, enter the source dataset RID directly and enter one or more supported
file paths, separated by commas or new lines; the RID does not have to be the default RID saved with
the connection. Known datasets and files are offered as suggestions, but custom paths remain
available. Use **Swap direction** to exchange a compatible source and destination route. The
reverse route is available only when the destination writer is enabled by the operator and both
ends resolve to one known object. Multi-file, `all_supported`, and unlisted Foundry source entries
cannot be swapped because a Foundry destination writes one named parquet file.

You may also choose **CSV file** and upload a local file. CSV is source-only.

### Choose the destination

The builder derives compatible routes from provider capabilities. MSS, MCS-COP, PostgreSQL, and CSV
can feed any configured destination they support, including same-system copies between different
objects; CSV remains source-only. PostgreSQL uses schema/table names; Foundry uses
dataset RID, branch, and a destination file name (Snappy Parquet). New PostgreSQL table names must:

- contain 1–63 characters;
- start with a letter; and
- use only letters, numbers, and underscores.

For an offline Databricks destination, select `demo.analytics` or `demo.staging`, then choose an
existing Delta table or **Create a new table**. Name the new table under **Target schema & creator**.
Use **create** for a new table, **append** to add rows, or **replace** to replace its contents;
Databricks does not offer upsert. These demo operations do not enable live writers.

The builder rejects a route whose destination is the same object as its source. This is especially
important for PostgreSQL append, which would otherwise duplicate the source table on every run.

For MSS or MCS-COP, expand **Create Foundry dataset**, enter a parent folder RID and dataset name,
then select **Create and select dataset**. The connected API token must have permission to create resources in
that folder (and OAuth clients need `api:datasets-write`). Data Mover saves the returned RID for the
signed-in user, selects the new dataset, and prompts for the first destination file name. This creates
a Foundry dataset—a place for files—not an Ontology object type.

If the saved connection is replaced or deleted while creation is in progress, Data Mover preserves
the current connection status and does not add the old operation's dataset to the saved list.
The remote dataset may already exist: check Foundry before retrying. Overlapping creates with
unchanged credentials can both complete normally.

### Choose a write mode

PostgreSQL supports **append**, **upsert** on a selected destination primary or unique key, and
**replace**. The route editor lists the eligible keys reported by PostgreSQL. Upsert is rejected if
no eligible key exists or if the source no longer contains every key column. The worker rechecks
that constraint immediately before loading.
Replace/recreate loads stage and swap the table in one PostgreSQL transaction, so a failure before
commit preserves the prior table. Foundry destinations replace a named file through a committed v2
upload transaction. When creating a PostgreSQL table, you can select source columns for a primary key
or add a generated `BIGINT` identity key; a source primary key is kept when available and no override
is selected. After an append route creates its table, its primary key is fixed; choose replace to
rebuild the table with a different key. When loading source-supplied values into an existing identity
or `SERIAL`/`BIGSERIAL` column, a sequence with `CACHE 1` is required. If the sequence needs
advancing, the PostgreSQL connection must own it so the restart can block concurrent generated keys.
Foundry source and destination locators inherit the default branch from the validated connection
when the pipeline is saved, except newly provisioned datasets, which use their default
`master` branch. The saved branch and `UPDATE` transaction type are sent explicitly on upload. Older
NIPR deployments that reject that request with HTTP 400 receive one compatibility retry using the
legacy `preview=true` parameter. If a v2 dataset route is unavailable, Data Mover tries the matching
stable v1 dataset operation; authorization, throttling, server, and ambiguous network failures never
trigger a version fallback. File catalogs and
`all_supported` extraction follow every provider page; configured safety limits fail explicitly
instead of returning partial results.
Timed-out Foundry uploads are recorded as `publish_uncertain` and are not auto-retried.

In the schema preview, compare **Detected type** with **Sent as** or **New column type**. Use
**Cast to** or **Create as** to override a column's detected type; the automatic choice shows the
type that will be used. Available casts
include text, boolean, integer widths, floating point, decimal, date/time, interval, and binary.
The route editor keeps connection and object selection under **Connections & route**. Open **Target schema &
creator** to review column types. When you select **Create a new table** or **Create a new file**,
that tab collects the new name, PostgreSQL primary-key choice, and **Create as** type for each
source column. The planned target schema updates as you change types or keys, before the first run
creates the table or writes the Parquet file. For Foundry, you can also create and select an empty
dataset in this tab; that dataset is provisioned when you choose **Create and select dataset**.
If the source does not expose its schema yet, enter a column name under **Add a cast by column name**.
Leave **Use detected type** selected to keep automatic inference. Casts apply to every batch and are
strict, so a run stops with a schema error if a value cannot be converted or an integer or decimal
cast would change its numeric value. A new PostgreSQL table
uses the selected type; casts do not change an existing table's column definitions. For a single
Foundry file up to 2 MB, Data Mover reads the file for a column preview and caches that preview
briefly. Larger and multi-file sources still offer the name-based cast control; the worker checks
their actual schema during the run.

PostgreSQL timestamp columns must agree about timezone semantics. An aware source cannot silently
load into an existing naive `TIMESTAMP`, or vice versa; choose a compatible destination or review an
explicit supported conversion. New tables preserve aware timestamps as `TIMESTAMPTZ`. Loading into
an existing `REAL` or `DOUBLE PRECISION` column also stops if a source integer would be rounded;
the transaction rolls back. Row-count verification alone cannot prove value equality.

CSV profiling preserves leading-zero identifiers as text, keeps large integers and scientific
notation as exact decimals when they fit within 38 digits, and distinguishes dates, times, and
time-zone-aware timestamps. A Foundry CSV is profiled across the whole file at run time, including
when it is too large to preview. If the values in a column disagree on a safe type, the detected
type is text; select a cast only when the values can be converted consistently.

## Upload and inspect a CSV

Choose **CSV file · Upload from device**, select a file, and run the scan. Data Mover stores the upload
for the signed-in user and shows the detected columns, inferred types, completeness, and examples.

Limits and validation rules:

- `.csv` filename and UTF-8 encoding (a UTF-8 BOM is accepted);
- 5 MB maximum file size;
- at most 200 columns;
- one non-empty, case-insensitively unique header per column;
- header names no longer than 128 characters;
- no control characters, such as line breaks or tabs, inside header names;
- consistent column counts on every non-empty row; and
- cells no larger than 128 KB.

Data Mover recognizes comma, semicolon, tab, and pipe delimiters. Inferred types are `boolean`, `integer`,
`decimal`, `date`, `time`, `datetime`, `text`, and `empty`. Scientific notation is treated as decimal.
Time-zone-aware timestamps retain the represented instant with UTC-aware extraction; the original
offset spelling is not retained. Supported time spellings include `12:34`, `T12:34:56`,
`12:34:56,123` (quoted in comma-delimited CSV), and `12:34.5` (12:34:00.5). Extraction normalizes
those forms without dropping nanosecond digits. Unicode numeric spellings and ISO week dates
outside the parser's grammar remain text. Type detection is
conservative: mixed values fall back to `text`, while integers mixed with decimals become `decimal`.
The run uses the scanned types, so the preview and transfer agree on dates, times, and numbers.
If a header contains unsupported characters, rename the column and upload the file again. An older
upload with an unsupported name returns validation feedback when scanned for sensitive data.

## Save and reuse pipelines

In **Route setup**, give the route a name of at least three characters and select **Save pipeline**.
**Run transfer** remains disabled until the route has been saved and is ready. Saved pipelines are
owned by the current user and appear under **Saved routes**. Loading restores the route, including
its CSV upload reference when applicable. If a connection used by a saved pipeline is later
deleted, the card reports **Connection required**.

## Run a transfer

Before running, the **Schema & row counts** review shows the selected source and destination
columns, types, nullability, primary key, and available row counts. Select **Run transfer** to
enqueue a run. Demo mode may complete the run immediately with fake connectors. Real mode runs in
the app's in-process background runtime. After completion, **Run schema & row counts** shows the persisted
source and destination schemas plus destination counts before and after the run. The destination
metric includes a signed delta such as `1,000 → 1,250 rows` and `+250 rows`. Providers without a
portable count API are labeled as unavailable rather than showing an estimate. Every preview and
run fact also identifies whether it is exact, estimated, captured during the run, or unavailable.

At the end of **Route setup**, the **Route capabilities** panel explains what the selected providers
can expose before and after a run. For example, a catalog estimate is different from an exact
destination count, and Foundry file routes may only provide a local manifest after the transfer.

The live transfer panel uses separate source and destination cards and one progress meter.
Active percentages describe stage progress, not an exact percentage of bytes or rows copied.
Directional packets move only during loading. The final state shows a success check, cancellation
pause, or failure indicator; cancelled and failed runs report destination impact instead of a
completion meter. Motion stops when loading ends and respects reduced-motion preferences.
See matching [light/dark screenshots and animations](screenshots/README.md).

Use **Cancel run** in the live monitor, then confirm in the dialog. The worker stops at its next
safe checkpoint, and the monitor stays active until the background task records a terminal state.
Retry is shown only for failures marked safe to retry. If a
task loses its lease after destination work begins, a Foundry upload outcome is uncertain, or final
run-state persistence fails after the destination commits, the run enters **Failed / reconciliation
needed** and the monitor provides **Record reconciliation review**. Inspect the destination first;
recording the review unlocks the explicit retry control, but does not clear the persisted uncertainty
or make an uncertain write safe automatically. The enqueue guard still requires that review for every
retry path.

### Transfer lifecycle

| Status | Meaning | Your next step |
|---|---|---|
| **Queued** | The run is waiting for an in-process task lease. | Wait, or cancel if it was submitted by mistake. |
| **Validating** | Credentials, locators, and safety rules are being checked. | Wait; a validation failure includes a message in the run log. |
| **Extracting** | Rows are being read from the source. | Monitor source counts and the event log. |
| **Loading** | Batches are being written to the destination. | Avoid changing the destination outside the pipeline while it runs. |
| **Verifying** | The destination is being checked against the transfer manifest. | Wait for success or inspect the verification event. |
| **Succeeded** | The run completed and persisted its final counts. The monitor states whether the provider supplied exact counts or only a local manifest. | Review the destination and keep the run for audit history. |
| **Failed** | The run stopped before a successful final state. | Read the error summary; correct the pipeline or connection before retrying. |
| **Cancelled** | A cancellation request was honored. | Start a new run when the source and destination are ready. |
| **Failed / reconciliation needed** | Destination effects may exist but the app could not prove a safe terminal result—for example a lease loss during loading/verifying, an uncertain Foundry upload, or failure after destination commit. | Do not blindly retry; have an operator inspect the destination first. |

The terminal recovery panel shows the sanitized error code and summary. A retry action appears only
when the connector marks the failure retryable. Reconciliation-required runs remain blocked from
retry until an operator has reviewed the destination.

Foundry publish timeouts may be marked **publish uncertain** in the event details. Treat the remote
destination as unknown until an operator confirms whether the file was published.

## Appearance and accessibility

Use the color-theme control in the application header to move between the light and dark workspace.
The preference is saved to the signed-in account and a host-owned browser cookie so it can be
restored at the next sign-in. The desktop workspace supports keyboard navigation, a skip link, and
forced-colors/high-contrast browser modes. Press Tab after the page loads to reach **Skip to main
content**, then press Enter to focus the main area without changing the page URL. If a control is
difficult to reach, try keyboard navigation or a wider desktop viewport; server-side validation
remains the same.

## If something goes wrong

| Symptom | What to check first |
|---|---|
| A provider is missing from Pipeline | Open **Connections** and verify the provider's card says **Connected**. |
| Save or Run is disabled | Scan the CSV, choose distinct source/destination objects, save route edits, and resolve every readiness message. |
| A run stays queued | Check the app logs, retry/lease deadlines, and notification health. PostgreSQL wakes recovery on queue changes; `PIPELINE_BACKGROUND_POLL_SECONDS` controls fallback if notifications are unavailable. |
| A connection says Untested | Complete missing provider setup, such as a default Foundry dataset RID, then save the changed bundle or select **Test connection** to retry. |
| A saved pipeline says Connection required | The owner deleted or replaced a required connection; restore and test it, then reload the pipeline. |
| An email link never arrives | Local deployments print links in the app log; production email is delivered by the app's in-process background task, so operators should check the app logs, `email_outbox`, and SMTP relay. |

For mount-path, login, email, CSV, and transfer failures, use the detailed [troubleshooting guide](troubleshooting.md).

## Local seeded demo

Operators can run `make demo` to create the printed demo account, seed fake encrypted bundles for
MSS, MCS-COP, PostgreSQL, and Databricks, and serve on port 8765. The seed uses `.demo.invalid` endpoints and
conspicuously fake secrets. Demo seeding is blocked when `APP_ENV=production` or
`DATA_MOVER_MODE=real`.

The Databricks demo provides a simulated running SQL warehouse and Delta tables in
`demo.analytics` and `demo.staging`. Browse these tables, use them as sources, or create,
append to, and replace demo destinations. All operations stay local; no Databricks account,
API token, or paid compute is needed. Table changes last until the app process stops.
Built-in table identities stay stable across restarts so saved routes remain usable. Routes
saved before this identity fix need their Databricks table reselected and saved once.
Set `PIPELINE_ENABLE_DATABRICKS=false` before `make demo` to omit this connection. Direct
`seed-demo-connections` calls also include Databricks by default unless the provider flag is false.

## Account and administrator pages

- **Account** contains profile, password, active-session, and recent account-activity tabs.
- **Connections** contains only remote credential and connection-status controls.
- Administrators can use **Team** for invitations, approvals, enable/disable actions, and account
  management. New invitations default to the **User** role. Choosing **Administrator** opens a
  confirmation that names the recipient and describes the added access; canceling it sends nothing.
  Use that role only when the recipient needs team-management and application-wide audit access.
  The inviter is copied on the invitation email when the inviter has an email address.
- Administrators can use **Audit log** to review application-wide events, including connection,
  CSV, pipeline, authentication, and account-management changes.

### Run readiness checks

On **Admin → Diagnostics**, the warning beside **Start readiness suite** explains that a stopped
Databricks cluster or SQL warehouse can start and incur charges when the saved connection allows
startup. Review it before starting the suite. Route-matrix startup consent is a separate choice and
does not replace the saved connection's startup policy or deployment gates.

Opening a suite from **Recent runs** brings its results into view directly under the list. In a
route plan or suite result, expand the list of cases outside the selection to see which ones were skipped.

### Verify the CSV to PostgreSQL smoke transfer

With an operator-approved PostgreSQL scratch mapping, create and accept a current preview under
**Admin → Diagnostics**, then explicitly choose **Run CSV to PostgreSQL smoke transfer**.
Accepting alone does not write data. The app loads six built-in synthetic rows into a new
scratch table, attempts exact typed destination readback, and reports cleanup independently.
Reopen the finished suite from **Recent diagnostic runs**. If a resource hold remains, complete
the [cleanup and reconciliation procedure](stories/live-deployment-diagnostics-postgresql-smoke-transfer.md#resolve-cleanup-and-reconciliation)
before releasing it. See the [CDO-5054 administrator guide](stories/live-deployment-diagnostics-postgresql-smoke-transfer.md)
for configuration, launch and result interpretation.

### Verify routes and write policies

Choose **Admin → Diagnostics → Route and write mode diagnostics** to preview CSV fan-out,
remote source verification to an explicit reference sink, or full/subset route coverage.
Prepare the exact approved synthetic fixtures and scratch mappings first. Review generated
targets and limits, accept the plan, then explicitly launch it. Seed verification, final readback
and cleanup remain separate outcomes. See the [LD-6 route matrix guide](stories/live-deployment-diagnostics-route-and-write-mode-coverage.md)
for policy expectations, startup consent and cleanup.

### Share a live diagnostic support report

Open **Admin → Diagnostics**, run connection checks, the approved PostgreSQL smoke transfer or an accepted route matrix,
and reopen the owned run after it finishes.
Under **Support report**, review the exact sanitized plain text. Select **Copy report**,
select the text yourself if clipboard access is unavailable, or **Download report**.
The report is versioned and includes the build, live/demo mode, check outcomes, timing,
support references, and any linked transfer and cleanup evidence. It excludes credentials,
provider locations, raw rows, and arbitrary errors. Share only the reviewed text through the
approved support channel. Use the exported reference to find in-deployment evidence;
[CDO-5047's story guide](stories/live-deployment-diagnostics-support-report.md) explains
the workflow and the distinction between readiness and transfer verification.

### Review application errors

Open **Admin → Audit log** and select **Errors only**. This shows new application and provider
failures, rejected operations, blocked transfers, and uncertain outcomes alongside the normal
audit history. Open **View error details** to see the reference ID, time, operation, provider,
run and request identifiers, error code, and available diagnostic facts such as SQLSTATE, HTTP
status, retryability, and exception stack locations. Select **Copy error details** to share the
structured report with the support team. You can paste a support reference or run ID into
**Event type or reference** to find its records.

Reports omit submitted values, provider response bodies, credentials, and arbitrary exception
messages. The application database stores these records after the operation finishes; if that
database is unavailable or the process is interrupted before persistence, operators should
consult the Posit deployment logs using the same reference ID instead.

The **Event type or reference** field accepts an event name, support reference, or run ID. Select
an outcome and **Filter**, or press Enter, to apply the draft filters. The applied event type,
outcome, and page are kept in the URL, so a filtered view can be bookmarked or reloaded; paging
preserves both filters, and browser Back and Forward restore earlier views.

### Make an existing user an administrator

Open **Team**, find the account in the directory, and select **Make administrator**. Check the
email address and the listed privileges in the confirmation dialog, then confirm. The action is
available only for an active account with a verified email address. Accounts that use local
password sign-in also need a password set.

The account keeps its existing roles and gains the **Administrator** role. Promotion ends the
user's current sessions. They can use **Team** and **Audit log** after they sign in again. To
review who granted the role and which roles changed, filter **Audit log** for
`admin.user.roles_changed`.

If the response is lost, **Team** refreshes the directory before offering another attempt. Check
the account's **Roles** and status: stop if the Administrator role is present, and retry only if
the refreshed account is still active, verified, and not already an administrator.

### Sign out and sessions

Use the account identity link in the upper-right corner to open **Account**, or use the adjacent
**Sign out** button to end the current session. The Account page shows active sessions and recent
account activity. Revoke an unfamiliar session immediately, then change your password or contact
the identity-proxy administrator according to your organization's incident process.

## Safety and limitations

- Demo mode does not contact remote APIs.
- Real mode contacts allowlisted Foundry hosts, configured PostgreSQL servers, and approved
  Databricks workspaces. Databricks provider and compute controls are enabled by default; schema
  inspection, row counts, source transfers, and destination writes stay blocked until an operator
  explicitly verifies metadata visibility for the deployment's principals and workspaces.
- Saved credentials are encrypted at rest, but a demo deployment is not an approved secret manager.
- CSV content, spool files, and saved pipelines are real application data.
- Data Mover does not itself provide an ATO, FedRAMP package, FIPS validation, identity proofing, or
  clearance verification. See [SECURITY.md](../SECURITY.md).
- Operator runbook: [in-process pipeline runtime](runbooks/pipeline-worker.md).

## More help

- [Quick start](../README.md#quick-start)
- [FAQ](faq.md)
- [Troubleshooting](troubleshooting.md)
- [Authentication modes](auth-modes.md)
- [Deployment guide](deploy.md)
- [Provider protocol notes](providers/mss.md)
