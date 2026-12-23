# Data Mover documentation

Data Mover moves data between approved systems through saved pipelines. Start with the guide for
the task you want to complete.

## Choose a path

| I want to… | Start here |
| --- | --- |
| Try the app with sample data | [Local demo](../README.md#explore-the-demo) |
| Set up a connection and run a transfer | [User guide](user-guide.md) |
| Find my connection details | [PostgreSQL](providers/postgres-credentials.md), [MSS or MCS-COP](providers/foundry-credentials.md), or [Databricks](providers/databricks-credentials.md) |
| Deploy on Posit | [Workbench](deploy.md#workbench), [Connect](deploy.md#connect), or [Redeploy on Connect](deploy.md#redeployment-preserve-existing-secrets) |
| Configure authentication or app settings | [Authentication modes](auth-modes.md), [Configuration](configuration.md), and [Production security gate](../SECURITY.md#production-security-gate) |
| Manage users or run diagnostics | [Account and administrator pages](user-guide.md#account-and-administrator-pages) and [Diagnostics runbook](runbooks/diagnostics.md) |
| Recover a run or resolve a problem | [Troubleshooting](troubleshooting.md), [Pipeline runtime runbook](runbooks/pipeline-worker.md), and [Diagnostic events](diagnostics-event-dictionary.md) |
| Understand or change the app | [Architecture](architecture.md), [Pipeline lifecycle](data-pipelines.md), and [Maintainer guide](maintainer-guide.md) |

## Reference

- **Provider behavior:** [PostgreSQL](providers/postgres.md), [MSS](providers/mss.md),
  [MCS-COP](providers/mcscop.md), [Databricks](providers/databricks.md).
- **Database:** Apply [migrations](../migrations/README.md) before starting the app. The schema head
  is `0034_repair_uncertain_publish`. Use `python -m app schema-status` to verify **Current** equals **Head**.
- **Browser and CLI:** See the [stability contract](api/STABILITY.md) and [CLI commands](../README.md#cli-reference).
- **Screens and common questions:** [Desktop gallery](screenshots/README.md) and [FAQ](faq.md).

## Code map

| Concern | Source |
| --- | --- |
| React pages, browser API, and HTML shell | `frontend/src/`, `app/api/`, `app/ui/react_shell.py` |
| Settings and application assembly | `app/config.py`, `app/main.py`, `app/bootstrap.py` |
| Pipeline policy and orchestration | `app/domain/pipelines/`, `app/application/`, `app/services/pipelines.py` |
| Pipeline runs, recovery, and provider calls | `app/services/pipeline_tasks.py`, `app/services/transfer_engine.py`, `app/worker.py`, `app/connectors/` |
| Database and schema upgrades | `app/models.py`, `migrations/versions/` |

See [Contributing](../CONTRIBUTING.md) for development setup and [the maintainer guide](maintainer-guide.md#testing-and-ci)
for validation commands. Run `make docs-check` after changing local links, headings, or screenshots.
