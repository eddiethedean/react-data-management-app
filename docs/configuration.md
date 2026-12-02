# Data Mover configuration

Data Mover reads settings from a protected `.env` file. Stable, non-sensitive
product defaults are committed in [`app/config.py`](../app/config.py) in the
`ConfigDefaults` block. Start with [`.env.example`](../.env.example) for
secrets and deployment-specific overrides.

Do not commit `.env`. Treat secrets, database URLs, SMTP passwords, directory
tokens, and connection-encryption keys as credentials.

## The short version

Most deployments only need to make decisions in these areas:

| Area | Important variables | What they control |
| --- | --- | --- |
| Environment | `APP_ENV`, `PUBLIC_BASE_URL` | Strict production checks and the external URL used in email links and redirects |
| Database | `DATABASE_URL` | Where users, sessions, email jobs, and pipeline state are stored |
| Application secrets | `JWT_SECRET`, `SESSION_PEPPER`, `CSRF_SECRET`, `API_TOKEN_ENCRYPTION_KEYS`, `API_TOKEN_ACTIVE_KEY_ID` | Token signing, session protection, form protection, and encryption of user-owned connection credentials |
| Login policy | `AUTHENTICATION_MODE`, `COOKIE_SECURE`, `COOKIE_PATH`, `ALLOWED_EMAIL_DOMAINS` | How identity is established, how cookies are sent, and which email domains may enroll |
| Email | `EMAIL_BACKEND`, `EMAIL_FROM`, `SMTP_*` | Whether links are printed locally or sent through the approved relay |
| Diagnostics | `LOG_FORMAT`, `LOG_LEVEL` | Compact local text or structured production JSON logs at the selected level |
| Directory gate | `DIRECTORY_LOOKUP_*` | Optional authoritative eligibility check for enrollment; it does not replace authentication |
| Live transfers | `DATA_MOVER_MODE`, `PIPELINE_SPOOL_ROOT`, `PIPELINE_ALLOWED_HTTPS_HOSTS`, `PIPELINE_ENABLE_*_WRITER`, `PIPELINE_SENSITIVE_METADATA_MARKERS` | Whether real movement is enabled, where temporary data is stored, which destinations are allowed, and which Foundry labels trigger sensitivity review |
| Diagnostic scratch approvals | `DIAGNOSTIC_SCRATCH_APPROVALS` | Exact operator-approved provider endpoints, source fixtures, scratch namespaces, limits, and cleanup policy used for diagnostic previews. Empty by default. |
| Diagnostic history | `DIAGNOSTIC_RUN_RETENTION_DAYS` | Retention of resolved, terminal diagnostic suites and their reports; unresolved obligations are preserved. Default 30 days. |

If you are changing a value because of performance, queue behavior, or a
network constraint, override the corresponding setting in `.env` only after
the committed default has been tested. The application provides safe defaults
for those values.

## What matters in each environment

### Local development

The committed defaults in `.env.example` are enough for the Quick start:

- SQLite stores the disposable local development database.
- `ALLOWED_EMAIL_DOMAINS` stays in `.env` because it is deployment policy; the
  example value allows the local Quick start to create an administrator.
- `EMAIL_BACKEND=console` puts verification and reset links in the app output instead of sending
  mail. Delivery runs automatically in a FastAPI background task.
- `DATA_MOVER_MODE=demo` uses fake connectors and cannot be used by production.
- Signing, session, and CSRF secrets are generated for the local process when unset.
- Local credential-encryption keys are kept in ignored, owner-only files
  (`.dev-api-token-key` and `.dev-api-token-key-v2`). New demo credentials use the
  independent v2 key; earlier demo bundles remain readable and are re-encrypted
  when saved again. The historical demo-only key format is never accepted in real
  mode. Keep both files private and do not copy them into a deployment.
  When no encryption key ring is configured, an omitted, legacy v1, or v2 active
  identifier all select the generated v2 key. Any custom identifier requires an
  explicitly configured `API_TOKEN_ENCRYPTION_KEYS` ring.

