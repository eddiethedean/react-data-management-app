# API and framework stability

Data Mover uses React for its browser interface and FastAPI for its backend. The stable
surface for operators is the browser workflow, CLI commands documented in the root README, supported
environment variables, database migration behavior, and deployment contracts in `docs/deploy.md`.

## Supported surfaces

- `python -m app` and the `access-registry` CLI commands listed in the [CLI reference](../../README.md#cli-reference)
- React workflows and mount-aware URLs exercised by the application tests
- connector capabilities and locator contracts documented in [provider notes](../README.md#choose-a-path)
- Alembic migrations as the only supported schema evolution path
- the `demo` and `real` runtime modes described in the [maintainer guide](../maintainer-guide.md)

## Internal or experimental surfaces

Modules under `app/services/`, `app/infrastructure/`, and `app/ui/` are implementation surfaces. Their
names and signatures may change when the owning boundary and tests are updated together. Provider
protocols, application ports, and domain values are the preferred seams for new code.

The same-origin `/api/ui/v1` JSON endpoints are an internal browser contract. Validate changes
with the browser and API regression suites.

The offline Databricks demo is an evaluation surface. It does not extend the supported live
provider matrix or bypass the [Databricks acceptance gates](../providers/databricks.md). Built-in
demo table identities remain stable across process restarts; session-created table contents do not.
Transfer animation and screenshot fixtures are presentation/documentation tools, not progress APIs
or alternate execution authorities.

## Upgrade rule

Review dependency release notes and the [upgrade guide](../guides/upgrade.md), update the lockfile
when appropriate, run the complete quality gate, and record behavior changes in `CHANGELOG.md`.
