# Pipeline runtime runbook

The FastAPI app owns transfer execution, lease recovery, and retention cleanup. The browser never
receives provider credentials. In a Connect or Workbench deployment, the app process runs the
background runtime inside the same FastAPI lifecycle as the UI.

## Start

On the web host (or in the Connect content), start the application:

```bash
python -m app serve
```

The app attaches a FastAPI background task to each newly queued run and starts a lightweight
supervisor at startup to recover queued/expired runs and run the retention janitor periodically.
There is no standalone pipeline-worker or pipeline-janitor service. Restart the FastAPI app after
correcting an operational failure; its lifecycle supervisor recovers queued work and performs
retention cleanup.

## Database audit volume

PostgreSQL deployments use `LISTEN/NOTIFY` by default. After the initial recovery inspection,
empty queues have no periodic queue-check queries. Database triggers notify each process when
committed changes affect `pipeline_runs`, `databricks_compute_attempts`, Databricks publication
recovery, or the diagnostic suite queue (`live_diagnostic_runs`). Owner activation also wakes
queued-run recovery. Notifications carry an empty payload
and are delivered only on commit. Ordinary row counters and run-lease heartbeats do not notify.

Before deploying this behavior, run `make migrate` through the current
[database head](../../migrations/README.md), then restart all Data Mover content processes.
Migration `0027_queue_notifications` installs pipeline wakeups; `0029_durable_diagnostic_suites`
adds committed diagnostic queue insert, state-change and deletion wakeups. Routine check snapshots
and diagnostic lease heartbeats do not generate queue notifications. Each process uses one additional persistent autocommit
database connection, outside the application's SQLAlchemy pool. The database endpoint must
support session-level `LISTEN` (a direct connection or session pooling, not transaction pooling).
The normal migration role needs permission to create the function and triggers.

The listener is established before inspecting durable queue state, both on startup and reconnect.
This prevents work committed during a restart/disconnection from being missed. Known future
retries, compute observations, and lease expirations set local timers; these continue recovery
without a new notification. Heartbeat extensions are rechecked at the previously known lease
deadline. The listener checks its socket/shutdown flag locally without issuing SQL. TCP keepalives
help detect broken connections; they are network traffic rather than queue queries.

If notifications cannot connect or the connection fails, the app logs a warning and falls back to
recovery polling while reconnecting. Both initial connection failures and established-listener
disconnects enforce the fallback interval before another connection attempt, so a flapping
listener cannot trigger rapid reconnects and repeated recovery scans.
SQLite and `PIPELINE_QUEUE_NOTIFICATIONS_ENABLED=false`
also use this fallback. Its default interval is 60 seconds. Earlier releases defaulted to two
seconds, producing about 43,200 idle cycles per continuously running process per day. A 60-second
fallback delay reduces that to about 1,440, roughly 97% fewer. Multiple processes multiply totals;
actual log bytes also depend on auditing and other application activity.

For immediate mitigation on an older deployment, or to keep fallback queries infrequent, set:

```dotenv
PIPELINE_BACKGROUND_POLL_SECONDS=60
```

Restart the content processes so all pick up the setting, coordinating with active transfers.
This interval override works with earlier app versions without a migration; eliminating idle
polling requires the new code and notification migration. Change or remove any existing `=2`
override so it cannot reintroduce rapid polling during fallback.
See Posit's [content environment-variable settings](https://docs.posit.co/connect/user/content-settings/#setting-environment-variables).

Run submissions still trigger their own immediate response background task. The supervisor
recovers work when the local execution lock was busy. Active transfer heartbeats renew leases
at roughly one-third of `PIPELINE_LEASE_SECONDS` (40 seconds by default). The retention janitor
still performs maintenance at `PIPELINE_JANITOR_INTERVAL_SECONDS` (one hour by default), even
with empty queues. Browser activity and active work also produce database queries.

`LOG_LEVEL` only controls application output; it does not suppress PostgreSQL's security auditing.
Keep the database audit policy in place. After restart, check for
`Queue notifications connected; idle queue polling suspended`, and ask the administrators to
confirm queue-check statements stop while idle. A notification-unavailable warning means polling
is active. Check for extra/older content processes still polling, and verify a new run and a
Databricks startup observation. Notifications are wakeup hints; existing database claims, leases,
and destination fences remain authoritative across processes.

## Real mode requirements

- `DATA_MOVER_MODE=real`
- PostgreSQL application database (`postgresql+psycopg://…`);
- `PIPELINE_SPOOL_ROOT` writable
- `PIPELINE_ALLOWED_HTTPS_HOSTS` listing every Foundry hostname
- PostgreSQL and Foundry writers default to enabled; an operator can disable one with its
  `PIPELINE_ENABLE_*_WRITER` setting

