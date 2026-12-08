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

The current schema head is `0033_diag_matrix_plan`.

Use `make migrate` and `make schema-status` to run the same commands from the repository. The
[deployment guide](../docs/deploy.md) shows how to run them for Posit Workbench and Connect.

Keep the configured encryption key ring with the recovery plan. Saved pipelines may reference
CSV uploads and diagnostics can retain unresolved resource holds.

## Back up PostgreSQL

With Data Mover stopped, take a recoverable backup of its application database. For managed
PostgreSQL, you can use your provider's backup and restore procedure. For a logical backup,
configure the PostgreSQL client connection for an authorized backup account. Set `SOURCE_DB` to
the application database name and `BACKUP_FILE` to a new file in a private backup directory.

```bash
umask 077
pg_dump --format=custom --dbname "$SOURCE_DB" --file "$BACKUP_FILE"
```

Continue with the migration after the backup succeeds.

## Restore a PostgreSQL backup

Keep Data Mover stopped and viewer access restricted during the restore. Use the backup taken
just before the update. For a managed backup, follow your provider's restore procedure. For the
custom-format archive above, connect as an account that can create a database and restore its
owners and grants. Set `RESTORE_DB` to a new database name on the PostgreSQL server.

```bash
createdb --template=template0 "$RESTORE_DB" &&
  pg_restore --exit-on-error --dbname "$RESTORE_DB" "$BACKUP_FILE"
```

After the restore succeeds, apply the original database-level settings and access grants. Point
the previous release's maintenance `DATABASE_URL` at the restored database. Run
`python -m app schema-status` from that checkout and confirm **Current** equals **Head**. Update
the deployment's `DATABASE_URL` if the database name or endpoint changed before starting the
previous release. For Connect, continue with
[the rollback steps](../docs/deploy.md#roll-back-a-connect-redeploy).
