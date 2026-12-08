# Architecture (operators)

Short trust and data-flow overview. For security decisions and citations, use
[SECURITY.md](../SECURITY.md). For contributor layout, use [CONTRIBUTING.md](../CONTRIBUTING.md).

## Layers

```text
Browser (React)
    │  cookie session + CSRF
    ▼
app/ui          FastAPI shell and mount-aware URL resolution
    │
app/application Pipeline use cases, DTOs, ports, and explicit route/writer policies
    │
app/services    Accounts, auth, catalogs, CSV inspection, pipelines, pipeline runs, transfer engine, secrets, audit, mailer
    │
app/connectors  Postgres, Foundry (MSS/MCS-COP), metadata-gated Databricks, CSV source, fake demo adapters
    │
app/security    Passwords, tokens, CSRF, email normalize, client trust
    │
SQLAlchemy ──► SQLite (local demo/tests) or PostgreSQL (production)
```

Newly composed app instances use `app.bootstrap.ApplicationComposition` to own a database runtime,
connector registry, settings, execution lock, and shutdown event. Requests bind those resources as
one context; deferred and recovery work captures the same execution bundle explicitly, so one app
cannot recover a run through another app's registry or database. Existing module-level services
remain compatibility adapters while slices are migrated. Framework-neutral pipeline policy and
use-case values live under `app/domain` and `app/application`; they do not import FastAPI or
SQLAlchemy. Long-running workers accept an injected session factory for lease renewal, and
catalog/email adapters accept narrow cache/transport ports.

Credential specifications are domain values under `app.domain.credentials`. Catalog services receive
the application `CredentialResolver` port; the SQLAlchemy resolver in infrastructure performs the
owner and purpose check before decrypting a bundle. Provider writer enablement is declared beside
each provider's capability metadata, so adding a provider does not require editing a central flag
map. The built-in PostgreSQL, MSS, and MCS-COP writers default to enabled and remain independently
disableable through operator settings.

React uses the internal, same-origin `/api/ui/v1` JSON API. FastAPI serves the bundled shell at browser page URLs.
The shell serves only the explicit page allowlist in `app/ui/react_shell.py`; versioned JavaScript and
CSS assets are fingerprinted under `/assets/react/`. Authentication, CSRF, authorization, validation,
and persistence stay on the FastAPI side of the boundary.

## Trust boundaries

| Boundary | Expectation |
|----------|-------------|
| TLS terminator / reverse proxy | HTTPS to clients; strips spoofed forwarding headers; listed in `TRUSTED_PROXY_IPS` |
| Identity-aware proxy (`trusted_header`) | Only trusted component that may set the identity header |
| Application process | Holds JWT/session/CSRF secrets and connection-credential master keys; least privilege DB role |
| Database | Stores password hashes, HMAC digests of capability tokens, encrypted credential blobs, CSV uploads, saved pipelines, and audit rows |
| Authorized connector actions / in-process background runtime | The FastAPI process decrypts only the current user's selected credentials for a catalog browse, connection test, or claimed transfer; plaintext never enters browser responses, run snapshots, or catalog-cache rows |
| Downstream “run” workloads | Must not inherit master-key env; receive only explicitly granted provider tokens (deployment control) |

## Connection token expiry

Connection rows also store non-secret advisory token expiry dates and their source alongside
the encrypted credential bundle. Provider-reported dates, user-entered dates, and unverified
JWT `exp` claims are distinguished in the owner-only UI. Expiry metadata does not authorize
requests, change connection readiness, or replace live provider authentication. Connection-test
updates use the credential revision and check ID so stale checks cannot overwrite a replacement
token's expiry. The optional entered date remains inside the encrypted credential bundle too.

Foundry dataset creation captures the secret ID and revision with the decrypted bundle. Its final
health update conditionally matches that generation and explicitly retains `updated_at`; dataset
metadata and health commit together. Replacement/deletion wins by superseding the older result,
while overlapping creates on unchanged credentials remain valid. The remote create itself cannot
be rolled back, so a superseded response tells the owner to check Foundry before retrying.

## Sessions

- Short-lived access JWT in an HTTP-only cookie; longer-lived refresh token with server-side session
  row and idle/absolute limits.
- Cookie path defaults to `auto` under Connect/Workbench mounts.
- Password change, admin security actions, and `create-admin` promotion bump `security_version` and
  revoke sessions.

## Email pipeline

1. Application enqueues rows in `email_outbox`.
2. Email-producing routes attach a FastAPI `BackgroundTasks` job that claims and delivers via
   console or SMTP after the response, so requests stay responsive.