Route compatibility is derived from registered connector capabilities: MSS, MCS-COP, and PostgreSQL
are source- and destination-capable, while CSV is source-only. Same-system source and destination
objects must not overlap, and destination writers must remain enabled. The
worker rechecks capabilities, object overlap, and writer policy from the frozen snapshot before
opening either connector.

Production refuses `DATA_MOVER_MODE=demo` and refuses SQLite.

The spool directory must exist before startup and be writable by the app process. It is a local
staging area, not a shared data store. Use the same application database and encryption key ring
across app restarts.

## Databricks and demo boundaries

`make demo` enables an offline Databricks warehouse and local Delta source/destination routes.
Emulator table contents last only for the process; built-in seed identities remain stable across
restarts. The application database retains saved routes and run history. The live panel's stage
progress and packet motion are presentation only; use persisted status, counts, and impact for
operational decisions. Motion stops outside loading and for reduced-motion preferences.

Databricks connections and compute controls default to enabled. Live transfers require explicit
metadata visibility verification; the unspecified writer follows its prerequisites. Configure the
workspace allowlist and private staging schema, and review the [provider operation controls](../providers/databricks.md).
An uncertain Delta publication retains its target fence and may retain a staging table. Inspect
**Databricks publication** in the run review and follow the provider's compute-family recovery
procedure. A reconciliation review does not prove commit or authorize dropping an unresolved stage.

## Crash and lease recovery

Each task renews its lease about every one-third of `PIPELINE_LEASE_SECONDS` from an independent
database session. Renewal is an atomic compare-and-set on the run ID, token, worker-owned status,
and unexpired lease. State and counter writes also reload the database row and reject a stale or
expired token. An expired lease before destination writes requeues the run. An expired lease during
load/verify marks `failed_needs_reconciliation` so operators can inspect the destination instead of
blindly retrying.

Timed-out Foundry uploads and lost PostgreSQL commit acknowledgements are `publish_uncertain` and
are not auto-retried. The same reconciliation
block applies when a connector has committed the destination but the app cannot persist the final
successful run state.

PostgreSQL destination preparation, staged COPY, and replace/recreate swaps remain uncommitted on a
dedicated connection until finalization. Abort or connection loss rolls the transaction back and
preserves the live table. The `drop_abandoned_staging` helper exists for manual cleanup of legacy
`dm_stage_*` tables; the current transactional path does not rely on the periodic janitor to remove
PostgreSQL staging tables.

Run-event sequences come from an atomic counter on `pipeline_runs`. Enqueue uses the database's
owner/token uniqueness constraint directly, so simultaneous submissions with one idempotency token
return the same run and create only one queued event.

## Diagnostic suite recovery and retention

Administrator diagnostic suites use the same in-process supervisor and database admission.
There is one active diagnostic suite per deployment. An accepted PostgreSQL smoke preview
remains reserved while its suite is queued, running or waiting on a child; the original
15-minute preview expiry does not invalidate already admitted work. Approval, credentials,
authorization and application-database exclusion are still revalidated.

- The diagnostic supervisor renews a five-minute lease every 100 seconds, including during
  terminal-child settlement. A superseded or expired settlement owner cannot save readback
  or cleanup phase evidence. Readback is bounded and independent from the pipeline's success.
- After restart, reopen the original check in **Diagnostics → Recent checks**.
  The supervisor resumes eligible checks or reconciles the already-dispatched child. It does
  not replay a published smoke write; uncertain impact or resource identity retains a hold.
- Cancel requests stop new work and ask the existing child to cancel. Cancellation after
  publication can still require cleanup/reconciliation. Do not stop provider compute just
  because a diagnostic was cancelled.
