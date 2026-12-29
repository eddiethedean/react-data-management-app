# Troubleshooting

When the app shows a **Reference**, include it in your support request. For a transfer, also
include the run ID, stage, and recorded destination impact. Use your approved support channel
and keep credentials, reset links, raw records, and cookie values private.

## Startup and deployment

| Symptom | What to check |
| --- | --- |
| The database schema is behind | For existing Connect content, follow the [schema update procedure](deploy.md#update-a-running-deployment). In Workbench, stop the app and run `bash scripts/run-workbench.sh migrate`. For local development, run `python -m app migrate && python -m app schema-status`. Confirm **Current** equals **Head**. |
| The browser stays on **Loading Data Mover** | Enable JavaScript and reload. If it persists, build with `npm ci` and `npm run build`, and check that the deployed bundle contains `app/static/react/`. |
| Workbench cannot discover a URL | Run the [Workbench launcher](deploy.md#workbench) from the VS Code session's Bash terminal. Ask the Workbench administrator to check that the Workbench extension, `rserver-url`, and web-server proxying are available. |
| Workbench shows 404 or redirects to a different port | Run `bash scripts/run-workbench.sh web` from the active session and open the newly printed URL. Check that the chosen port is free and the process is still running. |
| The Connect app is unavailable | Open the content logs and check the first startup error. Confirm the Python runtime, database reachability, migrations, and the [Connect environment settings](deploy.md#connect). |
| `rsconnect` reports a missing environment variable | In the publishing shell, [export the settings](deploy.md#2-prepare-the-database-and-bundle) again. Match the `-E` options to your sign-in method and relay. |
| The Connect page redirects out of the app | Open the actual content URL and confirm `PUBLIC_BASE_URL` is set to that exact external URL. Keep `COOKIE_PATH=auto`, and check that the proxy preserves the content path. |
| `/health` works but `/ready` fails | The process is reachable. Check startup messages and the database connection using the deployed settings. |

## Login and account access

| Symptom | What to check |
| --- | --- |
| Sign-in is rejected | Ask an administrator to verify account approval and status. For password sign-in, request a reset if needed. |
| The app shows organization sign-in | Use the organization's approved entry point. If it fails, ask the proxy operator to check the identity header and trusted ingress. |
| The app returns to sign-in after a successful login | Open the HTTPS app URL. Check `COOKIE_SECURE=true`, `COOKIE_PATH=auto`, and the external base URL. In a fresh browser session, check that the proxy forwards all application cookies. |
| A sign-up or password form expires | Reload the form and try again. For an expired invitation, verification, or reset link, request a new link. |
| Email never arrives | Check the application's email logs and SMTP configuration. In a local app using the console backend, look for the link in the terminal. An operator can run `python -m app send-email` or `python -m app retry-email` after correcting delivery. |

See [Authentication modes](auth-modes.md) and the [diagnostic event dictionary](diagnostics-event-dictionary.md)
for deployment settings and safe log references.

## Connections and status

| Symptom | What to check |
| --- | --- |
| **Not configured** | Select **Set up connection** on the provider card and add the required fields. |
| A saved value appears blank | Open **Edit credentials** and enter only the fields to change. Blank saved fields preserve their values. |
| **Untested** | Complete missing setup, such as a default Foundry dataset RID, then save or select **Test connection**. |
| **Connected**, but a provider operation fails | Test the saved connection again. Check whether the credential can access the specific dataset, branch, table, or schema you picked. In the demo, connection checks exercise only the local emulator. |
| Databricks is missing or compute cannot start | Check the saved connection, compute state, and [Databricks operator gates](providers/databricks.md#operator-gates). Startup also needs the relevant permission and consent. |

## Pipelines and saved routes

| Symptom | What to check |
| --- | --- |
| A provider is missing from the picker | Check the provider card is **Connected**, that the provider supports the role, and that the destination writer is enabled. |
| **Save pipeline** is disabled | Complete both selections, review the source schema, clear blocking findings, and select any required destination key. |
| The CSV upload or scan fails | Check the UTF-8 file, size, header names, and consistent column count against the [CSV requirements](user-guide.md#upload-and-inspect-a-csv). |
| A run stays queued | Check `/ready`, lease and submission status, and the background runtime. Use a direct or session-pooled PostgreSQL connection for queue notifications. |
| A run stops after destination work starts | Review **Impact** and the persisted events. If the destination is uncertain, follow the [reconciliation procedure](runbooks/pipeline-worker.md#reconciliation-review) before submitting another write. |
| The demo lost a table after restart | Tables created during the demo live for the process lifetime. Re-create the demo table or choose an unchanged seeded object. |

## Diagnostics

For failed provider readiness, examine the suite in **Recent checks** and fix the failing provider
or deployment setting. For a blocked scratch preview, failed readback, or a resource hold, use the
[diagnostics runbook](runbooks/diagnostics.md). It covers approved scratch destinations, typed
fixtures, and verifying cleanup before another attempt.

## Reference-based support handoff

Use the visible **Reference** in **Audit log** or share it with your deployment operator.
Operators can look up `reference_id` in the app logs and match the operation, request, and run
facts with the [diagnostic event dictionary](diagnostics-event-dictionary.md).
