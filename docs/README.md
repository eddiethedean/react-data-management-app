# Documentation guide

This page is the map for the repository's documentation. Start with the shortest path that matches
the work you need to do, then use the maintainer guide for the detailed rules.

## Choose a path

| You need to… | Start here | Then read |
|---|---|---|
| Run the application locally | [Root README](../README.md) | [User guide](user-guide.md), [FAQ](faq.md) |
| Connect to PostgreSQL | [Find connection details in pgAdmin](providers/postgres-credentials.md) | [PostgreSQL connector notes](providers/postgres.md) |
| Connect to MSS or MCS-COP | [Foundry credential guide with screenshots](providers/foundry-credentials.md) | [MSS notes](providers/mss.md), [MCS-COP notes](providers/mcscop.md) |
| Connect to Databricks | [Credential guide with screenshots](providers/databricks-credentials.md) | [Databricks operator gates](providers/databricks.md) |
| Understand the system before changing it | [Architecture](architecture.md) | [Data pipeline lifecycle](data-pipelines.md), [Maintainer guide](maintainer-guide.md) |
| Fix a bug or add a feature | [Contributing guide](../CONTRIBUTING.md) | [Maintainer guide](maintainer-guide.md), [Troubleshooting](troubleshooting.md) |
| Add or change a provider | [Provider checklist](../CONTRIBUTING.md#data-movement-feature-checklist) | [Provider notes](providers/mss.md), [MCS-COP notes](providers/mcscop.md), [PostgreSQL notes](providers/postgres.md), [Databricks demo and operator gates](providers/databricks.md) |
| Change authentication or secrets | [Authentication modes](auth-modes.md) | [Security gate](../SECURITY.md), [Configuration reference](configuration.md) |
| Deploy on Posit | [Workbench](deploy.md#workbench) or [Connect](deploy.md#connect) | [Redeploy on Connect](deploy.md#redeployment-preserve-existing-secrets), [Troubleshooting](troubleshooting.md) |
| Change the database schema | [Migration guide](../migrations/README.md) | [Deployment guide](deploy.md), [Troubleshooting](troubleshooting.md) |
| Operate or recover transfers | [Pipeline runbook](runbooks/pipeline-worker.md) | [Data pipeline lifecycle](data-pipelines.md), [Troubleshooting](troubleshooting.md) |
| Promote an existing user to administrator | [Current user guide](user-guide.md#make-an-existing-user-an-administrator) | [Promotion story and acceptance history](stories/administrator-promotion-promote-existing-user.md), [implementation record](plans/administrator-promotion.md) |
| Check data connections from Posit Connect | [Live diagnostics epic](stories/live-deployment-diagnostics-epic.md) | [Admin connection checks](stories/live-deployment-diagnostics-admin-access-and-live-connection-checks.md), [CDO-5037 / LD-2 durable execution](stories/live-deployment-diagnostics-durable-execution.md), [CDO-5042 / LD-3 scratch resources](stories/live-deployment-diagnostics-scratch-resources.md), [CDO-5047 / LD-4 support report](stories/live-deployment-diagnostics-support-report.md), [CDO-5054 / LD-5 PostgreSQL smoke transfer](stories/live-deployment-diagnostics-postgresql-smoke-transfer.md), [LD-6 route matrix](stories/live-deployment-diagnostics-route-and-write-mode-coverage.md), [implementation plan](plans/live-deployment-diagnostics.md) |
| Review the current browser UI contract | [Maintainer guide](maintainer-guide.md#ui-routes-and-interactions) | [Stability contract](api/STABILITY.md), [React migration record](plans/react-frontend-migration.md) |
| Review the current desktop UI | [Screenshot gallery](screenshots/README.md) | [User guide](user-guide.md), [Guardrail screenshots](screenshots/stories/README.md) |
| Review roadmap or release history | [Plans index](plans/README.md) | [Release index](releases/README.md), [Changelog](../CHANGELOG.md) |

## Code map

The application is intentionally layered. Follow the existing owner of a rule before adding a new
one:

```text
app/main.py, app/api/, and app/ui/      FastAPI wiring, internal JSON routes, React shell, and mount resolution
        │
        ▼
app/application/                        use-case boundaries and ports
        │
        ▼
app/domain/                             framework-neutral policy and value objects
        │
        ├── app/services/                persistence-backed business workflows
        ├── app/connectors/              provider protocols and fake/live adapters
        └── app/infrastructure/          database, runtime, catalog, and security wiring
                    │
                    ▼
              app/models.py + migrations/   durable schema and history
```

The most useful source-of-truth locations are:

| Concern | Source of truth | Tests to look at first |
|---|---|---|
| Environment and production gates | `app/config.py` | `tests/test_email_config.py`, `tests/test_auth_security.py` |
| Credential value types | `app/domain/credentials.py` (`app/services/secrets_types.py` re-exports compatibility names) | `tests/test_security_unit.py` |
| Provider fields and validation | `app/services/secret_catalog.py`, `app/services/secret_validation.py` | `tests/test_secrets.py`, `tests/test_security_unit.py` |
| Provider capabilities and registration | `app/connectors/registry.py` | `tests/test_connector_registry.py`, `tests/test_connectors_domain.py` |
| Pipeline policy and lifecycle | `app/domain/pipelines/`, `app/services/pipeline_state.py` | `tests/test_pipeline_lifecycle.py`, `tests/test_pipelines.py` |
| Pipeline execution and recovery | `app/services/pipeline_tasks.py`, `app/worker.py`, `app/services/transfer_engine.py` | `tests/test_pipeline_tasks.py`, `tests/test_transfer_engine.py` |
| Browser UI and API contracts | `frontend/src/main.tsx`, `frontend/src/api.ts`, `app/ui/react_shell.py`, `app/api/__init__.py` | `tests/test_react_migration.py`, `tests/e2e/test_desktop_browser.py` |
| Database shape and upgrade path | `app/models.py`, `migrations/versions/` | `tests/test_schema_defaults.py`, `tests/test_integration_system.py` |

## Fast feedback and full verification

Use the narrowest command that answers the question, then run the full gate before handing work off:

```bash
make lint                         # Ruff errors
make format                       # apply Ruff formatting
make format-check                 # formatting drift
make typecheck                    # basedpyright errors
make test-file FILE=tests/test_foo.py
make docs-check                   # broken local paths and Markdown section anchors
make check                        # the same quality gate used by CI
```

`make check` also runs the React asset build, the application coverage
gate (including branch and critical-module thresholds), the dependency-isolated demo-app tests,
and desktop Chromium regressions. The locked development environment matches CI.
Opt-in provider and licensed deployment suites
are documented in the [maintainer guide](maintainer-guide.md#testing-and-ci).

## Change recipes

- **New React page:** follow the [UI route recipe](../CONTRIBUTING.md#where-to-add-a-react-page), then run the focused browser or API tests.
- **New provider or provider capability:** follow the [provider checklist](../CONTRIBUTING.md#data-movement-feature-checklist), keep a fake adapter, and update provider documentation.
- **Schema change:** add one Alembic revision, review its SQL, run `make migrate` and `make schema-status`, and document rollout or recovery notes.
- **Security-sensitive change:** read the [security decision register](../SECURITY.md), add an owner-scoped regression test, and check logs and redaction behavior.
- **Runtime change:** preserve durable run state, lease ownership, cancellation, restart recovery, and the in-process worker model described in the [pipeline runbook](runbooks/pipeline-worker.md).

## Current UI and provider baseline

The [current React captures](screenshots/README.md#current-react-captures) show the sign-in,
Pipelines, Team, Audit log, and Diagnostics screens in both color modes. Earlier Folio captures and
the guardrail story gallery document the retired Hedron/HTMX interface and remain historical
evidence. Demo screenshots use synthetic local data and do not establish live provider acceptance.
Databricks connections and compute controls default to enabled; live transfers require explicit
metadata visibility verification. See the [operator guide](providers/databricks.md). Historical
release and QA evidence keeps its original dates and test results.

## Current documentation baseline

Active user, provider, architecture, deployment, configuration, maintainer, migration, and security
guides were reviewed on **December 8, 2026** against `8dcf84d` on `main` (package `021226.2`).
This review includes the React frontend cutover and desktop parity follow-up. The configuration
reference includes all `Settings` fields, including diagnostic scratch approvals and retention.
Current documentation also covers LD-1–LD-6. NIPR operator acceptance and Databricks live release
gates remain separate. Screenshot dates, prior audit/test counts, and proposed scope remain
historical evidence; a documentation refresh does not approve a production deployment or close live
provider acceptance gates.

The latest implementation contracts are documented with their owning evidence:

| Contract | Current guide | Source and regression evidence |
| --- | --- | --- |
| Credential revision/check ordering and superseded dataset creation | [Security SD-24](../SECURITY.md#sd-24--encrypt-user-owned-connection-credentials-and-restrict-provider-slots), [user guide](user-guide.md#choose-the-destination) | `app/services/secrets.py`, `app/services/foundry_datasets.py`, `tests/test_foundry_datasets.py`, `tests/test_token_expiry.py` |
| Exact integer/Decimal and timestamp semantics | [PostgreSQL](providers/postgres.md), [Databricks](providers/databricks.md#writer-behavior-and-recovery) | `app/connectors/postgres.py`, `app/connectors/databricks.py`, their connector tests |
| CSV time normalization, exact multi-batch Decimals, and empty Foundry files | [CSV guide](user-guide.md#upload-and-inspect-a-csv), [Foundry read contract](providers/mss.md#read-contract) | `app/domain/csv_inference.py`, `app/connectors/csv_source.py`, `app/connectors/foundry.py`, connector/runtime tests |
| Recovery evidence retained beyond ordinary expiry | [Runtime runbook](runbooks/pipeline-worker.md#logs) | `app/services/pipeline_runs.py::janitor`, `tests/test_pipeline_runs.py` |
| Schema head and upgrade | [Migration guide](../migrations/README.md) | Revisions through `0033_diag_matrix_plan`, `tests/test_schema_defaults.py` |
| Administrator live diagnostics and safe reports | [Diagnostics epic](stories/live-deployment-diagnostics-epic.md), [LD-5 smoke guide](stories/live-deployment-diagnostics-postgresql-smoke-transfer.md), [LD-6 route matrix](stories/live-deployment-diagnostics-route-and-write-mode-coverage.md) | `app/services/live_diagnostics.py`, `app/services/diagnostic_smoke.py`, `app/services/diagnostic_reports.py`, `tests/test_diagnostic_smoke.py` |

Documentation validation uses `make docs-check` and the existing documentation/deployment-guidance
tests. Security references have individual review dates in [SECURITY.md](../SECURITY.md#evidence-and-claim-discipline).

## Documentation rules

- Update the closest user, maintainer, deployment, or provider document when behavior changes.
- Keep secrets, real provider identifiers, raw credentials, and raw customer data out of examples,
  fixtures, screenshots, logs, and issue reports.
- Treat `docs/plans/` and `docs/archive/` as historical or planning material; do not use them as the
  current operational contract unless the active guides link to them.
- Run `make docs-check` when moving or renaming documentation. CI runs it through `make check`.