The `make demo` launcher explicitly selects demo mode and seeds four fake provider bundles.
Databricks is enabled by default for all startup paths. Set `PIPELINE_ENABLE_DATABRICKS=false` to
omit it. Demo mode keeps all operations local, regardless of the enabled live-operation defaults.

### Production

Set or confirm all of the following:

1. `APP_ENV=production` turns on the strict security gate.
2. `PUBLIC_BASE_URL` must be the exact external HTTPS URL users open, including
   the Connect content path when applicable. It is used for invitation and
   password-reset links.
3. `DATABASE_URL` must use PostgreSQL with the `psycopg` driver, for example
   `postgresql+psycopg://...`.
4. Generate three independent application secrets. Rotate
   `API_TOKEN_ENCRYPTION_KEYS` by adding a new key and changing
   `API_TOKEN_ACTIVE_KEY_ID`; retain old keys until existing credentials have
   been rewrapped.
5. Select an authentication mode. `local_password` requires explicit risk
   acceptance in production. `trusted_header` is only appropriate behind an
   approved identity-aware CAC/MFA proxy, with proxy addresses listed in
   `TRUSTED_PROXY_IPS`.
6. Use `COOKIE_SECURE=true` and leave `COOKIE_PATH=auto` unless the deployment
   has a documented cookie-path requirement.
7. Set a real `ALLOWED_EMAIL_DOMAINS` list. This is an enrollment allowlist,
   not proof that the user completed CAC authentication.
8. Configure SMTP with `EMAIL_BACKEND=smtp`, the approved `SMTP_HOST`, the
   correct port, and `EMAIL_REDACT_SENT_BODIES=true`. The app connects to the
   configured relay without a TLS upgrade. Email is delivered by an in-process
   FastAPI background task; no email worker service or scheduler is required.
9. Set `DATA_MOVER_MODE=real`, a writable `PIPELINE_SPOOL_ROOT`, and an
   explicit `PIPELINE_ALLOWED_HTTPS_HOSTS` allowlist. PostgreSQL, MSS, and MCS-COP writers are
   enabled by default. Set a provider's `PIPELINE_ENABLE_*_WRITER=false` only when operator policy
   must prevent that provider from being selected as a destination; the provider can still be used
   as a source. CSV is always source-only.
