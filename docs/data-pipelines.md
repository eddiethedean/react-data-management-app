# Data pipeline lifecycle

This document explains how Data Mover creates and runs pipelines today, then describes the intended
extension points for scheduling, data validation, and transformations. The future-state sections
are an architectural direction, not a claim that those features are available.

For user instructions, see the [Data Mover user guide](user-guide.md). For runtime recovery and
reconciliation procedures, see the [pipeline runtime runbook](runbooks/pipeline-worker.md).

## High-level view

Think of a **pipeline definition** as a reusable recipe and a **pipeline run** as one recorded use of
that recipe. The definition says where data comes from, where it goes, and how the destination
should be written. A run takes a fixed snapshot of that definition, moves the data in the
background, and records what happened without storing credentials in the recipe.

Today, Data Mover is focused on controlled movement: select a source and destination, review
sensitive-data findings, save the route, run it manually, and verify the result. Current guardrails
scan source metadata and content before destination staging, then apply saved Hash or Remove
decisions. The future design adds scheduling and broader governed processing with user-defined
data-quality rules and ordered transformation steps.

```mermaid
flowchart TB
    subgraph TODAY[Today: move data through a reusable route]
        direction LR
        A[Choose source] --> B[Choose destination and write behavior]
        B --> C[Save pipeline recipe]
        C --> D[Run in background]
        D --> E[Write, verify, and record outcome]
    end

    subgraph FUTURE[Future: schedule, validate, and transform]
        direction LR
        K[Run now or scheduled trigger] --> F[Read source]
        F --> G[Validate input]
        G --> H[Transform data]
        H --> I[Validate output]
        I --> J[Write, verify, and record outcome]
    end

    E -. pipeline model evolves .-> K
```

The core safety model stays the same in both versions: definitions and runs belong to a user,
credentials are resolved only within an explicit owner-authorized connector action, every run uses
an immutable snapshot, and the application persists status and sanitized evidence for monitoring
and review.

The local demo includes Databricks in both directions with simulated Unity Catalog and Delta
publication. Live Databricks connections and compute controls default to enabled; transfers require
explicit metadata visibility verification. See the [operator guide](providers/databricks.md).
The live panel visualizes persisted stages and counts; its loading animation is decorative and
does not replace run events, schema evidence, or destination-impact reporting.

## What a pipeline means today

A current Data Mover pipeline is a reusable, owner-scoped **extract-and-load route**. It identifies
one source selection, one destination object, one destination write policy, and saved sensitive-data
actions. It is not currently a general directed graph and it does not contain user-authored
transformation or data-quality nodes.

The saved definition contains:

- a display name and owner;
- source and destination provider IDs;
- versioned, provider-specific locators, such as a PostgreSQL table, Foundry dataset file, or CSV
  upload and checksum, or a Databricks qualified Delta identity (live inspection and transfer
  operations require explicit metadata-visibility verification);
- a typed write policy, such as PostgreSQL append/upsert/replace, Foundry file replace, or
  Databricks create/append/replace when writer prerequisites are met; and
- saved Hash or Remove decisions for detected sensitive columns.

Credentials are deliberately absent. The definition refers to the owner's provider slots, and the
runtime decrypts the necessary credential bundles only after it claims a run. The separate catalog
and connection-test actions may also decrypt the signed-in owner's selected bundle for that bounded
request; no plaintext credential is written to the definition, run snapshot, catalog cache, or UI.

## Current state: creating a pipeline

The browser builds a route from connector capabilities, configured provider slots, and owner-scoped
catalogs. Saving a route that uses a remote provider requires that provider's most recent connection
test—or a confirmed first-dataset creation—to have succeeded. An untested MSS/MCS-COP slot may be
shown only as a provisionable destination until that happens. CSV is a source-only option; its
upload is scanned and stored before the route can be saved.

Connection setup performs field validation first. A new or changed normalized credential bundle is
encrypted, committed, and then tested automatically; the health check runs outside the request event
loop and persists Connected, Failed, or Untested/Needs setup. Resubmitting an identical normalized
bundle preserves its ciphertext, timestamps, catalog cache, and latest health result without
contacting the provider. **Test connection** remains an explicit retry path.