3. There is no separate email worker. Pending rows survive a process restart and are picked up by a
   later email-producing request or the one-shot `send-email` command.
4. Invitation, verification, and reset links use the validated external base URL so
   the configured origin and Workbench/Connect mount are preserved without double-prefixing.
5. Production should redact sent bodies, monitor pending/dead-letter rows, and use `retry-email`
   after correcting a delivery problem.

## Connection credentials

MSS, MCS-COP, PostgreSQL, and enabled Databricks credential bundles are stored encrypted at rest under an
application-managed key ring (`API_TOKEN_ENCRYPTION_KEYS`; the name is retained for configuration
compatibility). The UI supports owner-scoped field updates without revealing saved values. Treat decrypted values as high-value
credentials; lifecycle and revocation at the remote provider remain operator responsibility.

Saving a new bundle or changing access details stores it as `untested`, then immediately calls the
connector and persists the resulting status. Policy and entered expiry edits keep the prior
validation and do not contact the provider. The edit form fences every encrypted-envelope
revision; expiry-only edits preserve the separate operational generation used by live runs
and startup observers. An identical normalized bundle is neither re-encrypted
nor retested. **Test connection** remains available for an explicit retry without a credential
change. Demo mode uses a process-local emulator on reserved `.demo.invalid` hosts; its result is
explicitly labeled as emulated and is not evidence that a remote host or credential is valid.
Any Databricks status-check duration measures local emulator work, not network latency. In real mode,
credential decryption is limited to an owner-authorized connection edit, catalog browse or connection test in the
request process and to the bundles required by a claimed transfer. Plaintext is request/run scoped
and is never stored in catalog cache rows, definitions, run snapshots, or events.

The emulator receives the same saved credential bundle as the live adapter so endpoint/database
identity and Foundry branch selection are exercised. It shares isolated remote state across
connector instances, applies PostgreSQL append/upsert/replace and uniqueness rules atomically,
persists Foundry replacement uploads, honors batch and spool limits, and exposes the same Foundry
schema/row-count limitations as live mode. Its state lasts only for the current process/connector
registry load; startup clears demo catalog-cache rows so stale emulated uploads cannot survive that
reset in the UI. CSV processing uses the real local adapter and never substitutes sample rows for a
missing upload.

`app/connectors/fake_databricks.py` adds a shared process-local Unity Catalog/Delta backend with
workspace-scoped catalogs, deterministic built-in table IDs, bounded extraction, and staged atomic
create/append/replace. The demo launcher admits this adapter by default. Newly created tables and
all table mutations disappear with the backend generation; saved run records remain durable.
The [live Databricks adapter](providers/databricks.md) has separate operator gates, owner-bound
metadata reviews, durable compute readiness attempts, target fences, and publication recovery.
Run/event retention keeps unresolved publication and cleanup records and their associated evidence,
including confirmed commits with stage cleanup outstanding. A reconciliation review alone does not
release the target fence or make those records eligible for expiry.

The React live monitor renders endpoint cards and persisted stage/count facts from the same-origin
API. A scoped decorative signal animates only during loading; persisted run state remains the
progress and execution authority. Reduced-motion and forced-colors preferences disable packet
motion.

## Pipeline definitions and runs

Saved pipeline definitions are owner-scoped rows in `pipeline_definitions` with versioned locators
and write policies. Version 3 definitions preserve the validated Foundry connection branch and an
explicit PostgreSQL primary/unique-key policy for upserts. The FastAPI app enqueues runs with atomic
owner-scoped idempotency and event sequencing, then attaches an in-process FastAPI background task;
the app claims a lease, renews it from an independent database session, decrypts only the provider
credential bundles required by the route, streams row- and byte-bounded Polars batches, and persists
status and events. The worker rechecks connector capabilities and destination writer policy before
connector access. Lease-guarded mutations refresh ownership from the database so a stale task cannot
continue from its SQLAlchemy identity map. A lightweight in-process supervisor also recovers queued
or expired runs after restart and runs retention cleanup. PostgreSQL supervisors establish
`LISTEN` before the startup inspection, then wait for committed queue notifications or known
retry/lease/compute deadlines. Empty queues have no repeating query timer. Each process owns
one autocommit notification connection; notification failure falls back to 60-second recovery
polling and reconnect attempts. SQLite uses that polling fallback. Retention maintenance retains
its independent hourly timer. Migration `0027_queue_notifications` supplies pipeline triggers;
`0029_durable_diagnostic_suites` adds committed diagnostic suite queue notifications.
Normal Run submissions trigger immediate response background tasks. CSV sources do not require a source
credential. React polls the same-origin API for persisted facts.

