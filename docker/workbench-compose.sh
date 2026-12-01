#!/usr/bin/env bash
# Run docker compose against the Workbench stack using the project .env.
# Does not `source` .env (values may contain spaces); compose --env-file parses it.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
COMPOSE_FILE="${ROOT}/docker/compose.workbench.yml"
ENV_FILE="${ROOT}/.env"

if [[ ! -f "${ENV_FILE}" ]]; then
  echo "Missing ${ENV_FILE}. Copy .env.example and set PWB_LICENSE." >&2
  exit 1
fi

if ! grep -Eq '^(PWB_LICENSE|POSIT_WORKBENCH_KEY)=.+' "${ENV_FILE}"; then
  echo "PWB_LICENSE is missing or empty in .env" >&2
  exit 1
fi

# PWB_LICENSE is the Workbench image's native setting. Keep accepting the older
# POSIT_WORKBENCH_KEY name so existing private .env files continue to work.
if ! grep -Eq '^PWB_LICENSE=.+' "${ENV_FILE}"; then
  workbench_license="$(grep -m 1 '^POSIT_WORKBENCH_KEY=' "${ENV_FILE}" | cut -d= -f2-)"
  export PWB_LICENSE="${workbench_license}"
fi

export PWB_IMAGE="${PWB_IMAGE:-posit/workbench:latest}"
export PWB_HOST_PORT="${PWB_HOST_PORT:-8787}"
export APP_HOST_PORT="${APP_HOST_PORT:-8000}"
export REWRITE_HOST_PORT="${REWRITE_HOST_PORT:-8788}"
export PWB_TESTUSER="${PWB_TESTUSER:-posit}"
export PWB_TESTUSER_PASSWD="${PWB_TESTUSER_PASSWD:-$(PYTHONPATH="${ROOT}" python3 -m app.local_secrets workbench-user-password)}"
export ADMIN_BOOTSTRAP_PASSWORD="${ADMIN_BOOTSTRAP_PASSWORD:-$(PYTHONPATH="${ROOT}" python3 -m app.local_secrets workbench-admin-password)}"
export JWT_SECRET="${JWT_SECRET:-$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')}"
export SESSION_PEPPER="${SESSION_PEPPER:-$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')}"
export CSRF_SECRET="${CSRF_SECRET:-$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')}"
if [[ -z "${API_TOKEN_ENCRYPTION_KEYS:-}" ]]; then
  export API_TOKEN_ENCRYPTION_KEYS="$(PYTHONPATH="${ROOT}" python3 -m app.local_secrets api-token-key-ring)"
  case "${API_TOKEN_ACTIVE_KEY_ID:-development-v2}" in
    development-v1|development-v2) export API_TOKEN_ACTIVE_KEY_ID=development-v2 ;;
    *) echo "A custom API_TOKEN_ACTIVE_KEY_ID requires API_TOKEN_ENCRYPTION_KEYS." >&2; exit 2 ;;
  esac
fi
export PWB_LAUNCHER="${PWB_LAUNCHER:-false}"

cd "${ROOT}"
exec docker compose -f "${COMPOSE_FILE}" --env-file "${ENV_FILE}" "$@"
