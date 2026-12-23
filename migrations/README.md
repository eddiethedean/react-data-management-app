# Update the database schema

Run migrations against the application's configured database before starting Data Mover.
Application startup and `create-admin` require the database to be at Alembic head.

1. Stop application processes that share the database and take a recoverable backup of any
   existing deployment.
2. Apply the schema and confirm that **Current** and **Head** match.

   ```bash
   python -m app migrate
   python -m app schema-status
   ```

3. For a new deployment, create the first administrator with
   `python -m app create-admin --email admin@example.gov`. For an update, start the application
   and check an existing pipeline and run history.

The current schema head is `0035_system_color_mode`. It makes new accounts follow the computer's
light or dark setting and leaves existing accounts' themes unchanged. Revision
`0034_repair_uncertain_publish` flags prior uncertain
publications that were reported as rolled back for destination review. Those destinations remain
blocked until an operator verifies their state and records the review. Before applying the upgrade,
list the affected run IDs with this read-only query.

```sql
SELECT id, user_id, pipeline_definition_id, finished_at
FROM pipeline_runs
WHERE status = 'failed' AND error_code = 'publish_uncertain'
  AND data_impact = 'rolled_back';
```

After the upgrade, use the [operator reconciliation workflow](../docs/runbooks/pipeline-worker.md#when-the-run-owner-is-unavailable)
to locate outstanding PostgreSQL and Foundry reviews and record the destination inspection.

Use `make migrate` and `make schema-status` to run the same commands from the repository. The
[deployment guide](../docs/deploy.md) shows how to run them for Posit Workbench and Connect.

Keep the configured encryption key ring with the recovery plan. Saved pipelines may reference
CSV uploads and diagnostics can retain unresolved resource holds.

## Configure the PostgreSQL clients

Before a logical backup or restore, set these variables in the shell that will run `pg_dump`,
`createdb`, and `pg_restore`. These tools use the PostgreSQL client settings independently of
Data Mover's `DATABASE_URL`.

```bash
export PGHOST=db.example.com
export PGPORT=5432
export PGUSER=data_mover_backup
export PGSSLMODE=verify-full
export PGSSLROOTCERT=/absolute/path/to/postgres-ca.pem
```

Use the database server's DNS name from its TLS certificate, its port, your authorized PostgreSQL
login, and the CA certificate bundle supplied by your provider or database administrator.
`verify-full` checks the certificate chain and the server name. If your server requires a client
certificate, set `PGSSLCERT` and `PGSSLKEY` to its certificate and private key files.
On Unix, set a client private key file you own to mode `0600` before connecting.

```bash
chmod 0600 "$PGSSLKEY"
```

[PostgreSQL TLS settings](https://www.postgresql.org/docs/16/libpq-ssl.html).

Enter the database password at the prompt, or set `PGPASSFILE` to the path of a PostgreSQL
password file with mode `0600`. For a restore, make sure its entries cover the new database and
the maintenance database used by `createdb`, usually `postgres`.
[PostgreSQL password file format](https://www.postgresql.org/docs/16/libpq-pgpass.html).

## Back up PostgreSQL

With Data Mover stopped, take a recoverable backup of its application database. For managed
PostgreSQL, you can use your provider's backup and restore procedure. For a logical backup,
[configure the PostgreSQL clients](#configure-the-postgresql-clients) for the source server and
an authorized backup account. Set `SOURCE_DB` to the application database name and `BACKUP_FILE`
to a new file in a private backup directory.

```bash
umask 077
pg_dump --format=custom --dbname "$SOURCE_DB" --file "$BACKUP_FILE"
```

Continue with the migration after the backup succeeds.

## Restore a PostgreSQL backup

Keep Data Mover stopped and viewer access restricted during the restore. Use the backup taken
just before the update. For a managed backup, follow your provider's restore procedure. For the
custom-format archive above, [configure the PostgreSQL clients](#configure-the-postgresql-clients)
for the restore server. Use the path to the pre-update archive for `BACKUP_FILE`, a new database
name for `RESTORE_DB`, and the original database owner role for `RESTORE_OWNER`. The restore
login must be allowed to create a database owned by that role and restore the archive's object
owners and grants.

```bash
createdb --template=template0 --owner "$RESTORE_OWNER" "$RESTORE_DB" &&
  pg_restore --exit-on-error --dbname "$RESTORE_DB" "$BACKUP_FILE"
```

After the restore succeeds, apply the original database-level settings and access grants. Point
the previous release's maintenance `DATABASE_URL` at the restored database. Run
`python -m app schema-status` from that checkout and confirm **Current** equals **Head**. Update
the deployment's `DATABASE_URL` if the database name or endpoint changed before starting the
previous release. For Connect, continue with
[the rollback steps](../docs/deploy.md#roll-back-a-connect-redeploy).
