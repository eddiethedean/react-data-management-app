# Schema migrations

Run migrations **before** starting or deploying the application. Startup and `create-admin` refuse to
continue if the database is not at Alembic head.

## Commands

```bash
# Upgrade to head (normal path for new and existing Alembic-managed DBs)
python -m app migrate

# Show current revision vs expected head
python -m app schema-status

# Legacy databases created outside Alembic (verified stamp, then upgrade)
# Take a recoverable backup first.
python -m app migrate --adopt-existing
```

Equivalent: `access-registry migrate …` / `make migrate` / `make schema-status`.

## Adopt existing (`--adopt-existing`)

Use only when the database has legacy pre-Alembic Data Mover tables but **no** `alembic_version` row (for example
an old `create_all()` environment). The command:

1. Verifies known core tables and column shapes against the SQLAlchemy metadata.
2. Rejects partial or unknown intermediate schemas.
3. Stamps the matching historical revision.
4. Runs `upgrade` to head.

If the database is already Alembic-managed, omit `--adopt-existing` and run plain `migrate`.

## Operational rules

- **Backup** before adopt or major upgrades; rehearse restore on PostgreSQL.
- **No admin bootstrap in migrations** — create or promote administrators with
  `python -m app create-admin --email …` after the schema is current.
- **Downgrades** exist in revision scripts for operator recovery drills. They may remove schema and
  data. They are not an application feature for undoing user actions; prefer restore-from-backup for
  production incidents.
- Keep NIPR and SIPR (or other enclaves) on separate databases, credentials, and key material.

Data-movement revisions add owner-scoped saved pipelines (`0007`), connection catalog and
health/runtime metadata (`0008`), owner-scoped CSV pipeline sources (`0009`), persisted connection
readiness details (`0019`), explicit run-metric provenance (`0020`), and saved sensitive-data
guardrail actions and run findings (`0021`). Revision `0021` also strips previously persisted schema
examples from run manifests and Foundry schema-cache rows. Revision `0022` adds durable Databricks
compute/publication state, `0023` adds run startup deferral, `0024`–`0025` add then remove email BCC
storage, `0026` adds advisory token expiry, and `0027` installs PostgreSQL queue wakeup functions
and triggers (a revision-only step on SQLite). No revision adds automatic provider token renewal.

The diagnostic revisions are:

| Revision | Purpose |
| --- | --- |
| `0028_live_diagnostic_runs` | Owner-scoped administrator diagnostic history. |
| `0029_durable_diagnostic_suites` | Durable suite admission, child dispatch, scratch ledger and PostgreSQL diagnostic queue notifications. |
| `0030_dest_conn_identity` | Destination connection identity for stable target protection and worker revalidation. |
| `0031_diag_scratch` | Operator-approved scratch preview, resource bindings and authorization. |
| `0032_diag_run_origin` | Durable diagnostic pipeline origin, backfilled for existing linked children. Retained child history remains administrator-only after suite expiry. |
| `0033_diag_matrix_plan` | Immutable LD-6 route-matrix plan, owner-scoped submission and suite binding, plus durable per-target phase evidence. |

The current Alembic head in the working tree is **`0033_diag_matrix_plan`**. Upgrade before
starting this build; `python -m app schema-status` must report matching Current and Head.
Back up the application database before upgrade, do not prune unresolved diagnostic holds, and
rehearse rollback from backup rather than downgrading a live deployment. The diagnostic
migration is not a claim that NIPR acceptance has completed.

Do not remove or rewrite
these rows outside an approved retention/migration procedure: saved definitions may hold foreign
keys to CSV uploads, and credential ciphertext depends on the configured key ring.

## After migrate

```bash
python -m app schema-status
ADMIN_BOOTSTRAP_PASSWORD='…' python -m app create-admin \
  --email admin@example.gov --password-env ADMIN_BOOTSTRAP_PASSWORD
```

See [docs/deploy.md](../docs/deploy.md) and [docs/troubleshooting.md](../docs/troubleshooting.md).
