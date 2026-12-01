# Posit Workbench Docker integration

Local stack that boots a licensed [Posit Workbench](https://hub.docker.com/r/posit/workbench)
image beside Data Mover, plus a small proxy that reproduces the SOCOM rewrite of
path-absolute `Location: /s/…` responses. Data Mover emits relative redirects so both Workbench
entry points remain valid.

These Docker commands are regression harnesses, not deployment paths. The supported live paths are
documented in [docs/deploy.md](../docs/deploy.md); they use real provider connections and
PostgreSQL. The Workbench harness uses a disposable development database and reserved test
credentials so it can exercise the UI and proxy safely.

## Prerequisites

1. Docker Desktop / Engine
2. A Workbench trial/eval key in `.env` (never commit it):

```bash
PWB_LICENSE=XXXX-XXXX-XXXX-XXXX-XXXX-XXXX-XXXX
```

3. Project venv with app deps installed (`make install`)

## Commands

```bash
make workbench-up      # pull/build and wait for healthy
make workbench-test    # opt-in pytest module
make workbench-logs
make workbench-down    # graceful stop (license key deactivation)
```

After `make workbench-up`, seed all three fake Data Mover connections into the default Docker demo
account with:

```bash
bash docker/workbench-compose.sh exec app \
  python -m app seed-demo-connections --email admin@example.gov
```

The command is idempotent unless `--replace` is supplied. It stores reserved `.demo.invalid`
values only in the development app database and is rejected in production.

## Posit Connect deployment smoke test

This smoke test validates native Connect publishing, cookies, authentication, health, and cleanup;
it does not validate provider transfers.

With a `CONNECT_LICENSE` key in the repository `.env`, run:

```bash
make connect-smoke
```

The harness starts an isolated Connect 2025.06.0 container with Python 3.11.7 on a private Docker
network and exposes Connect directly on localhost. It creates a temporary SQLite bundle, publishes
the app with native cookies, and exercises health, login, cookie path, authenticated profile, and
safe content-log diagnostics. The exit trap explicitly deactivates the license before stopping
Connect, then verifies removal of the container, private network, Docker data volume, and temporary
bundle. It never prints the license key, application secrets, passwords, API keys, or cookie values.

The test passes without an application-cookie proxy because the app emits `Path=/` upstream and
Connect adds the external content mount exactly once. Connect authentication remains separate from
the application's own users and sessions.

Ports (defaults):

| Service | Host |
|---------|------|
| Workbench UI | http://127.0.0.1:8787 |
| Data Mover | http://127.0.0.1:8000 |
| Location-rewrite proxy | http://127.0.0.1:8788 |

Workbench login defaults to user `posit` with an individually generated private password.
The compose helper creates private local passwords for the seeded Data Mover admin and Workbench
test user on first use, then reuses them. Set `ADMIN_BOOTSTRAP_PASSWORD` or `PWB_TESTUSER_PASSWD`
in the shell when you need known interactive credentials.

## What the tests cover

1. Real Workbench `/health-check` shows an activated license
2. Sign-in page + `/auth-public-key` RSA material
3. `rstudio-server version` and redacted license-manager status inside the container
4. `/home` redirects into a real `/s/<id>/workspaces/` mount
5. RSA-encrypted login as `PWB_TESTUSER` reaches an authenticated surface
6. Data Mover health/ready, mounted login HTML/CSS/JS, CSRF cookie path
7. Real admin login (`ADMIN_EMAIL` / `ADMIN_BOOTSTRAP_PASSWORD`), wrong-password rejection, logout
8. Authenticated Account/Connections pages; profile update; MSS credential save/delete
9. Admin users + audit pages (auth gate + authenticated access)
10. Public register / forgot-password pages; forgot-password queues outbox mail for the app's
    in-process background delivery
11. Invite → accept → login; register → verify → approve → login; disable user
12. Disallowed invitation domain rejected; login through Location-rewrite proxy
13. Session-mount redirects remain valid through the Location rewrite simulator

The compose helper creates a private test-user password on first use and reuses it for the local
stack. Set ``PWB_TESTUSER_PASSWD`` in the shell when you need a known password for interactive
login. The Docker test fixture reads the same private value for its browser checks.

`make workbench-test` resets the Workbench **home** volume by default so the test user
is recreated with that password (`ACCESS_REGISTRY_WORKBENCH_RESET=0` to keep it).
License volumes are preserved. Always `make workbench-down` (not `docker kill`).

## License caution

Posit warns that license **keys** can leak activations on `docker kill` / crashes.
Prefer a license file for long-lived use; always `make workbench-down` (120s grace).
See [Posit Workbench container docs](https://github.com/posit-dev/images-workbench/blob/main/workbench/README.md).
