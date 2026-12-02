# FAQ

**What is Data Mover?**
A self-hosted data-movement application with reusable pipelines, durable in-process runs, and
encrypted per-user credentials for MSS, MCS-COP, PostgreSQL, and enabled Databricks connections.

**Does Data Mover move real data today?**
In `DATA_MOVER_MODE=demo`, connectors are fake and stay on this host. In `DATA_MOVER_MODE=real`, the
app's in-process background runtime performs live transfers. CSV uploads and saved pipeline
definitions are always real data in Data Mover's database.

**Which systems can be sources and destinations?**
Route compatibility comes from connector capabilities: MSS, MCS-COP, PostgreSQL, and CSV can feed
any configured destination they support, including same-system copies. CSV is source-only.
MSS, MCS-COP, and PostgreSQL writers are enabled by default and can be disabled by operator
settings. The live Databricks writer follows its prerequisites, including explicit metadata
visibility verification. It supports create, append, and replace using a private staging schema.
Demo mode includes an offline Databricks emulator in both directions.

**Can a pipeline write back to its source?**
Same-system copies are supported when the source and destination objects differ. Data Mover rejects
an exact PostgreSQL table-to-itself route and Foundry outputs that overlap their selected source
files, including `all_supported` routes targeting the same dataset.

**Why is a connection missing from the Pipeline page?**
Pipeline normally lists remote connections whose latest validation is **Connected**. An MSS or
MCS-COP connection with no default dataset may also appear as **Untested** so it can create its first
dataset; other route actions remain unavailable until creation succeeds. Add or change the
connection under **Connections → Credentials** to test it automatically, then review the result
under **Connections → Status**. Use **Test connection** there to retry without changing credentials.

**Can Data Mover create a new Foundry destination?**
Yes. Choose MSS or MCS-COP as the pipeline destination and expand **Create Foundry dataset**. Supply
an authorized parent folder RID and a name; Data Mover calls Foundry's dataset-create API, retains
the returned RID for your account, and selects it for the pipeline. The token needs create permission
in that folder. This creates a dataset, not an Ontology object type.
If the connection is replaced or deleted during the request, its old result is discarded locally.
The remote dataset may already exist, so check Foundry before retrying.

**What credentials does each connection need?**
MSS and MCS-COP require an HTTPS endpoint and API token, and optionally a default dataset RID,
branch, and CA profile. PostgreSQL uses host, port, database, username, password, and SSL mode.
When enabled, Databricks uses a workspace URL, PAT, compute type/ID, SQL HTTP path, and startup policy.
See the [user guide](user-guide.md#connections).

**Are saved credentials displayed again?**
No. Data Mover encrypts complete credential bundles at rest and provides field-specific edit and delete actions, not a
plaintext reveal. Masked placeholders indicate saved values; leave them blank to retain them. Deleting Data Mover's copy does not revoke the credential at its provider.

**What does connection “Connected” mean?**
In real mode, the latest live PostgreSQL or Foundry health check succeeded. In demo mode it means
only that the saved fields are ready for the process-local emulator; the message explicitly says no
network request occurred. Demo status never proves that a hostname is reachable or a credential is
valid. A Foundry health check without a default dataset RID remains **Untested**; a successful
dataset creation can establish authentication/authorization and set **Connected**. Neither result
grants access beyond the token's provider permissions.

**Is Databricks supported?**
`make demo` includes an offline Databricks connection with a simulated running warehouse,
Unity Catalog browsing, and Delta create, append, and replace. No cloud account or paid compute is
required. Tables created or changed in the emulator last only for that process; built-in table
identities remain stable across restarts. Set `PIPELINE_ENABLE_DATABRICKS=false` to omit it.

Databricks connections, browsing, and compute controls default to enabled. Live transfers require
explicit metadata visibility verification; the default writer follows all prerequisites.
Writes require a configured private staging schema, and automatic startup requires owner consent.
Live release, the provider contract, and release evidence remain open. Read the
[operator guide](providers/databricks.md) and
[Databricks acceptance ledger](plans/databricks-acceptance.md). Advana and MongoDB are not current
product connections; archived transfer notes describe legacy integrations.

**How can an administrator test the actual Posit Connect deployment?**

Open **Admin → Diagnostics** and choose **Run connection checks**. Results use the administrator's
own saved connections and the deployment's network environment; Databricks may start compute when
authorized and wait for readiness. Reopen the finished run to copy or download the sanitized
support report. With an operator-approved PostgreSQL scratch mapping, LD-5 also allows the fixed
six-row CSV-to-new-table smoke transfer with independent readback and cleanup. A demo result or
passing connection check does not prove live transfer acceptance. See the
[diagnostics epic](stories/live-deployment-diagnostics-epic.md) and
[smoke transfer guide](stories/live-deployment-diagnostics-postgresql-smoke-transfer.md).

For broader diagnostic transfer coverage, see the [LD-6 route matrix guide](stories/live-deployment-diagnostics-route-and-write-mode-coverage.md).

**Is there a public REST or OpenAPI API?**  
No. The product surface is an HTMX UI over FastAPI cookie sessions. Do not expect bearer-token
resource APIs from this repository.

**Why do the repo, package, and product names differ?**  
The GitHub repository is `user-token-management-app`. The installable package and CLI are
`access-registry`. The product name in the UI is Data Mover.

**Which Python version do I need?**  
Python 3.11 or newer. CI runs 3.11, 3.12, and 3.13.

**What CSV files can I use as pipeline sources?**
UTF-8 `.csv` files up to 5 MB. Data Mover validates the header and row shape, then detects column names,
completeness, examples, and conservative data types before the pipeline can be saved. The detailed
limits and inference rules are in the [user guide](user-guide.md#upload-and-inspect-a-csv).

**Can I save and rerun a pipeline?**
Yes. Name the configured route and select **Save pipeline**. Saved definitions are private to their
owner. **Run transfer** enqueues a durable run; retry creates a new run from the saved definition.

**How do I start a demo with every connection ready?**
Run `make demo`. It creates the printed local administrator, seeds four encrypted but deliberately
fake `.demo.invalid` connection bundles, and serves Data Mover on port 8765. The seed command is
refused in production and in real mode.

**How do I create the first admin?**  
After `migrate`:  
`ADMIN_BOOTSTRAP_PASSWORD='…' python -m app create-admin --email you@example.gov --password-env ADMIN_BOOTSTRAP_PASSWORD`  
Or omit `--password-env` for an interactive prompt. Re-running promotes an existing user and
revokes their sessions.

**Why does create-admin reject my password?**  
Passwords must be 15–128 characters (Unicode NFC), must not contain the email local-part, and must
not be one of the built-in common passwords.

**Why don’t emails arrive?**  
Email delivery runs in the app's FastAPI background task after registration, verification,
invitation, password-reset, or password-change requests. Check the app log, the `email_outbox`
state, and `EMAIL_BACKEND`/SMTP settings; use `send-email` for a one-shot drain and
`retry-email` for dead-lettered messages. With `EMAIL_BACKEND=console`, links print to the app log.

**local_password or trusted_header?**  
See [auth-modes.md](auth-modes.md). Prefer trusted-header behind an approved CAC/MFA proxy when
phishing-resistant authentication is required.

**Does this give me an ATO / FedRAMP / FIPS?**  
No. [SECURITY.md](../SECURITY.md) is an engineering decision register and production checklist for
organization-specific authorization work.

**Where do I report a vulnerability?**  
See [Reporting a vulnerability](../SECURITY.md#reporting-a-vulnerability).

**How do I deploy to Posit Connect?**  
See [deploy.md](deploy.md).
