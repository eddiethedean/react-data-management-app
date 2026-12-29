# Deploy Data Mover on Posit

| Goal | Where to start |
| --- | --- |
| Run in a private **Workbench** session | [Shared setup](#before-you-start) → [Workbench](#workbench) |
| Publish to **Connect** for a team with persistent PostgreSQL storage | [Shared setup](#before-you-start) → [Connect](#connect) |
| Update existing Connect content | [Redeploy on Connect](#redeployment-preserve-existing-secrets) with the existing keys and content GUID |

## Before you start

For a **new deployment**, open Bash at the repository root (the directory containing
`app/` and `scripts/`). On Workbench, use the terminal **inside** your VS Code session.
Both paths use real providers. Keep test and production databases and checkouts separate.

- Use Python 3.11 and a PostgreSQL `DATABASE_URL` starting with `postgresql+psycopg://`.
  The terminal and app must both reach the database. Migrations need permission to create
  and alter tables. Use a direct or session-pooled connection for queue notifications.
- **Workbench** needs HTTPS, the Workbench extension and `rserver-url`.
- **Connect** needs Git, a publisher account with an API key, an approved SMTP relay and a
  Python 3.11 runtime that can install the packages in [requirements.txt](../requirements.txt).
  Review the [production security gate](../SECURITY.md#production-security-gate).

Install the app. Both paths use the React files included in the checkout. You can skip Node.js
and the frontend build unless you change the interface.

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
```

### Generate application secrets

Run this **once** in a fresh checkout. It creates a private `.env` without displaying the keys
or overwriting an existing file. If you already have deployment secrets, put those five settings
in your private `.env` and skip this command. Back up the keys in your approved secret store so
saved connections stay readable.

```bash
python - <<'SECRETS'
import base64
import json
import os
import secrets

os.umask(0o077)
with open(".env", "x") as env:
    for name in ("JWT_SECRET", "SESSION_PEPPER", "CSRF_SECRET"):
        print(f"{name}={secrets.token_urlsafe(48)}", file=env)
    key = base64.b64encode(secrets.token_bytes(32)).decode()
    print("API_TOKEN_ENCRYPTION_KEYS='" + json.dumps({"production-v1": key}) + "'", file=env)
    print("API_TOKEN_ACTIVE_KEY_ID=production-v1", file=env)
SECRETS
```

### Add the shared settings

Edit `.env` in the repository root. Add these lines, replacing the database details, email
domains and approved HTTPS hostnames. Percent-encode special characters in the database
password. Use comma-separated names without schemes or paths for the host list.

```dotenv
DATABASE_URL='postgresql+psycopg://USER:URL_ENCODED_PASSWORD@HOST:5432/DBNAME'
ALLOWED_EMAIL_DOMAINS='example.gov'
COOKIE_SECURE=true
COOKIE_PATH=auto
DATA_MOVER_MODE=real
PIPELINE_ALLOWED_HTTPS_HOSTS='mss.example.gov,mcscop.example.gov'
PIPELINE_SPOOL_ROOT=deployment/spool
```

Both paths load `.env` as Bash assignments. Use a trusted file, keep one line per setting,
and single-quote values containing spaces or shell characters. Never commit or upload `.env`.
See the [configuration reference](configuration.md) for optional settings.

Protect the settings file and create the directory for temporary transfers.

```bash
chmod 600 .env
mkdir -p deployment/spool
chmod 700 deployment/spool
```

### Custom CA certificates (optional)

If your deployment uses a custom certificate authority (CA), put each approved public CA
bundle in the checkout **before running migrations**. Add only the settings you need to
`.env`. The app checks that each configured file exists when it loads the settings.

| Service | Example setting and file path relative to the repository root |
| --- | --- |
| HTTPS providers | `PIPELINE_CA_BUNDLE='deployment/pipeline-ca.pem'` |
| Directory lookup | `DIRECTORY_LOOKUP_CA_BUNDLE='deployment/directory-ca.pem'` |

Use the same relative paths in each maintenance checkout and in the Connect bundle.
Keep private keys out of the bundle.

Continue with [Workbench](#workbench) or skip to [Connect](#connect).

## Workbench

### 1. Configure the session

In **Workbench → New Session → VS Code**, open a Bash terminal and complete
[Before you start](#before-you-start) if needed. Add these lines to `.env` for a private session.

```dotenv
APP_ENV=development
AUTHENTICATION_MODE=local_password
EMAIL_BACKEND=console
```

Email links appear in the terminal. Keep the log private. The launcher uses `rserver-url` to set
`PUBLIC_BASE_URL` for the current session. Leave it unset in `.env`. If port 8765 is busy, add
`WORKBENCH_PORT=8766` to `.env` and restart the launcher.
[Workbench proxy guide](https://docs.posit.co/ide/server-pro/user/vs-code/guide/proxying-web-servers.html#fastapi).

### 2. Prepare the database and start

Run the migration and schema check together.

```bash
bash scripts/run-workbench.sh migrate
```

When **Current** and **Head** match, create the first administrator. Replace
`admin@example.gov` with an address in `ALLOWED_EMAIL_DOMAINS` and enter a password twice.

```bash
bash scripts/run-workbench.sh admin --email admin@example.gov
```

Start the app and leave the terminal running.

```bash
bash scripts/run-workbench.sh web
```

Open the printed HTTPS link and sign in. Replace the final `/login` with `/ready` to check
for `{"status":"ready"}`. Stop with **Ctrl+C** or end the session.

**Returning to the same release?** From the same checkout in your new session, run only the
`web` command and use the new URL. Repeating `admin` resets that user's password and sessions.

## Connect

These steps create **new content**. For existing content, use [Redeploy on Connect](#redeployment-preserve-existing-secrets).
Complete [Before you start](#before-you-start) and stay in the same Bash terminal through
publication. Use a clean checkout of the commit to publish. The bundle comes from Git `HEAD`,
so uncommitted changes will be omitted.

### 1. Configure Connect values

Add these lines to `.env`. Replace the URL, sender and relay details. Use the external HTTPS
content URL if known. Otherwise use the Connect server URL temporarily and update it in step 4.

```dotenv
APP_ENV=production
PUBLIC_BASE_URL='https://connect.example.gov'
TRUSTED_PROXY_IPS='192.0.2.10'
EMAIL_BACKEND=smtp
EMAIL_REDACT_SENT_BODIES=true
EMAIL_FROM='Data Mover <no-reply@example.gov>'
SMTP_HOST='smtp.example.gov'
SMTP_PORT=25
```

For **both sign-in methods**, replace `192.0.2.10` with the comma-separated IP addresses of
the trusted proxies that connect directly to the app. Confirm with your Connect administrator
that they overwrite client-supplied forwarding headers and block direct access to the app.
Data Mover uses the forwarded client IP for rate limits and audit records only when it trusts
the immediate proxy.

Use the port approved for your relay. The app does not negotiate TLS, so the relay must accept
SMTP over a protected network path. If it requires credentials, set `SMTP_USERNAME` and
`SMTP_PASSWORD` and include both in the publish command.

Add **one** [sign-in method](auth-modes.md) to `.env`.

**Local passwords** require explicit approval for password-only access.

```dotenv
AUTHENTICATION_MODE=local_password
PASSWORD_ONLY_PRODUCTION_RISK_ACCEPTED=true
```

**Trusted header** requires an [approved identity proxy](auth-modes.md#trusted_header-deployment-controls).
Use the lowercase header name that carries the authenticated user's email.

```dotenv
AUTHENTICATION_MODE=trusted_header
TRUSTED_IDENTITY_HEADER=x-access-registry-user
```

### 2. Prepare the database and bundle

Export the settings for the app and the publishing CLI. Repeat this block if you edit `.env`.

```bash
set -a
source ./.env
set +a
```

Confirm you are targeting the new database, then apply the migrations.

```bash
python -m app migrate && python -m app schema-status
```

When **Current** and **Head** match, replace the example address with an approved administrator
email. Local sign-in prompts for a password. For trusted-header sign-in, use the email the proxy sends.

```bash
python -m app create-admin --email admin@example.gov
```

#### Prepare and inspect a Connect bundle

From the repository root with the Python 3.11 environment active, install the publishing
CLI and stage the committed runtime files. The placeholder creates the spool directory
on Connect without uploading local transfer data.

```bash
python -m pip install --upgrade rsconnect-python
bundle_dir="$(mktemp -d)" &&
(
  set -e -o pipefail
  git archive HEAD app migrations alembic.ini requirements.txt | tar -xf - -C "$bundle_dir"
  mkdir -p "$bundle_dir/deployment/spool"
  touch "$bundle_dir/deployment/spool/.keep"
)
```

If you configured [custom CA certificates](#custom-ca-certificates-optional), copy each public
CA file to the same relative path under `$bundle_dir` now. For example, run
`cp deployment/pipeline-ca.pem "$bundle_dir/deployment/"` for the provider CA above.
Then generate the [Connect manifest](https://docs.posit.co/connect/user/manifest/).

```bash
(
  cd "$bundle_dir" &&
    rsconnect write-manifest fastapi --entrypoint app.main:app \
      --python "$(command -v python)" ./ deployment/spool/.keep
) &&
python -c 'import json, sys; print(*sorted(json.load(open(sys.argv[1]))["files"]), sep="\n")' \
  "$bundle_dir/manifest.json"
```

Review the printed file list before publishing. Expect `app/` (including `app/static/react/`),
`migrations/`, `alembic.ini`, `requirements.txt`, `deployment/spool/.keep` and any approved public CA
files. Stop if files are missing or you see secrets, databases or transfer data.

### 3. Register the server and publish

Register the server once per publishing account on this machine. Replace the example server
URL and paste your Connect API key at the hidden prompt. Skip this block if `my-connect`
already points to the intended server.

```bash
(
  read -rsp 'Connect API key: ' CONNECT_API_KEY
  printf '\n'
  export CONNECT_API_KEY
  rsconnect add --server https://connect.example.gov/ --name my-connect
)
```

The command selects the sign-in setting from `AUTHENTICATION_MODE`. Each `-E NAME` reads one
exported setting. Add any optional settings you configured before running it.

- **Custom CA files** — add `-E PIPELINE_CA_BUNDLE` or `-E DIRECTORY_LOOKUP_CA_BUNDLE` for
  each file you included.
- **Authenticated relay** — add `-E SMTP_USERNAME -E SMTP_PASSWORD`.
- **Other overrides** — add `-E NAME` for each, including writer restrictions.

```bash
if [[ "$AUTHENTICATION_MODE" == trusted_header ]]; then
  auth_setting=TRUSTED_IDENTITY_HEADER
else
  auth_setting=PASSWORD_ONLY_PRODUCTION_RISK_ACCEPTED
fi

rsconnect deploy manifest \
  --name my-connect --title "Data Mover" --new --no-verify \
  -E APP_ENV -E PUBLIC_BASE_URL -E DATABASE_URL \
  -E JWT_SECRET -E SESSION_PEPPER -E CSRF_SECRET \
  -E API_TOKEN_ENCRYPTION_KEYS -E API_TOKEN_ACTIVE_KEY_ID \
  -E AUTHENTICATION_MODE -E TRUSTED_PROXY_IPS -E "$auth_setting" \
  -E COOKIE_SECURE -E COOKIE_PATH -E ALLOWED_EMAIL_DOMAINS \
  -E EMAIL_BACKEND -E EMAIL_REDACT_SENT_BODIES -E EMAIL_FROM -E SMTP_HOST -E SMTP_PORT \
  -E DATA_MOVER_MODE -E PIPELINE_SPOOL_ROOT -E PIPELINE_ALLOWED_HTTPS_HOSTS \
  "$bundle_dir/manifest.json"
```

`--new` creates a separate content item each time. If the command fails, check Connect for an
existing item before retrying. `--no-verify` activates the bundle without the CLI startup check.
Keep access restricted until you complete step 4.
[Posit CLI options](https://docs.posit.co/rsconnect-python/commands/deploy/) ·
[Environment settings](https://docs.posit.co/connect/user/publishing-cli/#environment-variables).

### 4. Set access and verify

1. Open the content directly in a new tab. Copy its HTTPS base URL including the content path,
   for example `https://connect.example.gov/content/CONTENT_GUID/`. Exclude the dashboard,
   `/login`, query string and fragment. Set `PUBLIC_BASE_URL` to that base in
   [**Settings → Runtime → Environment variables**](https://docs.posit.co/connect/user/content-settings/#setting-environment-variables)
   and in your private `.env`. Save and restart the content.
2. In a fresh browser session, sign in as the administrator. Append `health` and `ready` to the
   base URL ending in `/`. Expect `{"status":"ok"}` and `{"status":"ready"}` respectively.
   If either fails, check the [content logs and startup settings](troubleshooting.md#startup-and-deployment).
3. Test an approved connection in **Connections**. For optional live checks, review the
   [diagnostic requirements](#configure-approved-live-diagnostics-on-connect) and any compute costs first.
4. Grant access to the intended users or groups in **Settings → Access**. Record the content
   GUID for future updates.

<a id="redeployment-preserve-existing-secrets"></a>

### Redeploy on Connect

Redeploying preserves the saved environment. If an existing deployment lacks
`TRUSTED_PROXY_IPS`, [confirm the immediate proxy addresses](#1-configure-connect-values)
and set them in **Settings → Runtime → Environment variables** and your maintenance `.env`.
Updating the local file alone leaves the Connect settings unchanged.

1. Copy the existing content GUID from Connect. In **Settings → Source → Active Bundle**,
   note the last verified bundle ID for rollback. Use the registered server name in place of
   `my-connect` and replace `YOUR_EXISTING_CONTENT_GUID` below.
2. [Prepare a maintenance checkout](#prepare-a-maintenance-checkout) of the new commit and
   [prepare and inspect the bundle](#prepare-and-inspect-a-connect-bundle). Stay in that shell
   so `$bundle_dir` remains available. Skip the first-publish command.
3. Run `python -m app schema-status` against the deployed database. If **Current** is behind
   **Head**, follow [Run a schema-changing update](#update-a-running-deployment).
   Publish only when the revisions match.
   On a Connect server without draft support, [limit access](#limit-access-during-maintenance)
   and [drain work](#pause-submissions-and-drain-work) before publishing.
4. If you locked the content, unlock it immediately before publishing. Publish the reviewed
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

In each maintenance checkout, [install the app](#before-you-start) and activate its Python
environment. Put the existing deployment settings in a private `.env`. Check that `DATABASE_URL`
reaches the deployed database from this host and `PIPELINE_SPOOL_ROOT` names a private writable
directory here, such as `deployment/spool`. Install any [custom CA certificates](#custom-ca-certificates-optional)
in this checkout and load the settings before running the CLI.

```bash
set -a
. ./.env
set +a
mkdir -p "$PIPELINE_SPOOL_ROOT"
chmod 700 "$PIPELINE_SPOOL_ROOT"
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