Route compatibility is derived from the registered connector capabilities. Any source-capable
provider can feed any destination-capable provider, including a copy within the same system. The
destination writer flag remains a separate operator-controlled gate:

Same-system copies must still use different source and destination objects. Data Mover rejects a
PostgreSQL table-to-itself route and a Foundry route whose output file overlaps the selected source
files; this prevents append routes from duplicating their own input and prevents `all_supported`
routes from ingesting their own output on a later run.

| Source | Capability-compatible destinations |
|---|---|
| MSS | MSS, PostgreSQL, MCS-COP |
| MCS-COP | MSS, PostgreSQL, MCS-COP |
| PostgreSQL | PostgreSQL, MSS, MCS-COP |
| CSV upload | PostgreSQL, MSS, MCS-COP |

CSV is source-only. A destination also remains unavailable unless its writer flag is enabled
(`PIPELINE_ENABLE_POSTGRES_WRITER`, `PIPELINE_ENABLE_MSS_WRITER`, or
`PIPELINE_ENABLE_MCSCOP_WRITER`). The UI filters the choices, and save/enqueue/runtime boundaries
repeat the same checks.

In real mode, PostgreSQL, MSS, and MCS-COP writes default to enabled. Operators can disable an
individual writer with its `PIPELINE_ENABLE_*_WRITER` deployment setting. A successful connection
check verifies connectivity independently of that operator policy.

The source selector lists every validated source connection. Changing the source refreshes the
destination choices and selects a compatible destination if the previous one is no longer valid.
Foundry-backed source routes accept a catalog file or one or more manually entered relative file
paths, separated by commas or new lines. Catalog files remain available as editable suggestions,
while custom paths remain valid for files outside the displayed catalog page. Multi-file previews
show the selected-file count and available catalog metadata; paths outside the catalog are checked
when the transfer runs. The same typed locator and source-size validation applies to every file.
If no writable destination is available, the editor explains the missing setup or disabled writer
and keeps the source selector available so another route can be chosen.

In real mode, catalog discovery calls the provider connector with the signed-in owner's decrypted
credential. Namespace and object results are reduced to credential-free metadata and cached by
user/provider/namespace for `PIPELINE_CATALOG_TTL_SECONDS` (300 seconds by default). Replacing or
deleting that provider credential invalidates its cache. Schema inspection and row counts are live,
best-effort connector calls rather than persisted row samples.

For an MSS or MCS-COP destination, the editor can also provision an empty Foundry dataset with
`POST /api/v2/datasets`. The request supplies an operator-approved parent folder RID and dataset
name using the signed-in owner's validated provider credential. A confirmed response is persisted
as an owner/provider-scoped dataset record and immediately becomes the selected destination; the
first file is then supplied through the normal Foundry destination flow. Creation requires the
provider writer flag, folder-level create permission, and `api:datasets-write` for OAuth clients.
No ontology or object type is created. An ambiguous network outcome is recorded as
`publish_uncertain` and is not retried automatically.

```mermaid
flowchart LR
    U[User] --> C[Connect and test providers]
    C --> B[Route setup]
    B --> S[Choose source object]
    B --> D[Choose destination object]
    B --> W[Choose write policy]
    S --> P[Schema and row-count preview]
    D --> P
    S --> V[Save validation]
    D --> V
    W --> V
    V -->|valid| PD[(Pipeline definition v4)]
    V -->|invalid| E[Field or route error]
    PD --> A[(Audit event)]
```

When **Save pipeline** is selected, the server does not trust the browser's presentation state. It
normalizes and validates the submitted route, including:

1. pipeline name and authenticated owner;
2. supported source-to-destination pairing from the connector registry;
3. a connected credential slot for each remote provider;
4. ownership and checksum metadata for a CSV upload, when used;
5. provider-specific locator syntax, the Foundry branch bound to the validated connection, and
   destination naming;
6. a write policy supported by the destination; and
7. the selected PostgreSQL primary or unique key when upsert is selected.

The service then creates or updates an owner-scoped `pipeline_definitions` row and records a
sanitized `pipeline.created` or `pipeline.updated` audit event. Schema and row-count previews help
the user review a route. The saved contract also contains sensitive-column decisions; it never
stores previewed cell values.

## Current state: running a pipeline