```text
Browser React
   │  save / start / cancel / poll
   ▼
app/api routes ──► pipeline + catalog services ──► application DB
   │                         ▲
   └─ in-process task ───────┘ claims lease and decrypts required bundle(s) only
                              │
                              ▼
                 connector registry ──► postgres / foundry / metadata-gated databricks / csv
                              │
                              ▼
                 Polars batches / Parquet spool ──► destination write + verification
```

## Administrator diagnostic suites

The owner-scoped Diagnostics page delegates to `app/services/live_diagnostics.py` and uses the
same database-backed supervisor as the pipeline runtime. Each deployment admits at most one active
suite. Readiness checks use only the initiating administrator's current saved connections; where
consented and permitted, Databricks startup and SQL/catalog observation complete before the check
finishes. Persisted checks, lease, deadline and cancellation state support recovery without relying
on a browser visit.

Approved scratch previews bind an endpoint, credential revision, namespace, fixed fixture, limits
and cleanup policy before a separate launch. LD-5 materializes one owner-scoped synthetic CSV and
hidden pipeline definition, dispatches the normal create-only PostgreSQL child, and retains the
target reservation even if the preview expires during the active suite. Settlement renews and
fences its lease while independently checking typed readback and identity-conditional cleanup.
It never replays a published write. Uncertain outcomes retain the target and evidence for review.

`app/services/diagnostic_reports.py` renders a versioned, allowlisted snapshot of persisted facts
without provider access; the owner sees internal resource evidence separately. Ordinary pipeline
history retention must not expose diagnostic children after their suite expires: migration
`0032_diag_run_origin` preserves their administrator-only origin.

See the [diagnostics implementation plan](plans/live-deployment-diagnostics.md),
[diagnostic runtime runbook](runbooks/pipeline-worker.md#diagnostic-suite-recovery-and-retention),
and [LD-5 administrator workflow](stories/live-deployment-diagnostics-postgresql-smoke-transfer.md).
LD-6 adds a versioned 55-case route/write-policy catalog, immutable accepted matrix plan
(`0033_diag_matrix_plan`), independently approved case previews and deterministic seed/write
children. The worker checks the actual bounded staged source against the fixed typed fixture
before loading. Settlement verifies each published baseline or final state and keeps the same
resource hold across sequential phases; a new phase cannot be admitted after an uncertain
publication. See the [LD-6 administrator workflow](stories/live-deployment-diagnostics-route-and-write-mode-coverage.md). NIPR acceptance remains pending.

## CSV pipeline sources

CSV uploads are scoped to the authenticated user and stored in `pipeline_uploads` with their raw
bytes, SHA-256 checksum, row count, and JSON column profile. The server accepts UTF-8 `.csv` files
up to 5 MB, requires a unique non-empty header row and consistent column counts, and infers a
conservative type for each column from all parsed rows. Saved pipeline definitions reference the
upload by foreign key so the source remains available when the pipeline is loaded later.

## Provider catalog

Connector capability metadata in `app/connectors/registry.py` is the source of truth for provider
labels, source/destination eligibility, object models, write modes, schema inspection, row-count
precision, and verification limits. `app/services/catalogs.py` projects that metadata into the UI,
while each connector owns its namespace and object discovery. Real catalog requests decrypt the current
owner's connected credential only for that request and persist only credential-free locator/metadata payloads in an owner-scoped
cache for `PIPELINE_CATALOG_TTL_SECONDS`; credential replacement or deletion invalidates that
provider's rows. The UI receives a composed catalog factory; it does not construct SQLAlchemy cache
or credential adapters. Databricks catalog access preserves the revision returned with the decrypted
bundle and rejects it if the saved connection has since changed. The guard never relabels an old
token with a replacement connection's revision.

Route compatibility is derived from registered source/destination capabilities:
MSS, MCS-COP, and PostgreSQL are source- and destination-capable; CSV is source-only.
Connections status, Pipeline selectors, persistence, enqueue, and transfer execution enforce
capabilities, route safety, and writer flags independently; hiding an option in the browser is not
an authorization boundary.

## Related

- [user-guide.md](user-guide.md)
- [data-pipelines.md](data-pipelines.md)
- [maintainer-guide.md](maintainer-guide.md)
- [auth-modes.md](auth-modes.md)
- [deploy.md](deploy.md)
- [troubleshooting.md](troubleshooting.md)
