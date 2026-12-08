# Deploy Data Mover on Posit

- **Workbench** runs Data Mover inside your current session and stops when the session ends.
  [Open the Workbench steps](#workbench).
- Choose **Connect** for the persistent PostgreSQL-backed application. Shared content runs
  independently of your Workbench session. [Open the Connect steps](#connect).
- **Updating existing Connect content?** Go to [Redeploy on Connect](#redeployment-preserve-existing-secrets).

## Before you start

Have a PostgreSQL `DATABASE_URL` that the deployment and the migration terminal can reach. Use a
direct connection or a session pool so the app can receive PostgreSQL queue notifications. Have
Python 3.11 and Node.js 24 on the machine building the app, plus the approved email domains and
provider hosts for your deployment. Connect also needs publish access, a Python 3.11 runtime, and
an approved SMTP relay. Review the [production security gate](../SECURITY.md#production-security-gate)
and [authentication modes](auth-modes.md) before publishing shared content.

From the checkout, install the app, build the React assets, and prepare a private environment file.

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
npm ci
npm run build
test -f .env || cp .env.example .env
chmod 600 .env
```

Both paths use real providers. In `.env`, supply these common settings. Use [the configuration
reference](configuration.md) for the complete list and [the secret recipe](#generate-application-secrets)
if you need new keys.

| Settings | What to put in `.env` |
| --- | --- |
| Database | `DATABASE_URL='postgresql+psycopg://USER:URL_ENCODED_PASSWORD@HOST:5432/DBNAME'` |
| Secrets | Separate values for `JWT_SECRET`, `SESSION_PEPPER`, and `CSRF_SECRET`. Set `API_TOKEN_ENCRYPTION_KEYS` and `API_TOKEN_ACTIVE_KEY_ID` together. Keep the same values across restarts. |
| Browser access | `COOKIE_SECURE=true`, `COOKIE_PATH=auto`, and your approved `ALLOWED_EMAIL_DOMAINS` |
| Transfers | `DATA_MOVER_MODE=real` and `PIPELINE_ALLOWED_HTTPS_HOSTS` with the approved provider hosts |

## Workbench

### 1. Configure the session

Open a Bash terminal inside the Workbench session. Complete [Before you start](#before-you-start)
in that terminal, then add the following settings to `.env`. Replace the spool path with an
absolute path to a private directory you control.

```dotenv
APP_ENV=development
AUTHENTICATION_MODE=local_password
EMAIL_BACKEND=console
PIPELINE_SPOOL_ROOT='/path/to/data-mover-spool'
```

The launcher discovers the HTTPS session URL and sets `PUBLIC_BASE_URL` for you. It uses port
8765 by default. Set `WORKBENCH_PORT` in `.env` if you need a different port. The console email
backend delivers messages to the session's app log. [Posit's Workbench proxy guide](https://docs.posit.co/ide/server-pro/user/vs-code/guide/proxying-web-servers.html#fastapi).

### 2. Prepare the database and start

Use the same spool path you set in `.env`.

```bash
mkdir -p /path/to/data-mover-spool
chmod 700 /path/to/data-mover-spool
bash scripts/run-workbench.sh migrate
```

When the migration output shows **Current** equal to **Head**, create the administrator and start
the app. Replace `admin@example.gov` with an address on your approved domain list.

```bash
bash scripts/run-workbench.sh admin --email admin@example.gov
bash scripts/run-workbench.sh web
```

Open the printed URL and sign in. For subsequent sessions, run only
`bash scripts/run-workbench.sh web` and use the new URL. Ending the Workbench session stops the app.

## Connect

Run these steps in Bash from the publishing checkout. Use a clean checkout with the built assets
from [Before you start](#before-you-start).

### 1. Configure Connect values

Complete the common settings in `.env`, then add these Connect settings.

| Settings | What to put in `.env` |
| --- | --- |
| App | `APP_ENV=production` and `PIPELINE_SPOOL_ROOT=deployment/spool` |
| Public URL | Set `PUBLIC_BASE_URL` to the external HTTPS content URL. If Connect has yet to assign it, use the HTTPS Connect server URL for the first publish and update it in step 4. |
| Sign-in | Choose `AUTHENTICATION_MODE`. For `local_password`, obtain approval and set `PASSWORD_ONLY_PRODUCTION_RISK_ACCEPTED=true`. For `trusted_header`, configure the approved identity proxy, its `TRUSTED_PROXY_IPS`, and `TRUSTED_IDENTITY_HEADER` if it differs from the default. [Authentication modes](auth-modes.md) |
| Email | Set `EMAIL_BACKEND=smtp`, `EMAIL_REDACT_SENT_BODIES=true`, `EMAIL_FROM`, `SMTP_HOST`, and `SMTP_PORT`. Add `SMTP_USERNAME` and `SMTP_PASSWORD` if required by the approved relay. Use a protected network path because the app's SMTP client does not negotiate TLS. |

Keep `.env` private. Quote values containing spaces or shell characters because the deployment
steps load it as Bash assignments.

### 2. Prepare the database

Load the private settings and apply migrations from the checkout you will publish.

```bash
set -a
. ./.env
set +a
mkdir -p deployment/spool
chmod 700 deployment/spool
touch deployment/spool/.keep
python -m app migrate && python -m app schema-status
```

When **Current** equals **Head**, create the first administrator using an approved email address.
The command prompts for a password in local-password mode.

```bash
python -m app create-admin --email admin@example.gov
```

### 3. Register the server and publish

In the same shell, install the publishing CLI. Register your Connect server once using a Connect
API key. Replace the example server URL and keep the server name consistent across commands.

```bash
python -m pip install rsconnect-python
(
  read -rsp 'Connect API key: ' CONNECT_API_KEY
  printf '\n'
  export CONNECT_API_KEY
  rsconnect add --server https://connect.example.gov/ --name my-connect
)
```

Run this command for the first deployment. Add the `-E` options for any other settings you use.
For trusted-header authentication, replace `-E PASSWORD_ONLY_PRODUCTION_RISK_ACCEPTED` with
`-E TRUSTED_PROXY_IPS` and add `-E TRUSTED_IDENTITY_HEADER` if you set a custom header.
For an authenticated SMTP relay, add `-E SMTP_USERNAME -E SMTP_PASSWORD`.

```bash
rsconnect deploy fastapi \
  --name my-connect --title "Data Mover" --entrypoint app.main:app --new \
  -E APP_ENV -E PUBLIC_BASE_URL -E DATABASE_URL \
  -E JWT_SECRET -E SESSION_PEPPER -E CSRF_SECRET \
  -E API_TOKEN_ENCRYPTION_KEYS -E API_TOKEN_ACTIVE_KEY_ID \
  -E AUTHENTICATION_MODE -E PASSWORD_ONLY_PRODUCTION_RISK_ACCEPTED \
  -E COOKIE_SECURE -E COOKIE_PATH -E ALLOWED_EMAIL_DOMAINS \
  -E EMAIL_BACKEND -E EMAIL_REDACT_SENT_BODIES -E EMAIL_FROM -E SMTP_HOST -E SMTP_PORT \
  -E DATA_MOVER_MODE -E PIPELINE_SPOOL_ROOT -E PIPELINE_ALLOWED_HTTPS_HOSTS \
  --exclude '.env' --exclude '.env.*' --exclude '.dev-*' --exclude '.venv' --exclude 'node_modules' \
  --exclude '**/__pycache__/*' --exclude '**/*.db' --exclude '**/*.sqlite3' \
  --exclude 'tests' --exclude 'demo-app' --exclude 'deployment/spool/**' \
  ./ deployment/spool/.keep
```

Connect installs the runtime dependencies from `requirements.txt` and serves the built React
assets. The extra `.keep` file adds the empty spool directory to the bundle. The `-E NAME` options
send settings from the shell to Connect's content environment. Add `--no-verify` only if the
publishing host cannot reach the content URL, then verify from a browser with access.
[Posit's FastAPI publishing guide](https://docs.posit.co/connect/user/fastapi/) ·
[Posit's CLI environment settings](https://docs.posit.co/connect/user/publishing-cli/#environment-variables).

### 4. Set access and verify

1. In Connect, restrict access to the intended users or groups and confirm the Python 3.11 runtime.
2. Set `PUBLIC_BASE_URL` in the content environment to the exact external content URL. Restart
   after changing settings. Use the same URL in your private maintenance configuration.
3. Open the content URL and sign in. Append `/health` and `/ready` to the content URL to confirm
   they return `{"status":"ok"}` and `{"status":"ready"}`.
4. Test an approved connection in **Connections**. An administrator can select **Start readiness
   suite** in **Diagnostics** and review the saved results. Review the Databricks cost notice
   before starting the suite. Run a test transfer only with an approved source and destination.

<a id="redeployment-preserve-existing-secrets"></a>

### Redeploy on Connect

1. Build the new checkout with `npm ci && npm run build` and prepare `deployment/spool/.keep`
   as in step 2. Copy the existing content GUID from Connect's **Info** tab.
2. For a schema change, schedule a maintenance window, pause submissions, wait for active work to
   finish, and take a recoverable database backup. Use the deployed database settings to run
   `python -m app migrate` from the new checkout. Before every publish, confirm that
   `python -m app schema-status` reports **Current** equal to **Head** using the deployment's
   database settings.
   [Migration guide](../migrations/README.md) · [Pause and resume procedure](#switch-the-frontend).
3. Publish to the existing GUID. This command preserves the content's saved settings and secrets.

```bash
rsconnect deploy fastapi \
  --name my-connect --app-id YOUR_EXISTING_CONTENT_GUID --entrypoint app.main:app \
  --exclude '.env' --exclude '.env.*' --exclude '.dev-*' --exclude '.venv' --exclude 'node_modules' \
  --exclude '**/__pycache__/*' --exclude '**/*.db' --exclude '**/*.sqlite3' \
  --exclude 'tests' --exclude 'demo-app' --exclude 'deployment/spool/**' \
  ./ deployment/spool/.keep
```

Repeat [the verification in step 4](#4-set-access-and-verify), then resume submissions if paused.
To change configuration, edit the content environment in Connect and restart it. If you pass a
replacement with `-E`, Connect applies it before uploading the bundle, even if the publish fails.
[Posit's CLI environment settings](https://docs.posit.co/connect/user/publishing-cli/#environment-variables).

## Operator reference

### Generate application secrets

For a new deployment, generate values in a private terminal and save them in the approved secret
store or the private `.env` file. Keep existing values when redeploying.

```bash
python - <<'SECRETS'
import base64
import json
import secrets

for setting in ("JWT_SECRET", "SESSION_PEPPER", "CSRF_SECRET"):
    print(f"{setting}={secrets.token_urlsafe(48)}")
key = base64.b64encode(secrets.token_bytes(32)).decode()
print("API_TOKEN_ENCRYPTION_KEYS='" + json.dumps({"production-v1": key}) + "'")
print("API_TOKEN_ACTIVE_KEY_ID=production-v1")
SECRETS
```

### Switch the frontend

Use this procedure when a rollout needs the transfer queue drained. Run the commands with the
deployed database settings.

```bash
python -m app submissions pause
python -m app submissions status
```

Wait for zero queued or active transfers and zero active diagnostic suites. Review outstanding
reconciliation and cleanup holds. Publish the new bundle, confirm readiness, sign in through the
mounted URL, reopen existing runs and suites, and sign out. If rollback is needed, use the previous
verified package and follow the [database rollback guidance](../migrations/README.md).
When the deployment is ready, resume new work.

```bash
python -m app submissions resume
```

### Runtime and provider settings

- PostgreSQL queue notifications require a direct or session-pooled connection and one extra
  persistent database connection per app process. If notifications are unavailable, the app falls
  back to `PIPELINE_BACKGROUND_POLL_SECONDS` (default 60). Review an older `=2` override during rollout.
  [Database audit volume runbook](runbooks/pipeline-worker.md#database-audit-volume).
- MSS, MCS-COP, and PostgreSQL can each be used as a source or destination. CSV is source-only.
  PostgreSQL, MSS, and MCS-COP writes default to enabled. Set the corresponding writer override
  to false if your deployment allows reads only. Databricks appears by default, with separate
  gates for live transfers and writes.
  [Provider and writer configuration](configuration.md) · [Databricks operator guide](providers/databricks.md).
- No separate worker, email service, janitor, cookie proxy, or Nginx rule is required. The FastAPI
  app handles email, transfers, recovery, and retention.
- For licensed release checks, use `make connect-smoke` and `make workbench-test`.
  [Deployment smoke tests](../docker/README.md).

### Configure approved live diagnostics on Connect

Readiness works with the administrator's saved connections. Scratch transfers additionally require
operator approval for dedicated test targets. Configure the approval before restarting Connect,
then follow the relevant procedure.

- [CSV to PostgreSQL smoke test](stories/live-deployment-diagnostics-postgresql-smoke-transfer.md)
  and [scratch configuration](configuration.md#configure-the-postgresql-smoke-transfer). Verify
  all six rows, typed readback, and cleanup.
- [Route and write mode matrix](stories/live-deployment-diagnostics-route-and-write-mode-coverage.md)
  and [matrix configuration](configuration.md#configure-route-and-write-mode-diagnostics).
  Start with CSV fan-out or a small subset and record which cases passed readback and cleanup.

Record live acceptance in the deployed environment with sanitized suite and transfer references.
Keep provider credentials out of the approval JSON and support reports.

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
- [Troubleshooting](troubleshooting.md)
- [Pipeline runtime runbook](runbooks/pipeline-worker.md)
- [Security policy and production gate](../SECURITY.md#production-security-gate)