Starting a run and executing the transfer are separate transactions. The request reloads the saved
definition with an ownership check, converts it to a typed, immutable snapshot, rechecks the route
allowlist, creates a durable queued run, and returns. Concurrent submissions with the same
owner-scoped idempotency token resolve to one run. A response-attached task normally starts the run
promptly; the in-process supervisor also recovers queued or expired work after a restart.

```mermaid
flowchart TD
    R[Run transfer] --> O[Reload owner-scoped definition]
    O --> S[Freeze immutable definition snapshot]
    S --> Q[(Persist queued run and event)]
    Q --> L[In-process runtime claims and renews lease]
    L --> K[Parse snapshot and decrypt required credentials]
    K --> V[Validate connections and inspect source]
    V --> G{Foundry metadata verified and table clear?}
    G -->|no or unavailable| B[Block or fail before source extraction]
    G -->|yes| X[Read source in bounded batches]
    X --> H[Scan and encrypt source batches]
    H --> I{Findings resolved?}
    I -->|no| B
    I -->|yes| D[Prepare destination]
    D --> T[Transform each batch]
    T --> W[Write transformed batch]
    W --> M[(Persist counters and events)]
    M --> F[Finalize destination]
    F --> C[Capture destination count and schema when available]
    C --> P[(Persist manifests, verification facts, and success)]
    X -->|cancel, limit, or schema drift| E[Failed or cancelled]
    W -->|uncertain write or lost lease| N[Failed: reconciliation needed]
```

The persisted run snapshot isolates a run from later edits to the reusable definition. Run events,
status, row and byte counters, manifests, guardrail findings, and sanitized failures remain in the application database;
the browser only polls those persisted facts. Event numbers are allocated atomically on the run row,
so worker and cancellation transactions cannot publish the same sequence.

### Execution stages

| Status | What Data Mover currently does |
|---|---|
| `queued` | Persist the snapshot and wait for the app runtime to claim a lease. |
| `validating` | Parse the snapshot, resolve the owner's credentials, test both connections, inspect the source schema, verify configured Foundry sensitivity metadata, and collect best-effort destination metadata. An unavailable or malformed sensitivity response fails closed. |
| `extracting` | Read and scan the complete source in bounded Polars batches before destination staging. The worker records SSN-match counts only and encrypts a temporary batch spool. It blocks table-level markings, unresolved findings, missing marked columns, or a required key selected for removal. A single oversized row or a spool over its configured limit fails before writes. |
| `loading` | Prepare the destination, transform every reviewed batch with the saved Hash or Remove decisions before handing it to the writer, and persist acknowledged counters. |
| `verifying` | Finalize the destination and capture provider-appropriate manifests, counts, checksums, remote IDs, and schema metadata when available. |
| terminal | Persist `succeeded`, `blocked`, `failed`, `cancelled`, or `failed_needs_reconciliation` and release the lease. A `blocked` run confirms no destination writes occurred. |

The worker renews its lease approximately every one-third of the configured lease duration from a
dedicated database session. Every lease-guarded state/counter mutation refreshes the run and verifies
the token and unexpired timestamp in the database, so a stale worker cannot continue based on an
in-memory object. Cancellation is checked at safe boundaries. An expired lease before destination
writes can be requeued; a lost lease during load or verification is treated as an uncertain
destination and requires reconciliation rather than a blind retry.

Foundry catalog and extraction requests follow every provider page. Listings are bounded at 1,000
pages and 100,000 files; exceeding either limit fails explicitly rather than silently transferring a
partial dataset.

PostgreSQL replacement keeps destination preparation, staged COPY, and the final drop/rename in one
database transaction. Until finalization commits, the live destination remains intact; abort or a
closed/crashed connection rolls the staging work back. After any connector reports a successful
destination commit, a later failure to persist final run state is converted to `publish_uncertain`
and requires reconciliation. A lost PostgreSQL commit acknowledgement and a Foundry timeout during
committed upload use the same conservative outcome because the remote publish result cannot be proven.

### What “validation” means today

Data Mover already validates several kinds of control-plane and transfer metadata, but it does not
yet execute user-defined data-quality rules:

| Current check | When | Purpose |
|---|---|---|
| Credential field validation and connection test | Connection setup | Confirm that a credential bundle is well formed and can reach its provider. |
| Route, capability, locator, ownership, and write-policy validation | Save | Prevent unsupported or cross-owner definitions. |
| Read-only source and destination readiness checks | Run submission, before enqueue and extraction | Catch stale source objects or permissions and destination access, schema, write-policy, or Foundry dataset/branch problems before a worker starts writing. |
| Foundry sensitivity metadata and SSN content scan | Before destination staging | Detect configured Foundry table/column markers and supported SSN patterns. Table-level markings and unresolved column findings block writes; a column action hashes or removes the full affected column. |
| Batch column-set and row/byte limit checks | During extraction/load | Detect column drift and enforce bounded execution, including rejecting one indivisible oversized row. |
| Destination finalization and manifest capture | After load | Record provider-appropriate evidence about what the destination acknowledged. |

The current system does **not** provide rules such as “`event_id` must be unique,” “reject null
timestamps,” “amount must be non-negative,” or “quarantine invalid rows.” Verification telemetry
also must not be interpreted as a universal row-by-row reconciliation guarantee; connector
capabilities determine what can be observed.

Data-integrity checks additionally preserve aware versus naive timestamp semantics and reject
implicit value loss. PostgreSQL preflight/preparation reject existing timestamp columns with
different timezone semantics; integer-to-float loading stops and rolls back if a value would round.
Databricks `TIMESTAMP`/`TIMESTAMP_LTZ` retain instants through UTC-aware datetimes, while
`TIMESTAMP_NTZ` remains naive. CSV profile/extraction use the same supported time normalization,
and Foundry Decimal batches/files are reconciled exactly within 38 digits. Schema-bearing empty
Foundry files are valid sources; a route selecting no supported files still fails.

Sensitive-data findings are the exception to the otherwise future-facing transformation roadmap.
For Foundry, Data Mover reads dataset schema metadata and resource markings. Operators configure
marker names with `PIPELINE_SENSITIVE_METADATA_MARKERS`; matching is case-insensitive and ignores
punctuation. The connector reads every resource-marking page and treats unavailable or malformed
metadata as a failure instead of a clean result. Table-level markings block the run before source
extraction. Column-level metadata findings require a saved
Hash or Remove choice. The content scan checks untagged columns for SSN patterns; each match
requires a saved Hash or Remove choice. Hashing uses deterministic
HMAC-SHA256 with a key derived from the active connection-encryption key and scoped to the user and
pipeline. Hashes preserve nulls and are emitted as strings; Remove drops the column. For an existing
PostgreSQL target, Remove transactionally drops that column and its prior values from the target
table; the run account must own the table. The pre-run destination check and planned schema use saved
guardrail actions, so validation checks the schema that will actually be written. Removing a
required PostgreSQL upsert or configured primary key blocks the run. When multiple findings target
one column, Remove takes precedence over Hash.

Saved decisions use the exact source column name, including leading or trailing spaces. Names
containing control characters are rejected rather than silently renamed. A saved Hash or Remove
decision continues to apply while its column exists, even if current metadata or content no longer
flags it. Run submission validates that projected schema; the worker performs the complete content
scan and resolves any new findings before destination staging.
If an older saved decision trimmed a column name, select its action again using the exact name
shown in the source review and save the pipeline.

The selected PostgreSQL write mode still controls the remaining rows: append keeps prior rows and
adds incoming rows, upsert keeps unmatched rows and applies the configured conflict action, and
compatible replace replaces the rows while retaining the compatible table structure. Replace with
schema recreation builds and swaps a table using the projected schema. In each mode, a failed run
rolls back the column removal with the rest of the destination transaction, preserving the existing
table and its prior values.

The worker scans and encrypts source batches before preparing the destination, so it writes the same
rows it reviewed. Temporary spool records use an ephemeral encryption key and are deleted when the
run ends. Run history, audit details, and logs store only detector, column, count, action, and outcome
fields; matched source values and schema examples are excluded. A run records a selected action as
pending until the destination transfer completes, then marks it applied. The source manifest keeps
the inspected source schema, including removed columns and original types, while the destination
manifest records the post-guardrail schema.
Migration `0021` also removes previously persisted schema examples from run manifests and cached
Foundry schemas.

