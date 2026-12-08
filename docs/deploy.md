# Deploy Data Mover on Posit

- **Workbench** runs Data Mover inside your current session and stops when the session ends.
  [Open the Workbench steps](#workbench).
- Choose **Connect** for the persistent PostgreSQL-backed application. Shared content runs
  independently of your Workbench session. [Open the Connect steps](#connect).
- **Updating existing Connect content?** Go to [Redeploy on Connect](#redeployment-preserve-existing-secrets).

## Before you start

Have a PostgreSQL `DATABASE_URL` that the deployment and the migration terminal can reach. Use a
direct connection or a session pool so the app can receive PostgreSQL queue notifications. Have
Python 3.11, plus the approved email domains and provider hosts for your deployment.
Workbench uses Node.js 24 to build the desktop interface. Connect needs publish access, a
Python 3.11 runtime, and an approved SMTP relay. Review the [production security gate](../SECURITY.md#production-security-gate)
and [authentication modes](auth-modes.md) before publishing shared content.

From the checkout, install the app and prepare a private environment file.

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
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

In Workbench, choose **New Session → VS Code → Launch**. Open the session from the dashboard if
it does not open automatically. In VS Code, open a Bash terminal with the Workbench extension
enabled. Complete [Before you start](#before-you-start) in that terminal, then add the following
settings to `.env`. Replace the spool path with an absolute path to a private directory you control.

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

Build the React interface and create the spool directory you configured in `.env`.

```bash
npm ci && npm run build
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

Run these steps in Bash from the checkout of the commit you want to publish. The Connect bundle
uses the React assets included in that commit. Complete [Before you start](#before-you-start) first.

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

Follow [Prepare and inspect a Connect bundle](#prepare-and-inspect-a-connect-bundle) in the same
shell. Then publish the reviewed manifest. Add the `-E` options for any other settings you use.
For trusted-header authentication, replace `-E PASSWORD_ONLY_PRODUCTION_RISK_ACCEPTED` with
`-E TRUSTED_PROXY_IPS` and add `-E TRUSTED_IDENTITY_HEADER` if you set a custom header.
For an authenticated SMTP relay, add `-E SMTP_USERNAME -E SMTP_PASSWORD`.

```bash
rsconnect deploy manifest \
  --name my-connect --title "Data Mover" --new --no-verify \
  -E APP_ENV -E PUBLIC_BASE_URL -E DATABASE_URL \
  -E JWT_SECRET -E SESSION_PEPPER -E CSRF_SECRET \
  -E API_TOKEN_ENCRYPTION_KEYS -E API_TOKEN_ACTIVE_KEY_ID \
  -E AUTHENTICATION_MODE -E PASSWORD_ONLY_PRODUCTION_RISK_ACCEPTED \
  -E COOKIE_SECURE -E COOKIE_PATH -E ALLOWED_EMAIL_DOMAINS \
  -E EMAIL_BACKEND -E EMAIL_REDACT_SENT_BODIES -E EMAIL_FROM -E SMTP_HOST -E SMTP_PORT \
  -E DATA_MOVER_MODE -E PIPELINE_SPOOL_ROOT -E PIPELINE_ALLOWED_HTTPS_HOSTS \
  "$bundle_dir/manifest.json"
```

Connect installs dependencies from `requirements.txt` and serves the bundled React assets.
The `-E NAME` options send settings from the shell to Connect's content environment.
The command activates the bundle. Verify the mounted app in step 4 before granting users access.
This also works when Connect's draft URL fails the CLI startup check.
[Posit's FastAPI publishing guide](https://docs.posit.co/connect/user/fastapi/) ·
[Posit's CLI environment settings](https://docs.posit.co/connect/user/publishing-cli/#environment-variables).

### 4. Set access and verify

1. In Connect, confirm the Python 3.11 runtime. Set `PUBLIC_BASE_URL` in the content environment to
   the exact external content URL, then restart. Use the same URL in your private maintenance
   configuration.
2. Open the content URL in a fresh browser session and sign in. Append `/health` and `/ready`
   to the content URL to confirm they return `{"status":"ok"}` and `{"status":"ready"}`.
3. Test an approved connection in **Connections**. An administrator can select **Start readiness
   suite** in **Diagnostics** and review the saved results. Review the Databricks cost notice
   before starting the suite. Run a test transfer only with an approved source and destination.
4. Set access to the intended users or groups.

<a id="redeployment-preserve-existing-secrets"></a>

### Redeploy on Connect

1. [Prepare a maintenance checkout](#prepare-a-maintenance-checkout) of the new commit. Then
   [prepare and inspect the bundle](#prepare-and-inspect-a-connect-bundle). Copy the existing
   content GUID from Connect's content information. In **Settings → Source → Active Bundle**,
   note the ID of the last verified bundle for rollback.
2. For a schema change, follow [Run a schema-changing update](#update-a-running-deployment).
   Before every publish, verify with the deployed database settings that
   `python -m app schema-status` reports **Current** equal to **Head**.
   On a Connect server without draft support, [limit access](#limit-access-during-maintenance)
   and [drain work](#pause-submissions-and-drain-work) before publishing.
3. If you locked the content, unlock it immediately before publishing. Publish the reviewed
   manifest to the existing GUID to preserve the content's settings and secrets.

```bash
rsconnect deploy manifest \
  --name my-connect --guid YOUR_EXISTING_CONTENT_GUID \
  "$bundle_dir/manifest.json"
```

The CLI checks that the app starts. On Connect servers that support draft verification, the CLI
runs that check before activation. If the draft URL is known to fail for your deployment, use
[manual verification](#redeploy-with-manual-verification). Investigate any actual startup error
in the content logs before proceeding.

If publishing or CLI verification fails after migration and you abandon the update, keep viewer
access restricted and [roll back](#roll-back-a-connect-redeploy). This applies even if the previous
bundle is still active, because it expects the previous database schema.

[Verify the active bundle](#verify-the-active-bundle) before ending maintenance. After the checks
pass, restart any stopped app processes with the matching release. [Resume submissions](#resume-submissions)
if you paused them and restore the sharing settings if you changed them. If an activated bundle
fails the checks, [roll back](#roll-back-a-connect-redeploy).

To change configuration, edit the content environment in Connect and restart it. If you pass a
replacement with `-E`, Connect applies it before uploading the bundle, even if the publish fails.
[Posit's CLI environment settings](https://docs.posit.co/connect/user/publishing-cli/#environment-variables).

#### Verify the active bundle

In a fresh browser session, open the mounted content URL and sign in to Data Mover. Confirm
`/health` returns `{"status":"ok"}` and `/ready` returns `{"status":"ready"}`. Reopen an existing
run and use **Test connection** on an approved saved connection.

#### Limit access during maintenance

In the content's **Settings → Access**, record the current sharing setting and user and group
grants, including reviewer and collaborator roles. Select **Specific users or groups** and keep
access only for the operators doing the update. From a separate browser session signed in as a
regular viewer, confirm the mounted URL denies access. If the content was public, also check as
a signed-out visitor. Continue after confirming that viewer access is blocked. Keep these
restrictions in place through verification or rollback.
[Posit Connect sharing settings](https://docs.posit.co/connect/user/content-settings/#sharing-settings).

#### Redeploy with manual verification

Use this path when your Connect server's draft URL is known to fail the CLI probe for a working app.

1. Schedule a maintenance window. [Limit access](#limit-access-during-maintenance) and
   [pause submissions and drain work](#pause-submissions-and-drain-work) if you have not already
   done so. Keep the previous verified bundle available in Connect.
2. If the content is locked, unlock it just before publishing with the operator-only sharing
   settings still in place. Publish the reviewed manifest to the existing GUID and activate it
   for browser verification.

   ```bash
   rsconnect deploy manifest \
     --name my-connect --guid YOUR_EXISTING_CONTENT_GUID --no-verify \
     "$bundle_dir/manifest.json"
   ```

3. [Verify the active bundle](#verify-the-active-bundle). If the checks pass, restart any other
   app processes with the matching release, [resume submissions](#resume-submissions), and
   restore the recorded sharing settings. If a check fails or you abandon the update after a
   publish failure, keep viewer access restricted and [roll back](#roll-back-a-connect-redeploy).

#### Roll back a Connect redeploy

1. [Limit access](#limit-access-during-maintenance) if viewers still have access. If submissions
   are open, pause them with `python -m app submissions pause` from a
   [maintenance checkout](#prepare-a-maintenance-checkout) of the release that matches the
   deployed database schema.
2. If the schema changed, lock the content, stop other app processes sharing the database,
   and [restore the pre-update backup](../migrations/README.md#restore-a-postgresql-backup).
   Point the [maintenance checkout](#prepare-a-maintenance-checkout) of the previous release at
   the restored database. Confirm `python -m app schema-status` reports **Current** equal to **Head**.
3. Restore any content environment settings changed during the update. If the restored database
   has a new name or endpoint, set Connect's `DATABASE_URL` to the restored database. With viewer
   access still restricted, unlock the content if needed. In **Settings → Source → Active Bundle**,
   check the active bundle ID. If it differs from the last verified bundle, choose **View all
   bundles**, select the last verified bundle, and choose **Activate**.
   [Posit Connect bundle activation](https://docs.posit.co/connect/user/content-bundles/#changing-an-active-bundle).
4. [Verify the restored bundle](#verify-the-active-bundle) at the mounted URL. Once it passes,
   restart any other app processes with the restored release and database settings. From the
   maintenance checkout of the restored release, [resume submissions](#resume-submissions), then
   restore the recorded sharing settings.

## Operator reference

### Prepare a maintenance checkout

In each checkout you use for database or queue commands, activate its Python environment and
put the deployed settings in a private `.env`. Use a database URL that reaches the deployed
database from the maintenance host. Set `PIPELINE_SPOOL_ROOT` to a private writable path on that
host, such as `deployment/spool`. Load the settings and create the directory before running
the CLI.

```bash
set -a
. ./.env
set +a
mkdir -p "$PIPELINE_SPOOL_ROOT"
chmod 700 "$PIPELINE_SPOOL_ROOT"
```

### Prepare and inspect a Connect bundle

Run from the repository root in the active Python environment with `rsconnect-python` installed.
Stage the runtime files from the commit in a fresh directory. The staged `.keep` creates the spool
directory when Connect installs the bundle.

```bash
bundle_dir="$(mktemp -d)" &&
(
  set -e -o pipefail
  git archive HEAD app migrations alembic.ini requirements.txt | tar -xf - -C "$bundle_dir"
  mkdir -p "$bundle_dir/deployment/spool"
  touch "$bundle_dir/deployment/spool/.keep"
)
```

If the deployment uses a bundle-relative CA path, copy only its approved public CA certificates
to that path in the staging directory. Supply secrets through Connect's content environment.

```bash
(
  cd "$bundle_dir" &&
    rsconnect write-manifest fastapi --entrypoint app.main:app \
      --python "$(command -v python)" ./ deployment/spool/.keep
) &&
python -c 'import json, sys; print(*sorted(json.load(open(sys.argv[1]))["files"]), sep="\n")' \
  "$bundle_dir/manifest.json"
```

Review the printed file list before publishing. It should contain the application, migrations,
dependencies, React assets, spool placeholder, and any approved public CA files you added.
The publish command uploads this manifest and its listed files.
[Posit Connect manifests](https://docs.posit.co/connect/user/manifest/).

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

<a id="update-a-running-deployment"></a>

### Run a schema-changing update

1. Schedule a maintenance window. [Limit access](#limit-access-during-maintenance) and
   [pause submissions and drain work](#pause-submissions-and-drain-work).
2. In Connect, lock the content from **General → Danger Zone**. Confirm its processes have
   stopped. Stop any other Data Mover processes that share the database, including Workbench
   sessions. Keep them stopped through migration.
   [Posit Connect content locking](https://docs.posit.co/connect/user/content-settings/#locking-content).
3. [Back up the PostgreSQL database](../migrations/README.md#back-up-postgresql). From the new
   checkout, run `python -m app migrate && python -m app schema-status` with the deployed database
   settings. Confirm **Current** equals **Head** before unlocking anything.
4. Return to [Redeploy on Connect](#redeployment-preserve-existing-secrets) with the content
   locked and viewer access restricted. Keep the maintenance window open through verification.

#### Pause submissions and drain work

Run these commands from a [prepared maintenance checkout](#prepare-a-maintenance-checkout)
of the current release.

```bash
python -m app submissions pause
python -m app submissions status
```

Wait for zero queued or active transfers and zero active diagnostic suites. Review any
reconciliation and cleanup holds before switching bundles.

#### Resume submissions

When verification passes, run this from the [maintenance checkout](#prepare-a-maintenance-checkout)
of the verified active release, using the settings for the database it serves.

```bash
python -m app submissions resume
```

### Runtime and provider settings

- PostgreSQL queue notifications require a direct or session-pooled connection and one extra
  persistent database connection per app process. If notifications are unavailable, the app falls
  back to `PIPELINE_BACKGROUND_POLL_SECONDS` (default 60).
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

- [CSV to PostgreSQL smoke test](runbooks/diagnostics.md#verify-the-csv-to-postgresql-smoke-transfer)
  and [scratch configuration](configuration.md#configure-the-postgresql-smoke-transfer). Verify
  all six rows, typed readback, and cleanup.
- [Route and write mode matrix](runbooks/diagnostics.md#verify-routes-and-write-policies)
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
