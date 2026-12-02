# Contributing

Thanks for contributing to Data Mover (Python package `access-registry`; repository
`user-token-management-app`).

## Development setup

```bash
python3 -m venv .venv
source .venv/bin/activate
make install
cp .env.example .env
make migrate
ADMIN_BOOTSTRAP_PASSWORD='Your-Long-Password-15+' make create-admin
# or: ADMIN_EMAIL=admin@example.gov ADMIN_BOOTSTRAP_PASSWORD='…' make create-admin
make serve
```

Default `make create-admin` uses `ADMIN_EMAIL=admin@example.gov` unless you override it.
For an explorable local instance with all four fake provider connections (MSS, MCS-COP, PostgreSQL, and Databricks) already validated, run
`make demo`.
The helper seeds only development environments. It refreshes recognized legacy demo bundles and
revalidates stale current demo bundles while preserving unknown or real bundles; use `--replace`
only when an explicitly disposable database should be reset to the fake values.

## Quality checks

```bash
uv sync --locked --extra dev
uv run --locked --extra dev playwright install chromium
uv run --locked --extra dev make check
```

This runs Ruff (lint + format check), basedpyright on `app/`, `tests/`, and `scripts/`, documentation
path and section-anchor checks, Hedron and HedronPosit checks, Databricks test-tool setup, pytest
with an 80% aggregate gate plus per-module and branch coverage floors, demo-app tests, and desktop
Chromium workflows. CI installs the locked development environment and runs the same on
Python 3.11, 3.12, and 3.13 for pushes and PRs to `main`, followed by the production Hedron
manifest build on Python 3.11.

Run only the desktop workflows with `uv run --locked --extra dev make browser-check`. It starts its own synthetic demo
server and performs no live provider operations.

For faster feedback while iterating, use `make lint`, `make format-check`, `make typecheck`, or
`make test-file FILE=tests/test_example.py`. `make docs-check` catches broken local Markdown paths and section anchors.
The [documentation guide](docs/README.md) maps common changes to their owning modules and tests.
When UI changes affect the guides, refresh the [desktop screenshots](docs/screenshots/README.md#reproduce)
and relevant [guardrail story captures](docs/screenshots/stories/README.md#reproduce). Capture the
actual rendered UI with synthetic data; keep matching light/dark views and update their manifests.

## Architecture for contributors

| Layer | Package | Responsibility |
|-------|---------|----------------|
| HTTP / UI | `app/ui/` | Routes, HTMX fragments, layout, mount-aware SafeUrl helpers |
| Application | `app/application/` | Pipeline and identity use cases, DTOs, consumer-owned ports, and compatibility commands |
| Domain | `app/domain/` | Framework-neutral pipeline policy and persistence-free lifecycle values |
| Services | `app/services/` | Compatibility adapters and persistence-backed auth, catalogs, pipelines, runs, secrets, audit, and mailer |
| Connectors | `app/connectors/` | Provider protocols, fake/real adapters, TLS, redaction |
| Primitives | `app/security/` | Passwords, CSRF, tokens, email normalize, client trust |
| Wiring | `app/dependencies.py`, `app/config.py` | AuthContext, settings |

Keep routes thin: put business logic in `app/services/`. Schema changes need a new Alembic revision
under `migrations/versions/` (never bootstrap admins in migrations).

The broader developer workflow, service boundaries, provider checklist, worker model, and release
checklist are documented in the [maintainer guide](docs/maintainer-guide.md).

## Where to add a page or HTMX fragment

1. Add a SafeUrl helper in [`app/ui/urls.py`](app/ui/urls.py) if needed (pass `request` so
   Connect/Workbench mounts are prefixed).
2. Declare a fragment region in [`app/ui/regions.py`](app/ui/regions.py) (and `APP_REGIONS` in
   [`app/ui/interactions.py`](app/ui/interactions.py)).
3. Build the fragment in `app/ui/partials/`.
4. Return it via `ok_fragment` / `interaction_response` from the matching registrar under
   `app/ui/routes/` (region root as `content`; siblings via `oob=`).
5. Prefer `render_authenticated_view` for authenticated GETs that support main-panel nav swaps.

Register browser GETs with `@app.page`, mutations with `@app.action`, and addressable lazy
 regions with `@app.view` (or `HedronRouter.view` for dependency-heavy routes). Declare the smallest applicable `fragment_regions` allowlist so
Hedron's route audit remains useful. See [docs/hedron.md](docs/hedron.md) for the integration
contract and upgrade checklist.

Security-sensitive changes should be checked against [SECURITY.md](SECURITY.md) and covered by
tests under `tests/` (especially `test_auth_security.py`, `test_secrets.py`, and
`test_pipelines.py`).

## Data-movement feature checklist

Provider and pipeline features span several contracts. When adding or changing a connection type:

1. Add framework-neutral credential value types in `app/domain/credentials.py` when needed, register
   provider fields in `app/services/secret_catalog.py`, and keep validation policy in
   `app/services/secret_validation.py`. `app/services/secrets_types.py` retains compatibility exports.
2. Implement the connector protocol in `app/connectors/` and register it (keep a fake adapter until
   the real path's exit gate passes).
3. Add the provider to the typed form allowlists in `app/ui/params.py` and to pipeline persistence
   rules in `app/services/pipelines.py`.
4. Keep the Connections credential/status fragments and the Pipeline client metadata in sync.
5. Keep pipeline selectors connection-aware and enforce availability again in the save service;
   hiding an option in the browser is not an authorization boundary.
6. Test encryption/non-reveal behavior, owner scoping, status actions, catalog selection, save/load,
   enqueue/cancel/poll, and both source and destination usage.
7. Foundry and Advana HTTP contracts are mocked with [Semblance](https://pypi.org/project/semblance/)
   under `tests/simulators/` (sanitized fixtures in `tests/fixtures/providers/`). Do not call live
   hosts from default tests.
8. PostgreSQL connector tests use [testing.postgresql](https://pypi.org/project/testing.postgresql/)
   and skip when `initdb`/`postgres` are not on PATH. CI installs the server packages.
9. MongoDB contract tests use [pytest-mongo](https://pypi.org/project/pytest-mongo/) and skip when
   `mongod` is not on PATH. CI uses a MongoDB service with `PYTEST_MONGO_NOPROC=1`. MongoDB is not a
   product connector in this release.
10. Update [docs/user-guide.md](docs/user-guide.md), [docs/faq.md](docs/faq.md), and the security
   boundary whenever the provider's real capabilities change.

CSV changes must retain owner scoping, size/shape limits, conservative type inference, safe filename
handling, and a test that a different user cannot reference the upload.

## Pull requests

- Keep changes focused; match existing style.
- Run `make check` before opening a PR.
- Update docs when behavior or CLI/env contracts change.
- Do not commit `.env`, secrets, or local databases.
