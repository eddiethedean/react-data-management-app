# Deploy Data Mover to Posit Connect

Choose one of the two supported paths:

- **Workbench** for a session-scoped live deployment;
- **Connect** for the persistent PostgreSQL-backed application.

Both deployment paths use real provider connections and PostgreSQL. SQLite and demo-only fixtures
are for local development and tests only. Build the React bundle with `npm ci && npm run build`
before packaging. The wheel and app image include the built assets, and FastAPI serves them in
production.

Before deploying, review the [production security gate](../SECURITY.md#production-security-gate) and
[configuration reference](configuration.md).

Databricks appears in Connections by default, including on Posit Connect. Set
`PIPELINE_ENABLE_DATABRICKS=false` to hide it. An existing false environment override takes
precedence over the default; remove it or set it to true, then restart the app.
Catalog browsing and compute startup controls also default to enabled. Source transfers and Delta
create/append/replace require metadata visibility verification; only after verifying coverage for
the deployment's principals and workspaces, set `PIPELINE_DATABRICKS_METADATA_VISIBILITY_VERIFIED=true`.
The unspecified writer follows all prerequisites, so false verification overrides disable the
writer without preventing startup. Explicit writer=true with a false prerequisite is rejected.
Configure the workspace host allowlist and an existing private `PIPELINE_DATABRICKS_STAGING_SCHEMA`
for writes (default: `main.data_mover_staging`). See the [Databricks operator guide](providers/databricks.md)
for permissions, startup consent, and the live acceptance record.

PostgreSQL background recovery uses committed notifications and known work deadlines instead of
polling empty queues. Apply all migrations through the current schema head before startup;
`0027_queue_notifications` installs pipeline wakeups and `0029_durable_diagnostic_suites`
extends those wakeups to diagnostic suites. Allow one additional persistent database connection
per app process. Use a direct or session-pooled endpoint;
transaction pooling is incompatible with the listener. Disabled notifications use polling;
unavailable notifications log a warning and fall back to `PIPELINE_BACKGROUND_POLL_SECONDS`
(default: 60 seconds).
Setting that override to `60` and restarting the content also reduces query volume on earlier
versions. Change or remove any old `=2` override; redeployment preserves environment settings.
See the [runtime runbook](runbooks/pipeline-worker.md#database-audit-volume) for rollout and verification.
Application `LOG_LEVEL` does not control database auditing.

## Switch the frontend

Run the operator commands with the same database settings as the deployment.

```bash
python -m app submissions pause
python -m app submissions status
```

The database records the pause for all instances. New transfer and diagnostic submissions stop at
the queue boundary. Existing runs, diagnostic child work, status reads, and safe replays continue.
Wait until the status command shows zero queued or active transfers and zero active diagnostic suites
before restarting. Check the existing run history for reconciliation and cleanup holds.

Deploy the React-only bundle through your normal release process. Reopen existing run and suite
history and verify readiness, mounted sign-in, and sign-out. If rollback is required, redeploy the
previous verified application package. Then run:

```bash
python -m app submissions resume
```

Run `make connect-smoke` with a Connect license to check the packaged React shell, mounted assets,
credentials, session refresh, and logout. The licensed `make workbench-test` suite covers React
sign-in and reload through the session mount and the legacy proxy entry point.

## Workbench

Use this path for a live, single-session Workbench deployment. Create the environment file and
install the app and build its React frontend:

```bash
cd /path/to/react-data-management-app
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
npm ci
npm run build
test -f .env || cp .env.example .env
chmod 600 .env
```

Edit `.env` with these values, replacing the development secrets with strong values:

```dotenv
APP_ENV=development
DATA_MOVER_MODE=real
DATABASE_URL='postgresql+psycopg://USER:PASSWORD@HOST:5432/DBNAME'
PUBLIC_BASE_URL='https://workbench.example.gov'
COOKIE_SECURE=true
COOKIE_PATH=auto
ALLOWED_EMAIL_DOMAINS='example.gov,example.mil,socom.mil'
PIPELINE_SPOOL_ROOT='/path/to/data-mover-spool'
PIPELINE_ALLOWED_HTTPS_HOSTS='mss.example.gov,mcscop.example.gov'
EMAIL_BACKEND=console
```

MSS, MCS-COP, and PostgreSQL are enabled as both sources and destinations by default. CSV is
source-only. To suspend writes to one remote provider without removing its source access, set that
provider's `PIPELINE_ENABLE_*_WRITER=false` and restart the app.

Create the spool directory:

```bash
mkdir -p /path/to/data-mover-spool
chmod 700 /path/to/data-mover-spool
```

Then initialize and run the app:

```bash
scripts/run-workbench.sh migrate
scripts/run-workbench.sh admin --email admin@example.gov
scripts/run-workbench.sh web
```

The `web` command prints the current Workbench URL and keeps the single app process running. Ending
the Workbench session stops the deployment.

## Connect

### 1. Install

Run these commands from the checkout that will be published:

```bash
cd /path/to/react-data-management-app
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e . rsconnect-python
npm ci
npm run build
python -m pip check
```

### 2. Configure

For the first deployment, create a private environment file and fill in the production values from
[`.env.example`](../.env.example):

```bash
test -f .env || cp .env.example .env
chmod 600 .env
```

At minimum, set:

- `APP_ENV=production` and the final HTTPS `PUBLIC_BASE_URL`;
- PostgreSQL `DATABASE_URL`;
- independent `JWT_SECRET`, `SESSION_PEPPER`, and `CSRF_SECRET` values;
- `API_TOKEN_ENCRYPTION_KEYS` and `API_TOKEN_ACTIVE_KEY_ID`;
- `AUTHENTICATION_MODE`, `COOKIE_SECURE=true`, and `ALLOWED_EMAIL_DOMAINS`;
- `EMAIL_BACKEND=smtp`, `EMAIL_REDACT_SENT_BODIES=true`, and the approved SMTP settings; and
- `DATA_MOVER_MODE=real`, `PIPELINE_SPOOL_ROOT=deployment/spool`, and
  `PIPELINE_ALLOWED_HTTPS_HOSTS`.

The default writer policy allows PostgreSQL, MSS, and MCS-COP destinations. If deployment policy
requires a narrower set, add the relevant `PIPELINE_ENABLE_*_WRITER=false` override to `.env` and
pass that variable through `rsconnect deploy`. CSV cannot be configured as a destination.

Generate application secrets without putting them in shell history:

```bash
python - <<'PY'
import base64, json, secrets
print("JWT_SECRET=" + secrets.token_urlsafe(48))
print("SESSION_PEPPER=" + secrets.token_urlsafe(48))
print("CSRF_SECRET=" + secrets.token_urlsafe(48))
print("API_TOKEN_ENCRYPTION_KEYS=" + json.dumps({"production-v1": base64.b64encode(secrets.token_bytes(32)).decode()}))
print("API_TOKEN_ACTIVE_KEY_ID=production-v1")
PY
```

### 3. Initialize the database

Source the private environment file, create the bundle-local spool directory, and run the
migrations:

```bash
set -a
. ./.env
set +a
mkdir -p deployment/spool
touch deployment/spool/.keep
chmod 700 deployment/spool
python -m app migrate
python -m app schema-status
python -m app create-admin --email admin@example.gov
```

Use an administrator address from `ALLOWED_EMAIL_DOMAINS`. `schema-status` must report that
`Current` equals `Head`.

### 4. Register Connect

Register the Connect server once on the publishing host:

```bash
read -rsp 'Connect API key: ' CONNECT_API_KEY
printf '\n'
rsconnect add \
  --server https://connect.example.gov/ \
  --name my-connect \
  --api-key "$CONNECT_API_KEY"
unset CONNECT_API_KEY
```

### 5. Publish

#### First deployment

For the first deployment, create a new Connect content item:

```bash
rsconnect deploy fastapi \
  --name my-connect \
  --title "Data Mover" \
  --entrypoint app.main:app \
  --new \
  --no-verify \
  -E APP_ENV \
  -E PUBLIC_BASE_URL \
  -E DATABASE_URL \
  -E JWT_SECRET \
  -E SESSION_PEPPER \
  -E CSRF_SECRET \
  -E API_TOKEN_ENCRYPTION_KEYS \
  -E API_TOKEN_ACTIVE_KEY_ID \
  -E AUTHENTICATION_MODE \
  -E PASSWORD_ONLY_PRODUCTION_RISK_ACCEPTED \
  -E COOKIE_SECURE \
  -E COOKIE_PATH \
  -E ALLOWED_EMAIL_DOMAINS \
  -E EMAIL_BACKEND \
  -E EMAIL_REDACT_SENT_BODIES \
  -E EMAIL_FROM \
  -E SMTP_HOST \
  -E SMTP_PORT \
  -E DATA_MOVER_MODE \
  -E PIPELINE_SPOOL_ROOT \
  -E PIPELINE_ALLOWED_HTTPS_HOSTS \
  --exclude '.env' \
  --exclude '.venv' \
  --exclude 'node_modules' \
  --exclude '**/__pycache__/*' \
  --exclude '**/*.db' \
  --exclude '**/*.sqlite3' \
  --exclude 'tests' \
  --exclude 'demo-app' \
  ./ deployment/spool/.keep
```

The `-E NAME` options send values from the current shell without putting secret values in the
command line. The extra `.keep` file ensures the writable spool directory is included in the
bundle. `rsconnect-python` discovers the root `requirements.txt` automatically, so this command
does not require the newer `--requirements-file` option. Add `-E NAME` for any optional settings
used by this deployment, such as
`SMTP_USERNAME`, `SMTP_PASSWORD`, or a CA bundle path.

After the first deployment, set `PUBLIC_BASE_URL` to the exact Connect content URL in the app's
Connect environment settings. Keep the local `.env` consistent if it is used for maintenance.
Use `--no-verify` only when the publishing host cannot reach the deployed URL; otherwise omit it.

<a id="redeployment-preserve-existing-secrets"></a>

#### Redeployment: migrate before publishing and preserve existing secrets

Open the existing app in Connect and copy its content GUID from the **Info** tab. Target that GUID
explicitly with `--app-id` and the same registered server (`--name my-connect`) on every
redeployment. `rsconnect info .` can also show the locally saved deployment target, but the explicit
GUID ensures the command targets the intended content item even from a different checkout.
`--new` creates a separate content item with separate environment settings; omit it for updates.

**Required before publishing a new build:** Arrange an approved maintenance window, stop the
existing content from processing work, and take a recoverable backup. Using the deployment
database credentials through the approved maintenance environment, run
`python -m app migrate` from the checkout being published and verify
`python -m app schema-status` reports **Current** equal to **Head**. This is required for every
schema-changing deployment, even if diagnostic scratch writes are not enabled. Publishing may
start the new process, and the app refuses startup against an older schema. Do not publish
until the migration succeeds. See the [migration guide](../migrations/README.md).

Once the schema is current, use this command for routine redeployments. It omits all `-E` options,
so Connect retains every previously established environment variable, including secrets, and supplies them to the new app
version. There is no need to regenerate, source, or resend application secrets just to publish a
new version. Prepare `deployment/spool/.keep` as in step 3 if publishing from a fresh checkout.

```bash
rsconnect deploy fastapi \
  --name my-connect \
  --app-id YOUR_EXISTING_CONTENT_GUID \
  --entrypoint app.main:app \
  --exclude '.env' \
  --exclude '.venv' \
  --exclude 'node_modules' \
  --exclude '**/__pycache__/*' \
  --exclude '**/*.db' \
  --exclude '**/*.sqlite3' \
  --exclude 'tests' \
  --exclude 'demo-app' \
  ./ deployment/spool/.keep
```

Replace `YOUR_EXISTING_CONTENT_GUID` with the GUID copied from Connect. Add `--no-verify` only if
the publishing host cannot reach the deployed URL. Redeployment does not require creating another admin.

The token-expiry UI requires migration `0026_token_expiry`. Run `make migrate` against the
deployment database before starting the updated application. It adds nullable expiry dates and
an `unknown` source for existing connections, preserving encrypted credentials. Users can then
retest their connections to detect available expiry metadata, or edit only the token expiry date
under **Connections → Credentials** and choose **Save changes**. Leave other saved values blank
or unchanged; expiry-only changes do not require re-entering credentials or retesting. No
additional environment variable is required.

Migration `0027_queue_notifications` adds PostgreSQL queue-change triggers and their notification
function. Apply it before starting the new app; otherwise startup rejects the older schema. It is
a no-op for SQLite apart from advancing the migration revision. Leave
`PIPELINE_QUEUE_NOTIFICATIONS_ENABLED=true` for PostgreSQL's idle wait behavior. The fallback
interval does not become an idle polling timer while the notification connection is healthy.

#### Explicitly replace an environment value

Change a saved value only when the user explicitly intends to replace it. Either edit that variable
in the app's Connect environment settings, or export its intended replacement in the publishing
shell and add only that variable's `-E NAME` option to the redeployment command above. For example,
add `-E SMTP_PASSWORD` to send an explicitly supplied replacement SMTP password. Omitted variables
remain unchanged. Do not reuse the first-deployment `-E` list for routine updates: those options
overwrite saved values with the current shell values.

Connect applies supplied environment updates before uploading and deploying the bundle, so an
explicit replacement takes effect even if deployment fails. See
[Posit's environment-variable deployment behavior](https://docs.posit.co/connect/user/publishing-cli/#environment-variables).

### Configure approved live diagnostics on Connect

Readiness diagnostics need no scratch mapping. They can test configured connections and,
when explicitly permitted by the saved Databricks connection and deployment gates, start
compute and wait for SQL readiness. Scratch writes are disabled by default.

For the optional LD-5 (CDO-5054) smoke test:

Complete the mandatory database upgrade in the initialization or redeployment procedure
*before* publishing; it is not dependent on scratch configuration.

1. Have the deployment operator provision a dedicated, existing PostgreSQL scratch schema on
   an approved endpoint other than the application database. Grant only the required role
   permissions. Generate its non-secret endpoint fingerprint and prepare the JSON approval
   using the [PostgreSQL smoke configuration instructions](configuration.md#configure-the-postgresql-smoke-transfer).
2. Configure `DIAGNOSTIC_SCRATCH_APPROVALS` in the Connect content's environment settings
   and confirm `PIPELINE_ENABLE_POSTGRES_WRITER=true`, writable private
   `PIPELINE_SPOOL_ROOT`, and suitable `PIPELINE_MAX_SOURCE_BYTES`. Set
   `DIAGNOSTIC_RUN_RETENTION_DAYS` only if approved policy requires a different support window.
   Leave the scratch approval empty if the deployment is not authorized for diagnostic writes.
   Pass only deliberately supplied new values with `-E NAME` when publishing; routine
   redeployments must not overwrite stored settings. Never add credentials to the approval JSON.
3. Restart the content and confirm readiness. The initiating administrator saves their own
   PostgreSQL credentials in **Connections**. Run **Admin → Diagnostics → Run connection checks**
   first; absence of an approved scratch mapping does not block that readiness workflow.

For LD-6, follow the [route matrix configuration](configuration.md#configure-route-and-write-mode-diagnostics)
and prepare the exact synthetic source fixtures before launch. Use dedicated test-only destination
and staging namespaces, separate source and destination grants, explicit write modes, and optional
Foundry sibling/parent-folder grants. Do not configure production schemas or bypass disabled
writer, metadata or compute gates. Start with CSV fan-out or a smaller selected subset; record
which cases actually run and whether readback and cleanup are confirmed.

### 6. Start and verify

In Connect:

1. Select Python 3.11.
2. Restrict access to the intended users or groups.
3. Confirm the environment values and restart the content.
4. Open the content URL and confirm `/health` returns `{"status":"ok"}` and `/ready` returns
   `{"status":"ready"}`.
5. Sign in, test a non-sensitive connection, run a test pipeline, and confirm audit events.
6. As the authorized administrator, run **Admin → Diagnostics → Run connection checks**.
   If LD-5 scratch approval is configured, follow the [smoke test guide](stories/live-deployment-diagnostics-postgresql-smoke-transfer.md):
   create, accept and explicitly launch a current preview. Wait for the suite (not just the
   child transfer) to finish. Confirm six expected and observed rows, verified typed readback,
   and automatic removal or the recorded manual cleanup obligation. Reopen the run, resolve
   any holds using the approved workflow, and review/copy the sanitized report. Record the
   environment and safe suite/child references and share through the approved support channel.
   If access or permissions are unavailable, record live acceptance as pending; do not treat
   a local demo or CI result as NIPR evidence.

No separate worker, email service, janitor, cookie proxy, or Nginx rule is required. The Connect
content process owns the UI, email delivery, pipeline execution, lease recovery, and retention
cleanup.

### Midnight event during inactive hours

The FastAPI lifespan starts a request-independent timer in each app process. At midnight in
`SCHEDULED_EVENT_TIMEZONE` (default `America/New_York`, including daylight saving changes), it logs
`app.scheduled_event.ran` with the message `The app ran the scheduled event.` The message includes
`scheduled_at`, `executed_at`, timezone, and process ID. Startup logs `app.scheduled_event.started`
with `next_run`. Keep `LOG_LEVEL=INFO` (or lower) to see both messages in Connect's content logs.
Set `SCHEDULED_EVENT_TIMEZONE=UTC` in Connect's environment settings if midnight UTC is preferred.

Set **Runtime → Min processes** to **1**, then open the content URL once and confirm the startup
message. Posit documents that a worker required by `MinProcesses=1` remains alive beyond its
idle timeout; therefore an already-running process can execute this timer overnight without an
rsconnect schedule or HTTP keepalive. See the
[Connect scheduler lifecycle rules](https://docs.posit.co/connect/admin/appendix/configuration/#runtime-scheduler).

To verify this deployment, close all app tabs before midnight and leave external health checks
or other callers disabled for the test. The next morning, inspect the content logs and confirm
`app.scheduled_event.ran` has an `executed_at` near midnight, before any morning request or new
startup message. A startup message alone does not demonstrate an unattended midnight execution.

This is a process-local log probe: every running worker or Connect node can log its own event.
For one probe per night on a single node, use **Max processes=1** as well. Multiple nodes still
need coordination for a single global execution. Restarts, redeployments, crashes, host downtime,
or a blocked event loop can miss or delay the event; missed events while stopped are not replayed.
`MinProcesses` preserves idle workers; it is not a durable scheduler or an execution guarantee.
After a server restart, verify that a worker has started again. Work requiring guaranteed recovery
needs durable scheduling, persisted run state, and coordination across workers.

## Related documentation

- [Data Mover configuration](configuration.md)
- [Authentication modes](auth-modes.md)
- [Pipeline runtime runbook](runbooks/pipeline-worker.md)
- [Security policy and production gate](../SECURITY.md)
- [Posit Connect FastAPI documentation](https://docs.posit.co/connect/user/fastapi/)
- [Posit Connect command-line publishing](https://docs.posit.co/connect/user/publishing-cli/)