- Wait until the suite reaches a terminal state before operator cleanup or resolution. Follow
  [cleanup and reconciliation](diagnostics.md#resolve-cleanup-and-reconciliation)
  for the exact actions. The ordinary child run is not a reusable pipeline; a subsequent smoke
  attempt requires a fresh preview.
- `DIAGNOSTIC_RUN_RETENTION_DAYS` defaults to 30 days. Unresolved child/resource obligations
  keep the suite and associated evidence beyond that window. The normal pipeline run/event
  retention is separate, and retained diagnostic children remain administrator-only after
  suite expiration.
- A route matrix suite binds one accepted plan to per-case scratch previews and a single active suite.
  Each seed and write uses a deterministic ordinary pipeline child; the seed hold persists until
  the dependent operation and cleanup settle. Resume the original suite, never requeue a
  published phase. If a dataset-creation receipt is missing, the durable provisioning intent
  requires manual reconciliation and further writes stop. Review source/target approval and
  credential generations if a phase is blocked. Follow the [route matrix runbook](diagnostics.md#verify-routes-and-write-policies).

## Reconciliation review

When a run is `failed_needs_reconciliation`, inspect the destination using the provider's native
tools and compare it with the run's persisted row counts, schema manifest, remote ID, and event
feed. In the Pipeline monitor, use **I reviewed destination state** only after that inspection.
This records an operator event for auditability. For an ordinary saved pipeline it can unlock
**Run again**; it does not mutate the destination or claim that an uncertain write was safe.
A new ordinary run should be started only after the operator has confirmed the destination state
and chosen a safe write policy.

### When the run owner is unavailable

Deployment operators with shell access and the application's configured database connection can
list outstanding PostgreSQL and Foundry reviews, including diagnostic transfers and runs whose
saved pipelines were deleted.

```bash
python -m app list-reconciliation-runs
python -m app list-reconciliation-runs --provider postgres
python -m app list-reconciliation-runs --run-id "$RUN_ID"
```

The list includes the run ID, owner ID, saved destination, and destination connection identity when
available. Match the destination and connection before inspecting the provider. When an error
includes a run ID, the owner can also open `/pipeline?run_id=<run-id>` in Data Mover.

After inspecting the destination and assessing its state, record the review.

```bash
python -m app record-reconciliation --run-id "$RUN_ID" --destination-checked
```

The command adds a `pipeline.run.reconciliation_reviewed` audit entry with the run owner, run ID,
provider, and effective OS account and UID. Use an individually attributable operator account or
the deployment's shell audit trail when using a shared service account. A review applies to one
run. Repeat the inspection for every outstanding run blocking the destination. The original
failure status and uncertainty remain in history.

For a diagnostic transfer, wait until the parent suite finishes before recording the review.
The listing includes the suite ID, check, and outstanding cleanup holds. After recording the
review, look up the same run ID to see any remaining cleanup holds. Follow the diagnostic
[cleanup and reconciliation procedure](diagnostics.md#resolve-cleanup-and-reconciliation) to verify
the scratch resource and complete the separate cleanup confirmation. When the owner is unavailable,
use the [audited operator cleanup command](diagnostics.md#confirm-manual-cleanup-as-a-deployment-operator).
A new diagnostic run requires a fresh accepted preview.

## Logs

Never log tokens, passwords, DSNs, or cell values. Connector errors use the stable taxonomy in
`app/connectors/errors.py`. Set `LOG_FORMAT=json` for ingestion and keep `LOG_LEVEL=INFO` during
normal operation. The run ID is the primary reference after enqueue; the enqueue request's
`reference_id` is still useful for locating the original submission.

Important events are `pipeline.run.queued`, `pipeline.run.blocked`, `pipeline.run.completed`,
`pipeline.run.failed`, `pipeline.run.cancelled`, and `pipeline.lease.heartbeat_failed`. Search by `run_id` and inspect
`stage`, `error_code`, `retryable`, and `data_impact`. A `data_impact` of `uncertain` is a safety
stop, not a suggestion to retry. Use the provider's native tools and the persisted manifests/events
before recording reconciliation review.

A `pipeline.run.blocked` event is a pre-write sensitive-data safety stop. Review the run's safe
findings and saved decisions, resolve the required actions or select an allowed source, then enqueue
a new run. Retrying the unchanged blocked run cannot resolve the finding.

Enqueue preflight does not repeat the content scan. The worker scans the complete extracted source
and resolves saved choices before destination staging, including findings in later
batches. A selected action in a failed or cancelled review does not prove that the destination
committed it; inspect the separate execution and destination outcomes. Uncertain publication still
requires reconciliation through the procedure above.

Before resolving a block with Remove, confirm approval to drop that column from an existing
PostgreSQL destination: append/upsert also remove its prior values transactionally. Before rotating
the active credential-encryption key, coordinate downstream uses of hashed identifiers because new
guardrail digests change. Protect raw source temporary files and stored CSV uploads as well as the
encrypted scan spool. See [SD-27](../../SECURITY.md#sd-27--enforce-sensitive-data-decisions-before-destination-staging)
and the [production security gate](../../SECURITY.md#production-security-gate)
for detector scope, marker configuration, key scope, and deployment controls.

The in-process janitor drops eligible expired events, terminal runs, catalog cache rows, and old spool files.
Unreviewed reconciliation runs retain their evidence. Runs/events with a Databricks publication
outside `complete`/`unchanged`/`released`, or with an active target fence, are retained even beyond
`PIPELINE_RUN_RETENTION_DAYS` / `PIPELINE_EVENT_RETENTION_DAYS`. This includes confirmed commits
whose staging cleanup is pending; recording reconciliation review does not remove that hold.
Inspect the run's publication state, resolve provider recovery/cleanup through the normal worker,
and approve longer retention of protected staging data. Do not delete publication rows or edit
a fence in the database. When recovery cannot finish, use the
[audited release](../providers/databricks.md) after checking the destination. Other independently eligible local cache/spool cleanup still runs.
Restart the app after correcting a runtime failure so the lifecycle supervisor can resume recovery
and cleanup. See the [diagnostic event dictionary](../diagnostics-event-dictionary.md) for the
allowlisted schema and permitted traceback behavior.
