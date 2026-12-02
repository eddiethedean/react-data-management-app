# Troubleshooting

## Schema / startup

| Symptom | Likely cause | Fix |
|---------|--------------|-----|
| `Database schema is at …; expected …` | Migrations not applied | `python -m app migrate` then `schema-status` |
| `Already managed by Alembic` on adopt | DB already stamped | Use plain `migrate`, not `--adopt-existing` |
| Adopt fails on missing/mismatched tables | Not a compatible legacy schema | Restore backup; do not force-stamp |
| Production refuses to start | Gate failed (HTTP URL, SQLite, insecure cookies, etc.) | Read the validation error; align with [.env.example](../.env.example) and [SECURITY.md](../SECURITY.md#production-security-gate) |
| `Invalid ASGI root path … 'https://…'` on `serve` | Older builds rejected Workbench's full `UVICORN_ROOT_PATH` URL | Upgrade past the fix that extracts the path from that URL, or temporarily `unset UVICORN_ROOT_PATH` and rely on `rserver-url` |
| `FWB-0006 unexpected absolute Workbench request origin` and an encoded `GET https%3A//…` returns 400 | An older Hedron/Workbench adapter retained the mount from a full Workbench `UVICORN_ROOT_PATH` URL but expected the loopback origin | Upgrade the environment with `uv sync --locked --extra dev`, then restart `python -m app serve --reload`. The current `hedron-posit` launcher validates and exports the trusted Workbench runtime URL without weakening Hedron's same-origin check. For path-only runtimes, set `HEDRON_WORKBENCH_PUBLIC_BASE_URL='https://your-workbench-host'` before starting the app |
| Workbench URL returns JSON `{"detail":"Not Found"}` while the log shows `path=/s/…/p/…/ status=404` | [Hedron #748](https://github.com/eddiethedean/hedron/issues/748): an older reload path consumed `UVICORN_ROOT_PATH` before Hedron normalized the encoded target | Upgrade with `uv sync --locked --extra dev` and restart `python -m app serve --reload`. The current `hedron-posit` launcher validates the full URL, retains its origin and mount in Hedron configuration, and owns the Uvicorn handoff |
| `That email domain is not approved` on `create-admin` | Address not in `ALLOWED_EMAIL_DOMAINS` | Use an allowed domain (for example `admin@socom.mil`) or update `.env` |
| 404 on a rewritten `/proxy/8000/s/…/p/…/login` URL | An older app emitted a mounted absolute redirect and Workbench prefixed it again | Restart from the current revision (which emits relative redirects), then request a fresh link; do not hand-edit the old URL |
| `Could not proxy POST request to /proxy/8000/login: connect ECONNREFUSED` while `make demo` says port 8765 | Workbench discovery did not activate, so the absolute login action fell back to Workbench's port 8000 while the demo listened on 8765 | Pull the current launcher, restart `make demo`, and open the newly printed Workbench URL. The launcher checks both `PATH` and `/usr/lib/rstudio-server/bin/rserver-url`; do not reuse the old port-8000 URL |
| `HED-WB-0001` / `FWB-0001: Conflicting Workbench mount and origin` after `make demo` prints a Workbench URL | An inherited root or mount still contains an older Workbench port token | Pull the current launcher and restart `make demo`. A newly discovered URL now replaces stale `UVICORN_ROOT_PATH` and Hedron/FastAPI mount handoffs before the server starts |
| Login or Run transfer POST → 500 `near "RETURNING": syntax error` | An older SQLite runtime does not support `RETURNING` | Update to the current release, which uses SQLite-compatible upsert/update + select fallbacks for login and pipeline-run writes while PostgreSQL keeps `RETURNING`; restart `serve` |
| Workbench “page was not found” after `/proxy/8000/` → `/login` | Absolute `/login` escaped the proxy (older builds) | Pull the relative-redirect fix; or open the printed `/s/…/p/…` URL |
| Links go to `/proxy/8000` instead of `/s/…/p/…` | Older builds invented a Proxied Servers prefix for hrefs | Pull the fastapi-workbench-style fix (Uvicorn `root_path` = session mount only); open the printed session URL |
| Unstyled login / missing CSS under `/s/…/p/…` | Starlette 1.4 needs full `path` plus `root_path` for StaticFiles | Upgrade past the middleware fix that stops stripping the session prefix from `path` |

Always take a recoverable backup before `migrate --adopt-existing`. Downgrades are manual operator
actions and may destroy data — they are not a supported “undo account” path.

## Login and lockout

| Symptom | Likely cause | Fix |
|---------|--------------|-----|
| Generic “invalid credentials” for a real user | Pending approval, wrong password, or disabled | Admin: check status; approve or enable. Enabling clears failed-attempt lockout |
| Account disabled after repeated failures | Five-failure terminal disablement | Admin enable + password reset / rebinding per local policy |
| Federated users cannot use password form | `AUTHENTICATION_MODE=trusted_header` | Sign in through the proxy; see [auth-modes.md](auth-modes.md) |
| Header auth never sees the user | Proxy not injecting / stripping identity header | Fix proxy; ensure app is not reachable without it |

Every failed access journey keeps the browser message generic enough to avoid account enumeration.
The page or toast shows a **Reference** value when the application can correlate the failure. Give
that value to an operator; do not send passwords, reset URLs, credentials, or copied provider
responses. Operators should search `reference_id` first, then inspect the matching `error_code`,
`operation`, and `exception_type` event.

Expired or used registration, invitation, and password-reset links are represented as
`auth_link_invalid`. Request a fresh link instead of retrying the old URL. A directory or mail
service failure is represented as `auth_account_unavailable`; retry after checking the service and
the event's reference.

## CSRF and forms

Login, register, and forgot-password use signed pre-authentication CSRF tokens. If POSTs fail with
CSRF errors after a long idle period, reload the form page. Authenticated mutations use session CSRF
— keep a single browser tab family after password or security-version changes.

Mount-aware deployments tolerate duplicate cookie names left by older root-scoped deployments and
expire those legacy root cookies when issuing replacements. In development logs,
`csrf.preauth.rejected` reports only whether the submitted field or cookie was missing/mismatched;
it never prints either secret value.

Production deployments can temporarily set `ACCESS_REGISTRY_DEV_TRACE=1` and restart the Connect
content to emit secret-free login diagnostics; remove or set it to `0` after troubleshooting.

## Cookies under Connect / mount paths

If login appears to succeed but the next request is anonymous:

1. Confirm `COOKIE_SECURE=true` only when the browser uses HTTPS end-to-end.
2. Prefer `COOKIE_PATH=auto` so cookies are scoped to the application mount.
3. Confirm `PUBLIC_BASE_URL` matches the external origin users actually open.
4. Clear stale cookies from a previous path or host.

On Connect 2025.06.0 and newer, application cookies work natively. The app emits an upstream root
cookie and Connect adds the content mount once. This repository proves the direct flow on licensed
Connect 2025.06.0, and it matches `hedron-posit`'s licensed Connect 2026.07 evidence. A healthy login
has `csrf.preauth.accepted` followed by `auth.access.accepted`.

If `cookie_count=0 reason='missing_cookie'` persists, confirm the deployed app contains the
root-upstream cookie-path fix, clear stale cookies, and inspect customized ingress hops. Changing
`SameSite` cannot repair a missing request cookie. Do not fall back to
`RStudio-Connect-Credentials`; Data Mover continues to use its own accounts and sessions.

If users return to login at about ten minutes and the audit log shows
`auth.session.refresh_reuse`, check for an immediately preceding `auth.session.refreshed` event.
Parallel requests can carry the same old refresh cookie when the access cookie expires. Current
deployments return the same successor for duplicates within five seconds only when the companion
`access_registry_csrf` proof cookie is present, and record `auth.session.refresh_duplicate`. Without
that proof, the duplicate is denied with a retryable HTTP 409 and logged as
`auth.session.refresh_duplicate_denied`; it does not revoke the session. Later reuse still revokes
the session. If refresh failures continue, inspect whether Connect forwards all refreshed
`Set-Cookie` headers and the browser sends both the new refresh and proof cookies on subsequent
requests. Do not copy cookie values into support records.

## Email

| Symptom | Likely cause | Fix |
|---------|--------------|-----|
| `No module named 'sqlalchemy'` | The command is using a Python interpreter outside the project environment | From the repository root run `uv sync --locked --extra dev --python 3.11` (or `make install`), then use the app or activate `.venv` before running a CLI command |
| No verification / reset mail | App not running, background task interrupted, or SMTP misconfigured | Confirm the request completed, check the app log and `EMAIL_BACKEND`/SMTP settings, then use `send-email` for one batch |
| Links only in logs | `EMAIL_BACKEND=console` | Expected locally; use SMTP in production |
| Messages stuck / dead-lettered | SMTP misconfig or attempt budget | Fix SMTP; `python -m app retry-email` |

## Connections and status

| Symptom | Likely cause | Fix |
|---------|--------------|-----|
| Connection save is rejected | A required provider field is empty or malformed | Recheck every required field. PostgreSQL ports must be numeric and within 1–65535; choose one of the displayed SSL modes |
| Saved values appear blank | Expected non-reveal behavior | Enter only the fields to change; blank fields keep their saved values. Data Mover never repopulates plaintext credentials |
| Status says `Not configured` | No encrypted credential bundle exists for that user/provider | Save the connection under **Connections → Credentials**; connections are owner-scoped |
| Status says `Untested` | The automatic check needs more provider setup, such as a default Foundry dataset RID, or a legacy bundle predates automatic checks | Complete the missing setup and save the changed bundle, or use **Test connection** under **Connections → Status** to retry without a change |
| Status says `Connected`, but the real service is unavailable | Demo emulation, stale real check, or network change | In demo mode this is expected and does not prove remote reachability. In real mode run **Test connection** again and inspect app/connector logs |
| I need a fully populated local demo | The normal app starts without user-owned connections | Run `make demo`; it creates the printed local account and seeds fake `.demo.invalid` credentials for MSS, MCS-COP, PostgreSQL, and Databricks |
| A repeated demo run shows fewer than 3/3 connections ready | A reused database contains a recognized legacy bundle, a stale current fake bundle, or an intentionally preserved unknown/real bundle | Run the current `make demo` again. Recognized legacy bundles are refreshed and stale current demo bundles are revalidated. Unknown or real bundles are preserved; use `seed-demo-connections --replace` only for a disposable demo database |

Connection test references are persistent in **Connections → Status**. Known failure categories are
`connection_authentication_failed`, `connection_permission_denied`, `connection_endpoint_blocked`,
`connection_tls_failed`, `connection_timeout`, and `connection_provider_unavailable`. The page gives
the safe remediation; provider correlation IDs, HTTP status, and duration remain in logs only.

## Pipelines and saved routes

| Symptom | Likely cause | Fix |
|---------|--------------|-----|
| Source and destination selection is rejected | One provider is not source-capable or the other is not destination-capable | Choose a source-capable provider and a destination-capable provider. Same-system copies are supported when the destination writer is enabled |
| A connection is missing from Pipeline | It is not saved for the current user or its latest validation is not Connected | Save or replace it under **Connections → Credentials** to run the automatic check, then review **Connections → Status**. An untested MSS or MCS-COP connection can appear as a destination only while creating its first Foundry dataset |
| Save or Run is disabled | A required connection is missing, the CSV has not been scanned, the route is unsupported, or the destination writer is disabled | Follow the availability message above the route. Restore and test the connection, scan the CSV, choose a compatible route, or ask the operator to review the writer flag |
| Cannot save a pipeline | Short name, unavailable connection, invalid catalog object, missing CSV scan, or invalid new-table name | Confirm both remote connections are Connected. Use a name with at least 3 characters and catalog values from the UI. New names must be 1–63 characters, start with a letter, and contain only letters, numbers, or underscores |
| A saved pipeline is missing | Saved definitions are owner-scoped, or the route was deleted | Sign in as the account that owns the route and check **Saved routes**; recreate it if it was deleted |
| Run stays queued | The execution lock is busy, a durable retry is scheduled, or recovery is unavailable | Check app logs, retry/lease deadlines, and notification health. Fallback polling may add up to its configured delay plus other work |
| PostgreSQL queue-check queries continue while idle | An older process, disabled/unavailable notifications, or an incompatible transaction pool | Apply `0027_queue_notifications`, restart all content processes, and verify notification health against the [database audit volume runbook](runbooks/pipeline-worker.md#database-audit-volume). Set `PIPELINE_BACKGROUND_POLL_SECONDS=60` for fallback; `LOG_LEVEL` does not control database auditing |
| Run completes but destination is unchanged | Demo connectors, an empty source, or an upsert that ignored conflicts | Check mode, extracted/loaded counts, and the write policy. Demo mode does not write remotely; a disabled writer rejects execution before writes |
| Run button says transfer is running | A run is already active | Wait for a terminal status or cancel |
| Foundry destination branch is rejected | The saved dataset/branch is unavailable or the credential lacks access | Verify the exact saved branch in Foundry and refresh/resave the route. Uploads send that branch explicitly; compatibility fallback does not bypass authorization |
| Dataset creation reports that the connection changed | Credentials were replaced or deleted while Foundry processed the request | Current health and saved destinations are preserved. Check Foundry for the dataset before retrying; the remote create may have succeeded |
| PostgreSQL reports timestamp timezone mismatch | An existing target disagrees with the source's aware/naive timestamp type | Choose a target with matching semantics or review an explicit supported cast. New/recreated schemas use the outgoing source type |
| PostgreSQL reports that a source integer would be rounded | An existing REAL/DOUBLE PRECISION column cannot represent the value exactly | Use an exact integer/numeric target or an intentional explicit cast; the failed transaction is rolled back |
| Old Databricks runs/events remain after retention or reconciliation review | Publication, cleanup, or a target fence is still unresolved | Inspect the publication ledger and recovery/cleanup state. Resolve it through normal recovery; do not delete the evidence or manually clear the fence |
| Foundry reports no supported files | The selected dataset/paths have no CSV/Parquet files | Select an existing supported file. Schema-bearing files with zero rows are valid and produce an empty transfer |

## CSV sources

| Symptom | Likely cause | Fix |
|---------|--------------|-----|
| Upload is rejected before scanning | Wrong extension, empty file, non-UTF-8 bytes, or file over 5 MB | Use a non-empty UTF-8 `.csv` no larger than 5 MB |
| Scan reports missing or duplicate columns | Empty headers or names duplicated without regard to case | Give every column a unique non-empty name of at most 128 characters |
| Scan reports an unexpected row width | A non-empty row has a different number of values from the header | Correct quoting/delimiters or normalize the row to the header width |
| A mixed column is inferred as `text` | Conservative inference found incompatible non-empty values | Clean the source values if a narrower type is required; integer + decimal becomes `decimal`, and date + datetime becomes `datetime` |
| Saved CSV pipeline no longer loads | The referenced owner-scoped upload was removed or the database was reset/redeployed | Upload and scan the file again, then resave the pipeline |

See the [Data Mover user guide](user-guide.md) for the supported workflow and full CSV limits.

## Domain allowlist

Invitations and self-registration require an address on `ALLOWED_EMAIL_DOMAINS`. Empty allowlist is
for local testing only — production should set exact org domains. Failures are intentionally generic
in the UI; check audit / server logs for detail.

## Directory lookup

When `DIRECTORY_LOOKUP_REQUIRED=true`, enrollment fails closed if the directory URL is missing,
errors, or does not return the exact email. Directory is eligibility only — not CAC proofing. Verify
TLS, CA bundle, and bearer token handling. With `DIRECTORY_LOOKUP_REQUIRED=false`, a configured
lookup is advisory: not-found, mismatched, malformed, and unavailable responses are logged but do
not block enrollment.

## Rate limits

Shared DB-backed limits return generic throttling responses with a **Retry-After** wait and a
support reference. Wait for the displayed interval before retrying. If legitimate traffic is blocked,
review `RATE_LIMIT_*` windows or add ingress throttling rather than disabling limits in production
(`RATE_LIMIT_ENABLED` must stay true).

## Reference-based support handoff

1. Capture the page screenshot and the visible request, connection-test, or run reference.
2. Record the UTC time, provider name, route name, and whether the user saw **Connected**,
   **Unchanged**, **Verified**, or **Destination requires review**.
3. Search structured logs by `reference_id`, then narrow by `run_id`, `provider`, or `error_code`.
4. For `data_impact=uncertain`, inspect the provider destination before authorizing another run.
5. Never ask the user to paste a token, password, reset link, SQL statement, provider response body,
   or uploaded row value.

See the [diagnostic event dictionary](diagnostics-event-dictionary.md) for fields and example
searches.

## Databricks demo and transfer display

- If Databricks is missing from Connections or `make demo`, check `PIPELINE_ENABLE_DATABRICKS`;
  all startup paths default it to true. Remove an explicit false override or set it to true,
  then restart the app. For disabled operations, also check the writer and legacy `*_VERIFIED`
  overrides. Unspecified writers follow their prerequisites, so false verification flags disable
  the writer without preventing startup. An explicit writer=true still requires every prerequisite.
  Metadata visibility must be explicitly verified; empty tag results alone do not establish it.
  Writes require a private staging schema; see
  the [Databricks guide](providers/databricks.md).
- If a demo table disappeared after restart, recreate it or select a built-in seed table. Emulator
  table contents are process-local; persisted pipeline definitions and run history are durable.
  Older routes saved before stable seed IDs need their Delta table reselected and saved once.
- If a transfer signal is static, check the recorded stage and the browser's reduced-motion or
  forced-colors preference. Packet motion is decorative and runs only during loading. A completed,
  cancelled, or failed run is intentionally still; its persisted status and impact are authoritative.
- A cancelled or failed transfer has no completion meter. Read **Destination unchanged**,
  **Destination updated**, or the uncertain-impact message before deciding whether to run again.


## Share a diagnostic support report

In **Admin → Diagnostics**, reopen your finished run and review its **Support report**.
The visible preview, clipboard copy, and plain-text download match for unchanged results.
If copying is unavailable, select the report text manually or download it. If a check is
blocked or unsupported, use its fixed reason code rather than copying a provider error.
Give an authorized operator the app-generated suite or child-run reference for log
correlation; keep the detailed provider information inside the deployment.
See [CDO-5047 / LD-4](stories/live-deployment-diagnostics-support-report.md).

## Diagnostic smoke readback or cleanup incomplete

A successful child run is not necessarily a verified diagnostic. Reopen the finished run
in **Admin → Diagnostics**. Check the suite outcome, **Readback** summary, fixed reason in
the **Support report**, linked child and scratch cleanup independently.

| Readback reason | Meaning and next check |
| --- | --- |
| `readback_schema_mismatch` | The actual columns, types or key constraint did not match the fixed fixture. Ask the operator to review the child and recorded scratch schema evidence. |
| `readback_extra_rows` | More than six rows were detected. An overflow marker means the exact total was not measured. Investigate unexpected rows or publication behavior without exporting row contents. |
| `readback_missing_rows` | Fewer than six rows were observed. Compare measured source, loaded and observed counts in the linked child. |
| `readback_key_mismatch` | The observed key set differed even if counts matched. Inspect the transfer and key handling using only the approved scratch target. |
| `readback_value_mismatch` | The typed values did not match the fixture. Inspect parsing, conversion and write evidence; matching counts alone do not establish correctness. |
| `readback_byte_limit_exceeded` | The bounded readback exceeds the smaller of the approval and deployment byte caps. Review the [smoke configuration limits](configuration.md#configure-the-postgresql-smoke-transfer) with the operator; verification is incomplete. |
| `readback_evidence_inconsistent` | Saved verification facts were incomplete or contradictory. Treat the result as unverified and give support the suite and child references. |

If readback could not be completed because of permission, cancellation, timeout or another
provider failure, review the fixed reason and any recorded SQLSTATE or HTTP status in the
report. Missing counts are unavailable, not zero. A successful transfer with incomplete
readback is not a passing smoke diagnostic.

If the launch is blocked, check approval, provider writer, private spool, row/byte limits,
saved connection and current administrator access. Accept and launch before the preview's
15-minute expiry. If another diagnostic is running, wait; expiry after successful smoke
launch does not require recreating its preview.

For unresolved cleanup, wait for the suite to finish, then use **Destination review**.
Retry safe automatic cleanup only if the action is offered. Otherwise verify the exact
resource and complete any required linked pipeline reconciliation before recording cleanup.
Do not release an uncertain hold, rerun the diagnostic child or reuse its target. If credentials
or approval changed, settle any outstanding obligation with the authorized operator; use a
fresh preview for a new attempt.

See the [CDO-5054 cleanup and reconciliation procedure](stories/live-deployment-diagnostics-postgresql-smoke-transfer.md#resolve-cleanup-and-reconciliation)
and [synthetic report example](stories/live-deployment-diagnostics-support-report.md#csv-to-postgresql-smoke-report-example).
Share only the reviewed sanitized report through the approved support channel.


### A route matrix case is blocked or unverified

Open **Admin → Diagnostics** and review the case-specific reason, seed outcome and child
pipeline. A bound plan is not proof of provider permission. If the writer is disabled or an
exact source/destination, sibling, staging or folder grant is missing, ask the operator to
review the [route matrix approval fields](configuration.md#configure-route-and-write-mode-diagnostics).
If the fixture changed, restore only the separately approved synthetic fixture using the
normal provider workflow and preview a new plan. Never substitute a production source.
If Databricks is stopped, verify the approved compute, saved startup policy, deployment gates
and per-plan consent; wait for SQL/catalog readiness. A failed seed prevents the dependent
write, while ambiguous publication retains a target hold and stops further mutation. After
terminal outcome, inspect the exact resource and child reconciliation before confirming
cleanup. Use the [LD-6 guide](stories/live-deployment-diagnostics-route-and-write-mode-coverage.md) for expected row counts
and safe report sharing. A full plan may exceed the 30-minute runtime; select the remaining
cases in a new plan rather than replaying a published case.