The full production sequence, including CA bundles, in-process runtime, migrations, and
Connect publishing, is in
[the deployment guide](deploy.md). The production gate is also summarized in
[`SECURITY.md`](../SECURITY.md#production-security-gate).

## Settings you usually do not change

The following are operational tuning knobs rather than setup requirements. Their
safe defaults are in `app/config.py`; set environment overrides only when
operations require them:

- `DB_POOL_*` controls SQLAlchemy connection pooling.
- `RATE_LIMIT_*` controls shared login, registration, and reset protection.
- `EMAIL_*ATTEMPTS`, `EMAIL_RETRY_*`, and `EMAIL_CLAIM_TIMEOUT_SECONDS` control queue retries and
  claims. Delivery is triggered after email-producing responses by an in-process FastAPI
  background task; pending rows survive app restarts. `send-email` remains available for one-shot
  recovery and `retry-email` requeues dead-lettered messages.
- `ACCESS_TOKEN_MINUTES`, `REFRESH_TOKEN_HOURS`, and
  `SESSION_IDLE_MINUTES` control session lifetime.
- `PIPELINE_QUEUE_NOTIFICATIONS_ENABLED` defaults to `true`. After migration
  `0027_queue_notifications`, PostgreSQL processes use one dedicated `LISTEN` connection each.
  They inspect queues at startup/reconnect, on a committed queue-state notification, or when a
  known work deadline arrives. Empty queues have no repeating query timer. SQLite uses polling.
  Migration `0029_durable_diagnostic_suites` extends wakeups to durable diagnostic suite
  changes. Notification payloads contain no IDs, credentials, or data. Use direct or session-pooled database
  connections; transaction pooling does not support the listener's persistent session.
- `PIPELINE_BACKGROUND_POLL_SECONDS` sets the fallback recovery delay (default: 60 seconds;
  accepted range: 0.5–60). It applies to SQLite and to disabled/unavailable PostgreSQL notifications;
  a failed listener logs a warning and enforces this interval before reconnecting, including
  disconnects after a successful `LISTEN`. Normal Run
  submissions still trigger immediate execution after the response. Pending retries, compute
  observations, and expired-lease recovery have timers derived from their durable state.
  `PIPELINE_JANITOR_INTERVAL_SECONDS` independently controls retention cleanup, including while
  idle. See the [runtime runbook](runbooks/pipeline-worker.md#database-audit-volume) for deployment
  and verification. Existing environment overrides take precedence over defaults.
- `PIPELINE_BATCH_ROWS` and `PIPELINE_BATCH_TARGET_BYTES` bound emitted real-connector batches by
  rows and estimated in-memory bytes (defaults: 25,000 rows and 64 MiB). A single indivisible row
  above the byte ceiling fails the run.
- `PIPELINE_SENSITIVE_METADATA_MARKERS` is a comma-, semicolon-, or newline-separated list of
  Foundry metadata marker names to treat as sensitive. Matching is case-insensitive and ignores
  punctuation. The default recognizes `sensitive`, `pii`, `phi`, `ssn`, `cui`, `confidential`, and
  `restricted`. Table-level Foundry markings block a run; column-level matches require a saved Hash
  or Remove decision. Sources are also scanned for supported SSN patterns before destination
  writes. Hash values use a pipeline- and user-scoped HMAC key derived from the active
  `API_TOKEN_ENCRYPTION_KEYS` key; rotating that key changes future hashes, so coordinate key
  rotation with any downstream use of hashed identifiers.
- `PIPELINE_LEASE_SECONDS` controls task ownership (default: 120 seconds); a claimed task renews from
  an independent database session at roughly one-third of that interval.
- `PIPELINE_CATALOG_TTL_SECONDS` controls the owner/provider/namespace metadata cache (default: 300
  seconds). Credential replacement or deletion invalidates that provider's cache rows.
- `PIPELINE_HTTP_CONNECT_SECONDS`, `PIPELINE_HTTP_READ_SECONDS`, and
  `PIPELINE_HTTP_WRITE_SECONDS` set connector timeouts. `PIPELINE_HTTP_RETRY_ATTEMPTS` is retained as
  a reserved compatibility setting; current connectors do not automatically retry requests.
- `PIPELINE_CONNECTION_MAX_AGE_SECONDS` is also reserved and is not currently used to expire a
  **Connected** result. Retest a connection explicitly after credential or network changes.
- Retention, source, run, and spool settings control cleanup and resource ceilings. Run/event
  retention preserves unreviewed reconciliation evidence and Databricks publication records with
  unresolved publication, pending cleanup, or an active target fence. These holds can outlive the
  configured retention days; see the [runtime runbook](runbooks/pipeline-worker.md#logs).
- `DIAGNOSTIC_RUN_RETENTION_DAYS` defaults to 30 days (accepted range: 1–730). The existing
  retention cycle removes old terminal diagnostic suites only after their child dispatch and scratch
  obligations settle. Active suites, unresolved resource holds, and linked evidence survive that
  window. Pipeline run/event retention is a separate policy. If the suite expires before a retained
  child, the child remains restricted to its active administrator owner; do not treat it as an
  ordinary saved pipeline. See the [diagnostic runtime runbook](runbooks/pipeline-worker.md#diagnostic-suite-recovery-and-retention).
- `LOG_FORMAT` defaults to `text`; set it to `json` when the deployment collects structured logs.
- `SCHEDULED_EVENT_TIMEZONE` defaults to `America/New_York` and must be an installed IANA timezone
  name. Each FastAPI process logs `app.scheduled_event.ran` at local midnight without an HTTP
  request. `LOG_LEVEL=INFO` or lower is required to see the probe. See the
  [Connect midnight event verification](deploy.md#midnight-event-during-inactive-hours) for process
  settings, the overnight check, and restart limitations.
- `LOG_LEVEL` defaults to `INFO`; `WARNING` suppresses normal success/polling events while retaining
  failure, rejection, rate-limit, and uncertain-destination diagnostics. Use `DEBUG` only during a
  bounded troubleshooting window.
  Both formats include the request reference and allowlisted operation fields. Credentials, tokens,
  raw form values, provider response bodies, and SQL parameters are redacted or excluded.
  This setting controls application logs; PostgreSQL server and security-audit logs are controlled
  by the database administrators. Reduce unnecessary queue queries with the background interval
  rather than lowering the application's log level.

Leave these at their defaults unless measurements or an approved operational
requirement justify a change.

### Complete override inventory

`CUSTOM_THEME_ENABLED` is retained for deployment compatibility and has no styling effect. Folio
is always the theme, and Hedron owns the navigation collapse control.

Every `Settings` field can be supplied through the matching case-insensitive environment variable.
The inventory below is intentionally complete so this page and `.env.example` can be checked against
`app/config.py`. Values that are credentials or deployment policy are not assigned committed defaults.

| Area | Variables |
| --- | --- |
| Application and database | `APP_ENV`, `APP_NAME`, `CUSTOM_THEME_ENABLED`, `PUBLIC_BASE_URL`, `DATABASE_URL` |
| Application secrets and token policy | `JWT_SECRET`, `SESSION_PEPPER`, `CSRF_SECRET`, `API_TOKEN_ENCRYPTION_KEYS`, `API_TOKEN_ACTIVE_KEY_ID`, `API_TOKEN_MAX_WRAPS_PER_KEY`, `JWT_ISSUER`, `JWT_AUDIENCE` |
| Authentication and browser policy | `AUTHENTICATION_MODE`, `PASSWORD_ONLY_PRODUCTION_RISK_ACCEPTED`, `TRUSTED_IDENTITY_HEADER`, `ACCESS_TOKEN_MINUTES`, `REFRESH_TOKEN_HOURS`, `SESSION_IDLE_MINUTES`, `COOKIE_SECURE`, `COOKIE_PATH`, `HSTS_INCLUDE_SUBDOMAINS`, `TRUSTED_PROXY_IPS`, `ALLOWED_EMAIL_DOMAINS` |
| Database pool | `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `DB_POOL_TIMEOUT`, `DB_POOL_RECYCLE` |
| Rate limits | `RATE_LIMIT_ENABLED`, `RATE_LIMIT_WINDOW_SECONDS`, `RATE_LIMIT_LOGIN_PER_SOURCE`, `RATE_LIMIT_LOGIN_PER_ACCOUNT`, `RATE_LIMIT_REGISTRATION_PER_SOURCE`, `RATE_LIMIT_REGISTRATION_PER_ACCOUNT`, `RATE_LIMIT_RESET_PER_SOURCE`, `RATE_LIMIT_RESET_PER_ACCOUNT` |
| Directory eligibility | `DIRECTORY_LOOKUP_URL`, `DIRECTORY_LOOKUP_TIMEOUT_SECONDS`, `DIRECTORY_LOOKUP_VERIFY_TLS`, `DIRECTORY_LOOKUP_CA_BUNDLE`, `DIRECTORY_LOOKUP_REQUIRED`, `DIRECTORY_LOOKUP_BEARER_TOKEN` |
| Email and SMTP | `EMAIL_BACKEND`, `EMAIL_REDACT_SENT_BODIES`, `EMAIL_MAX_ATTEMPTS`, `EMAIL_RETRY_BASE_SECONDS`, `EMAIL_RETRY_MAX_SECONDS`, `EMAIL_CLAIM_TIMEOUT_SECONDS`, `EMAIL_FROM`, `SMTP_HOST`, `SMTP_PORT`, `SMTP_ALLOW_LEGACY_PORT25_FALLBACK`, `SMTP_USERNAME`, `SMTP_PASSWORD` |
| Diagnostics | `LOG_FORMAT`, `LOG_LEVEL`, `SCHEDULED_EVENT_TIMEZONE`, `DIAGNOSTIC_RUN_RETENTION_DAYS`, `DIAGNOSTIC_SCRATCH_APPROVALS` |
| Password hashing and policy | `PASSWORD_HASH_SCHEME`, `PBKDF2_ITERATIONS`, `PASSWORD_BLOCKLIST_PATH` |
| Pipeline runtime and limits | `DATA_MOVER_MODE`, `PIPELINE_WORKER_ID`, `PIPELINE_QUEUE_NOTIFICATIONS_ENABLED`, `PIPELINE_BACKGROUND_POLL_SECONDS`, `PIPELINE_JANITOR_INTERVAL_SECONDS`, `PIPELINE_LEASE_SECONDS`, `PIPELINE_BATCH_ROWS`, `PIPELINE_BATCH_TARGET_BYTES`, `PIPELINE_MAX_RUN_SECONDS`, `PIPELINE_MAX_SOURCE_BYTES`, `PIPELINE_MAX_SPOOL_BYTES`, `PIPELINE_SPOOL_ROOT`, `PIPELINE_SENSITIVE_METADATA_MARKERS` |
| Provider HTTP and catalog policy | `PIPELINE_HTTP_CONNECT_SECONDS`, `PIPELINE_HTTP_READ_SECONDS`, `PIPELINE_HTTP_WRITE_SECONDS`, `PIPELINE_HTTP_RETRY_ATTEMPTS`, `PIPELINE_CATALOG_TTL_SECONDS`, `PIPELINE_CONNECTION_MAX_AGE_SECONDS`, `PIPELINE_ALLOWED_HTTPS_HOSTS`, `PIPELINE_CA_BUNDLE` |
| Databricks provider, writer, and acceptance | `PIPELINE_ENABLE_DATABRICKS`, `PIPELINE_ENABLE_DATABRICKS_WRITER`, `PIPELINE_DATABRICKS_STAGING_SCHEMA`, `PIPELINE_DATABRICKS_METADATA_VISIBILITY_VERIFIED`, `PIPELINE_DATABRICKS_STARTUP_CONTRACT_VERIFIED`, `PIPELINE_DATABRICKS_WRITER_LIVE_ACCEPTANCE_VERIFIED`, `PIPELINE_DATABRICKS_SENSITIVE_TAG_RULES`, `PIPELINE_DATABRICKS_METADATA_POLICY_VERSION`, `PIPELINE_DATABRICKS_STARTUP_TIMEOUT_SECONDS`, `PIPELINE_DATABRICKS_STARTUP_POLL_SECONDS`, `PIPELINE_DATABRICKS_STARTUP_MAX_POLL_SECONDS` |
| Pipeline retention and writers | `PIPELINE_RUN_RETENTION_DAYS`, `PIPELINE_EVENT_RETENTION_DAYS`, `PIPELINE_ENABLE_POSTGRES_WRITER`, `PIPELINE_ENABLE_MSS_WRITER`, `PIPELINE_ENABLE_MCSCOP_WRITER`, `PIPELINE_APPLY_INTERNAL_CA_FIX` |

## Diagnostic scratch approvals

Live diagnostic writes require a deployment-owned `DIAGNOSTIC_SCRATCH_APPROVALS` JSON
array. An empty array is the default and leaves the existing connection diagnostics usable
while scratch previews are unavailable. Only an operator configures these mappings; an
administrator's Diagnostics form selects an existing mapping and cannot create or broaden one.

Each entry has an exact provider endpoint fingerprint, a dedicated destination namespace,
optional exact source selectors, allowed write modes, row and byte limits, and a cleanup policy.
Namespace keys are provider-specific and reject unknown fields: PostgreSQL uses
{"schema":"..."}; MSS and MCS-COP use {"dataset_rid":"...","branch":"..."}; Databricks
uses {"workspace_id":"...","catalog":"...","schema":"...","compute_kind":"warehouse|classic_cluster","compute_id":"..."}.
Non-PostgreSQL mappings must set "cleanup":"manual" until that provider has a safe
identity-conditional delete adapter. Automatic cleanup is currently supported only for
PostgreSQL scratch tables.
Never use a shared production schema, workspace, dataset, or folder as a scratch namespace.
Provision the target namespace and least-privilege grants before adding its mapping.
PostgreSQL mappings must use a separate server/database endpoint from the application's own
database.

```json
[
  {
    "approval_id": "postgres-diagnostic-scratch",
    "provider": "postgres",
    "endpoint_fingerprint": "<64 lowercase hex characters>",
    "namespace": {"schema": "data_mover_diagnostic_scratch"},
    "source_selectors": [],
    "write_modes": ["create"],
    "max_rows": 100,
    "max_bytes": 1048576,
    "cleanup": "automatic"
  }
]
```

Endpoint fingerprints are SHA-256 values computed from the canonical non-secret endpoint
fields for that provider. PostgreSQL uses normalized host, port and database; Databricks uses
workspace URL identity and workspace ID; MSS and MCS-COP use the normalized Foundry endpoint
including any service path.
The app compares the fingerprint with the initiating administrator's saved connection and
never includes credentials in the approval manifest. Preview targets are generated by the app
inside the approved namespace. Source selector entries must match a typed provider locator
exactly, including provider, namespace, object, branch, and selected file paths where applicable.
The built-in `ld3-synthetic-v1` CSV fixture is the only source currently available
in the preview flow; other live source scenarios are introduced by later diagnostics stories.

Preview checks are read-only. PostgreSQL checks schema visibility, target-name availability,
and the schema USAGE and CREATE grants. Foundry checks the approved dataset and branch can be listed and
that the generated path is unused. Databricks checks management API compute state and, only if
compute is already SQL-ready, target and configured staging-schema visibility and target-name
availability. The original single-target scratch preview does not start compute or test Foundry and Databricks
write grants. An occupied target, failed required check, or unready Databricks compute cannot be
accepted in that preview. LD-6 uses an independent matrix plan with deferred provider preflight
and explicit optional startup consent.

Generate the fingerprint from endpoint fields with
`uv run python scripts/diagnostic_endpoint_fingerprint.py --provider postgres --host db.example.gov --port 5432 --database analytics`.
For Databricks, pass `--provider databricks --workspace-url https://workspace.example.gov`.
For MSS or MCS-COP, pass its service endpoint using `--provider mss --endpoint https://foundry.example.gov`.
The script accepts no credential fields and prints only the fingerprint.

Databricks still requires its independent writer, metadata, publication, and compute-start
gates. A scratch approval cannot enable a provider or bypass those gates. Previewing a
destination does not write data or start compute. LD-3 records and binds the accepted
preview. [CDO-5054 (LD-5)](stories/live-deployment-diagnostics-postgresql-smoke-transfer.md)
enables only a current accepted PostgreSQL preview and a separate explicit smoke launch.

### Configure the PostgreSQL smoke transfer

For a live deployment, configure the following settings through the deployment operator rather
than in the Diagnostics form. Follow the [deployment guide](deploy.md) for the other real-mode
prerequisites.

| Setting or approval field | Requirement |
| --- | --- |
| `DATA_MOVER_MODE` | `real` for live provider operations; `demo` is simulated and does not establish live acceptance. |
| `DIAGNOSTIC_SCRATCH_APPROVALS` | Add the PostgreSQL approval illustrated above. Its exact fingerprint must match the administrator's saved destination. Use an existing dedicated scratch schema, not the app database. |
| `PIPELINE_ENABLE_POSTGRES_WRITER` | Must be `true` (the default); an approval cannot override a disabled writer. |
| `PIPELINE_SPOOL_ROOT` | An existing private, writable directory available to the deployment's transfer runtime. Confirm the diagnostic spool readiness check passes. |
| `PIPELINE_MAX_SOURCE_BYTES` | Must accommodate the source fixture and bounded typed readback. The readback uses the smaller of this setting and the approval's `max_bytes`. |
| Approval `write_modes`, `max_rows`, `max_bytes` | Include `create`; allow at least six rows and enough bytes for both transfer and readback. The example's 100 rows and 1 MiB are sufficient for the fixed fixture. Keep all limits within approved deployment policy. |
| Approval `cleanup` | Choose `automatic` for identity-checked deletion or `manual` for operator-managed disposal; manual cleanup leaves a hold until confirmed. |

The CSV source itself is 197 bytes. A limit that admits only those file bytes may still be
insufficient for the typed destination readback, whose bounded byte estimate accounts for
field data and per-row overhead. A readback byte-limit failure is reported as incomplete, not
verified. If this occurs, have the operator review both byte limits and the approved policy
before creating a new preview.

Use a database role with CONNECT to the destination database, USAGE and CREATE on the
dedicated schema, and permission to write, inspect, read and remove its newly created tables.
No permission to alter or remove other tables is needed. PostgreSQL preflight checks USAGE and
CREATE without writing; the smoke transfer and readback exercise the actual data path. The app
never uses an existing table for smoke writes and revalidates the application-database exclusion
through execution and cleanup. Do not use a live business-data schema.

After changing required settings, apply the deployment's normal configuration/restart procedure.
Open **Connections**, save and test the administrator's own destination, then create a fresh
preview. Old previews without executable fixture/version and mode binding cannot be launched.
See the [administrator workflow and cleanup guidance](stories/live-deployment-diagnostics-postgresql-smoke-transfer.md).

These settings are deployment overrides, not user-editable application fields. Their defaults,
allowed ranges, production restrictions, and compatibility aliases remain authoritative in
`app/config.py`. `EMAIL_FROM` also accepts the legacy `SMTP_FROM_EMAIL` name, and the two directory
aliases documented below remain supported for existing deployments.

The Databricks provider, catalog browsing, and compute startup controls default to enabled.
`PIPELINE_DATABRICKS_METADATA_VISIBILITY_VERIFIED` defaults to false: source transfers and writes
require an explicit attestation after metadata visibility is verified for the deployment's
principals and workspaces. The unspecified writer follows the provider and all verification
prerequisites; a false prerequisite disables it without preventing app startup. An explicit
`PIPELINE_ENABLE_DATABRICKS_WRITER=true` still requires every prerequisite to be true. Writes
require an existing private staging schema (default: `main.data_mover_staging`, overridden with
`PIPELINE_DATABRICKS_STAGING_SCHEMA`). See the
[Databricks operator guide](providers/databricks.md#operator-gates) for the gate
relationships and staging requirements. Never infer live readiness from a successful demo run.

### Configure route and write mode diagnostics

LD-6 extends the existing strict `DIAGNOSTIC_SCRATCH_APPROVALS` JSON manifest. See the
[route matrix administrator guide](stories/live-deployment-diagnostics-route-and-write-mode-coverage.md)
for fixture downloads, policy selection and result interpretation. Existing smoke approvals
remain valid for their original create-only scenario. A route matrix uses separately approved
synthetic source and destination mappings; it does not promote a legacy source selector to
cross-provider execution.

Use the same non-secret endpoint fingerprints and exact namespaces described above. Add the
optional `matrix` object to a grant only when that capability is authorized:

| Field | Required for |
| --- | --- |
| `matrix.source_fixture` | Exact typed source locator, also listed in `source_selectors`; required for each selected remote source. Use the six-row LD-6 synthetic fixture. |
| `matrix.source_only` | A read-only grant with `write_modes: []`, a source fixture and the provider namespace fields. Use when this saved endpoint is not approved as a writer. |
| `matrix.allow_recreate` | Explicit PostgreSQL incompatible-schema recreation consent; requires `create` and `replace` modes. Defaults to false. |
| `matrix.sibling` | One exact Foundry dataset files locator in the approved destination dataset and branch, distinct from the generated target and source fixture. Required for committed replace. |
| `matrix.parent_folder` | Optional exact Foundry parent folder RID for independently selected dataset creation. No folder grant is inferred from a dataset approval. |
| `matrix.staging_schema` | Exact approved Databricks staging namespace matching `PIPELINE_DATABRICKS_STAGING_SCHEMA`. Required for Delta destination writes. |

The namespace's existing provider contract is unchanged. The operator should grant minimum
permission in a dedicated scratch namespace, including create for every selected case; append,
upsert and replace must be explicitly listed when requested. Set row/byte caps that cover
the final expected rows (up to eight) and the actual bounded source and destination observations,
including Parquet overhead. The stricter source, destination and deployment budgets apply.
Use `cleanup: "manual"` for MSS, MCS-COP and Databricks. Only PostgreSQL supports automatic
identity-conditional target cleanup.

For example, add these fields to a PostgreSQL approval (replace the selector with the exact
operator-provisioned synthetic source, not an operational table):

```json
{
  "source_selectors": [
    {"kind": "postgres_table", "schema": "diag_fixture", "table": "ld6_synthetic"}
  ],
  "write_modes": ["create", "append", "upsert", "replace"],
  "matrix": {
    "source_fixture": {"kind": "postgres_table", "schema": "diag_fixture", "table": "ld6_synthetic"},
    "allow_recreate": true
  }
}
```

For MSS and MCS-COP, authorize each slot independently. The exact `source_fixture` and
`sibling` have `kind: "foundry_dataset_files"`, a dataset RID, branch and explicit
`file_paths` list (use one file for the sibling). Never use `all_supported`.
For Databricks the source selector has `kind: "databricks_table"`, the approved
`workspace_id`, catalog, schema and table; the destination namespace retains the exact
compute kind and ID. Existing writer, metadata visibility, publication acceptance, startup
contract, endpoint authorization and saved startup policy still apply. The administrator
must also grant startup consent for the specific route plan. Reserve the approved destination
and staging namespaces exclusively for diagnostics; do not run unrelated writers on them.

Preview and acceptance do not access or modify provider data. After explicit launch, the
suite checks the current saved generations, exact approved fixture and target, and normal
pipeline policy before staging. Changes to either saved connection or approval require a new
plan; during execution they block affected cases. Never include passwords, tokens, raw
customer data or arbitrary SQL in the manifest.

## Naming and precedence notes

- Canonical names are preferred: `EMAIL_FROM`, `DIRECTORY_LOOKUP_TIMEOUT_SECONDS`,
  and `DIRECTORY_LOOKUP_VERIFY_TLS`. Compatibility aliases `SMTP_FROM_EMAIL`,
  `DIRECTORY_LOOKUP_TIMEOUT_S`, and `DIRECTORY_LOOKUP_VERIFY_SSL` are accepted
  for environments shared with `jwt-user-management`.
- The native `rsconnect deploy fastapi` command forwards only the `-E` variables
  you explicitly provide; omitted optional variables use the application defaults.
- Environment variables supplied by the process supervisor or hosting
  platform take precedence over values loaded from `.env`, as is standard for
  Pydantic Settings. Keep one authoritative protected configuration per
  runtime to avoid surprises.