Run submission performs a read-only provider preflight before it creates the queued run. PostgreSQL
checks source-table read access and verifies destination schema/table permissions against the chosen
write mode, along with current schema, conversion, and upsert-key requirements. Foundry destination
preflight resolves the selected dataset and branch; supported single-file source inspection also
confirms that the selected file is still present. A failed preflight returns field-targeted guidance
and a support reference without starting a worker or changing the destination.

## Future state: validation and transformation

The intended evolution is to extend the saved route into a versioned, deterministic execution plan.
Source, validation, transformation, and destination steps become explicit nodes with typed inputs and
outputs. The definition continues to contain references to owner-scoped secrets, never plaintext
credential values.

### Future authoring flow

```mermaid
flowchart LR
    S[Source locator] --> IV[Input validation rules]
    IV --> T[Ordered transformation nodes]
    T --> OV[Output validation rules]
    OV --> D[Destination and write policy]
    D --> VA[Validate draft]
    VA -->|diagnostics| UI[Field errors and schema plan]
    VA -->|valid| PL[Build deterministic plan]
    PL --> DEF[(Save versioned pipeline definition)]
    DEF -. bounded run preview .-> UI
```

Authoring should follow the adapter boundary already described in the
[ETL Pipeline Framework integration note](plans/etl-integration-note.md):

1. `validate` normalizes the draft and returns field-level diagnostics without network side effects;
2. `plan` produces a deterministic graph, expected schemas, and resource requirements without
   plaintext secrets; and
3. the saved pipeline records the normalized plan version, ordered nodes, validation policies, and
   any schema contracts needed to reproduce a run.

A separate, bounded preview action can execute the saved or draft plan against owner-authorized
source data. Keeping preview execution separate preserves the side-effect-free `validate` and `plan`
contract and makes preview resource limits and redaction visible to the user.

Initial transformation nodes should be bounded and allowlisted—for example select/drop/rename,
explicit type casts, normalized values, derived expressions, filters, and deduplication. SQL or
PySpark-backed nodes remain gated on a supported framework release, dialect/runtime contracts,
resource limits, and sandboxing. Arbitrary user code should not be accepted as a shortcut.

Validation rules should be explicit about their evaluation point and outcome. Likely rule families
include schema contracts, required values, accepted ranges or sets, uniqueness, and aggregate row
expectations. The first safe behavior for an error-level rule is to stop before destination writes;
warning thresholds and quarantine destinations need separate, deliberate contracts so that a run
cannot silently discard or redirect records.

### Future execution flow

```mermaid
flowchart TD
    Q[(Queued immutable plan snapshot)] --> P[Claim lease and resolve secret references]
    P --> X[Extract bounded batch]
    X --> I{Input rules pass?}
    I -->|no| VF[Persist redacted diagnostics and fail before write]
    I -->|yes| T[Apply ordered transforms]
    T --> O{Output rules pass?}
    O -->|no| VF
    O -->|yes| S[Check transformed schema compatibility]
    S --> L[Load acknowledged batch]
    L --> M[(Persist stage, rule, transform, and row metrics)]
    M --> X
    X -->|source complete| F[Finalize destination]
    F --> V[Provider-aware post-load verification]
    V --> R[(Persist manifests and terminal outcome)]
```

Every run will need to snapshot the exact plan and rule versions so an edit cannot change work that
is queued or in progress. Transformations must preserve bounded-batch execution unless a node
declares and receives resources for a full-run operation. Diagnostics may identify a rule, column,
batch, and count, but must not copy sensitive cell values into events, logs, or audit records.

The run state machine will also need explicit planning, transformation, and data-validation states
or equivalent substage events. Failures before destination writes can remain safely retryable after
the definition or source is corrected. Failures after writes begin must keep the current
reconciliation safety behavior unless the destination adapter proves an atomic rollback.

## Future state: scheduling

Data Mover currently starts pipelines only through a user action; its background supervisor recovers
queued work but is not a calendar scheduler. Future scheduling should add an owner-scoped trigger in
front of the existing enqueue boundary rather than create a second execution path.

