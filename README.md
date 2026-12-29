# Data Mover

Data Mover lets you connect to approved data systems, save a transfer as a reusable pipeline, and
see what happened each time it runs. Each user manages their own connections. Data Mover encrypts
saved credentials and records transfer results for review.

| What would you like to do? | Start here |
| --- | --- |
| Try Data Mover with sample data | [Explore the demo](#explore-the-demo) |
| Set up a connection and run a pipeline | [Run your first transfer](docs/user-guide.md#run-your-first-transfer) |
| Deploy on Posit | [New Workbench or Connect deployment](docs/deploy.md) or [update existing Connect content](docs/deploy.md#redeployment-preserve-existing-secrets) |
| Develop or operate Data Mover | [Documentation guide](docs/README.md) |

## Explore the demo

From the repository checkout, use Python 3.11 and Node.js 24. Install the app and start the
demo from a terminal.

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
make demo
```

Open the printed URL and sign in with the credentials shown in the terminal. The demo seeds
sample connections and uses local provider emulators. Follow the [CSV to PostgreSQL walkthrough](docs/user-guide.md#run-your-first-transfer)
to create a table, run the pipeline, and confirm the result.

## Screenshots

![Data Mover Pipelines workspace](docs/screenshots/react-pipelines.jpg)

See the [desktop gallery](docs/screenshots/README.md) for both color modes and examples of
Connections, a completed transfer, Team, Audit log, and Diagnostics.

## Supported data systems

MSS, MCS-COP, and PostgreSQL can each be used as a source or destination. CSV is source-only.
Databricks supports Unity Catalog browsing and compute readiness. Live transfers and Delta writes
require the deployment to meet the [Databricks operator requirements](docs/providers/databricks.md#operator-gates).

Users can review source schemas and sensitive-data findings before saving a pipeline. A run
records its source, destination, status, destination impact, and available verification evidence.
Administrators manage accounts and review the application audit log.

## Quick start

To run a local instance with your own settings, create and activate the environment above, then
copy the [environment template](.env.example). Start with the defaults for local development,
or follow the [configuration reference](docs/configuration.md) for your environment.

```bash
test -f .env || cp .env.example .env
chmod 600 .env
python -m app migrate
python -m app schema-status
```

Once **Current** and **Head** match, create an administrator using an email from
`ALLOWED_EMAIL_DOMAINS`, then start the app.

```bash
python -m app create-admin --email admin@example.gov
make serve
```

Open `http://127.0.0.1:8000`. Console email links appear in the app log.

## Posit Workbench and Connect

For a new deployment, start with the [shared setup](docs/deploy.md#before-you-start).
Both paths use Python 3.11, PostgreSQL, real providers and the included React build.

- [Workbench](docs/deploy.md#workbench) runs in your private session and stops when you end it.
- [Connect](docs/deploy.md#connect) runs independently for a team. Review the [production security gate](SECURITY.md#production-security-gate).
- [Redeploy on Connect](docs/deploy.md#redeployment-preserve-existing-secrets) updates existing content and preserves its settings.

## CLI reference

Run `python -m app --help` for commands. The Python package and installed CLI are named
`access-registry`. The ASGI entrypoint is `app.main:app`.

| Task | Command |
| --- | --- |
| Apply migrations | `python -m app migrate` |
| Check the database schema | `python -m app schema-status` |
| List PostgreSQL and Foundry transfers awaiting review | `python -m app list-reconciliation-runs` |
| Record an inspected destination | `python -m app record-reconciliation --run-id RUN_ID --destination-checked` |
| Confirm manual diagnostic scratch cleanup | `python -m app confirm-diagnostic-cleanup --resource-id RESOURCE_ID --cleanup-confirmed` |
| Create an administrator | `python -m app create-admin --email admin@example.gov` |
| Build and start the local app | `make serve` |
| Start the seeded demo | `make demo` |
| Check deployment readiness | Open `/ready` under the app's URL |

## Contributing

See [Contributing](CONTRIBUTING.md) and the [maintainer guide](docs/maintainer-guide.md) for the
code layout, build, and checks. Release notes are in [CHANGELOG.md](CHANGELOG.md).

## License

[MIT](LICENSE)
