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
CSV uploads and diagnostics can retain unresolved resource holds. Restore the database from a
verified backup if a production upgrade must be rolled back.