```mermaid
flowchart LR
    U[User creates or updates schedule] --> S[(Owner-scoped schedule)]
    S --> D{Schedule is active and due?}
    D -->|no| W[Wait and show next run time]
    D -->|yes| I[Create occurrence idempotency key]
    I --> Q[Enqueue standard pipeline run]
    Q --> P[Freeze immutable plan snapshot]
    P --> R[Validate, transform, load, and verify]
    R --> H[(Run history and events)]
    Q --> N[Calculate next occurrence]
```

A schedule should identify a user-owned pipeline, cadence, timezone, enabled or paused state, and
next occurrence. When an occurrence is due, a scheduling coordinator should call the same enqueue
service used by **Run transfer**. The resulting run receives a unique occurrence key for duplicate
suppression and follows the normal lease, cancellation, validation, transformation, verification,
and reconciliation rules. The schedule never stores credentials and never treats enqueue as proof
that the transfer succeeded.

The scheduling experience should include:

- create, edit, pause, resume, and delete actions with owner authorization and audit events;
- a timezone-aware cadence and a preview of the next run time, including daylight-saving behavior;
- one durable run record and idempotency key per scheduled occurrence;
- an explicit overlap policy when a prior occurrence is still active;
- visible missed, queued, running, failed, and completed occurrences; and
- restart recovery that evaluates due occurrences without silently creating duplicates.

Editing a reusable pipeline must not change a run already queued or in progress. Before
implementation, the product must decide whether future occurrences always use the latest approved
definition or whether a schedule can pin a particular definition version. Pausing or deleting a
schedule should stop new occurrences without changing runs that were already enqueued.

This design expands the acceptance criteria recorded under **DM-6 — schedule and manage** in the
[pipeline delivery record](plans/pipeline-delivery-record.md).

## Current and future boundary

| Area | Current | Future direction |
|---|---|---|
| Trigger | Manual **Run transfer** action | Manual action or owner-defined, timezone-aware schedule |
| Definition shape | One source locator, one destination locator, one write policy | Versioned graph with validation and transformation nodes |
| Data path | Extract bounded Polars batch, then load it | Extract, validate, transform, validate, then load |
| Data validation | Schema continuity, limits, and provider metadata | User-defined schema, row, and aggregate rules with explicit outcomes |
| Transformations | None | Ordered, typed, allowlisted operations; optional framework-backed engines after approval |
| Preview | Source/destination schema and available row counts | Schema propagation, sampled results, rule diagnostics, and remediation |
| Observability | Run stages, events, counters, manifests, sanitized errors | Per-node timing and counts plus redacted rule/transform diagnostics |
| Reproducibility | Immutable locator/write-policy snapshot per run | Immutable plan, node, rule, and engine-version snapshot per run |

## Decisions required before implementation

The future diagrams establish boundaries, not every product policy. Implementation still requires:

- selection and approval of an ETL framework package/version and supported extras;
- a versioning and migration contract for the existing saved definitions when graph plans arrive;
- a precise transformation allowlist, expression syntax, and schema-propagation rules;
- validation severity, threshold, sampling, and eventual quarantine semantics;
- deterministic behavior and resource limits for operations such as sort, join, and deduplication;
- safe preview limits and redaction rules;
- schedule ownership, timezone, overlap, missed-run, and definition-version policies; and
- acceptance tests for retries, cancellation, lease recovery, scheduled-run deduplication, partial
  writes, and rule diagnostics.

Until those gates are resolved, the existing connector transfer remains the production path. See
the [SQL and PySpark capability matrix](plans/etl-capability-matrix.md) for the current integration
gaps.

## Implementation map

The current behavior described above is owned primarily by:

- [`app/ui/routes/pipeline.py`](../app/api/__init__.py) — builder, save/run actions, and live
  monitor;
- [`app/services/pipelines.py`](../app/services/pipelines.py) — definition validation and
  persistence;
- [`app/services/pipeline_runs.py`](../app/services/pipeline_runs.py) — snapshots, durable states,
  leases, events, and reconciliation;
- [`app/services/pipeline_tasks.py`](../app/services/pipeline_tasks.py) and
  [`app/worker.py`](../app/worker.py) — in-process task dispatch, claiming, credential resolution,
  and recovery; and
- [`app/services/transfer_engine.py`](../app/services/transfer_engine.py) — bounded extract/load and
  finalization orchestration.
